"""LLM access through the Cotality LiteLLM proxy (OpenAI-compatible /v1/chat/completions), with a spend ledger.

LiteLLMClient implements LLMClient (classify / extract / extract_metadata). Prompts come from prompts.py and
metadata.py, response schemas from schema.py (Gemini format, converted to JSON Schema for response_format). Scanned
pages are sent as the PDF itself so the model reads the page images; a scanned document too large to attach even
re-rendered (the gateway drops requests over ~8 MB) is first transcribed in chunks of pages, and the metadata call
reads the transcription (cached in output/transcripts). SpendLedger records the cost (as the proxy's
x-litellm-response-cost reports it) and the tokens of every call in a JSON file kept across runs.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import os
import random
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import astuple, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol

import requests

from .config import SideConfig
from .metadata import system_prompt, user_message
from .normalize import to_int, to_str
from .parse import PDFIUM, ParsedDocument
from .prompts import classification_prompt, extraction_prompt, mask_sensitive, transcription_prompt
from .schema import classification_response_schema, extraction_response_schema

log = logging.getLogger(__name__)

PRICE_IN, PRICE_OUT = 1.5e-6, 7.5e-6  # $/token from the proxy's /v1/model/info; used when the cost header is missing
PDF_PAGE_TOKENS = 1500  # generous input-token estimate for one attached PDF page (image + text layer)
METADATA_OUTPUT_TOKENS = 65536  # worst-case output (incl. thinking) of a metadata call, for its cost estimate
METADATA_TIMEOUT = 900  # seconds: the metadata call reads whole documents (up to ~100 pages)
RETRY_STATUS = (408, 429, 500, 502, 503, 504)
MAX_ATTEMPTS = 5
# Model Armor blocks attachments it cannot scan (> 4 MiB); larger scanned PDFs are re-rendered to fit under this
MAX_ATTACH_BYTES = 3 * 1024 * 1024
TRANSCRIBE_VERSION = "t1"  # bump when prompts/transcription.txt or the page rendering changes (re-transcribes)
TRANSCRIBE_PAGES = 12  # at most this many scanned pages per transcription call
TRANSCRIBE_LONG_PX, TRANSCRIBE_QUALITY = 1600, 60  # page rendering for transcription (long side px, JPEG quality)
TRANSCRIBE_OUTPUT_TOKENS = 32768
TRANSCRIBE_WORKERS = 4  # transcription calls in parallel for one document


class LLMClient(Protocol):
    model_name: str

    def classify(self, cfg: SideConfig, doc: ParsedDocument) -> dict: ...

    def extract(self, cfg: SideConfig, doc: ParsedDocument, document_type: str) -> dict: ...

    def extract_metadata(self, cfg: SideConfig, doc: ParsedDocument) -> dict: ...


TOKEN_FIELDS = ("prompt_tokens", "completion_tokens", "reasoning_tokens")


@dataclass(frozen=True)
class Usage:
    """LiteLLM consumption: cost (USD), calls (retries included) and tokens. reasoning_tokens are part of
    completion_tokens."""
    cost_usd: float = 0.0
    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0

    @classmethod
    def of_call(cls, cost: float, record: dict) -> Usage:
        return cls(cost, 1, *(int(record.get(name) or 0) for name in TOKEN_FIELDS))

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    def __add__(self, other: Usage) -> Usage:
        return Usage(*(a + b for a, b in zip(astuple(self), astuple(other))))

    def __sub__(self, other: Usage) -> Usage:
        return Usage(*(a - b for a, b in zip(astuple(self), astuple(other))))

    def __str__(self) -> str:
        return (f"${self.cost_usd:.4f}, {self.calls:,} call{'' if self.calls == 1 else 's'}, "
                f"{self.prompt_tokens:,} input + {self.completion_tokens:,} output tokens "
                f"({self.reasoning_tokens:,} reasoning)")


class SpendLedger:
    """Thread-safe, persistent ledger of the LiteLLM cost (USD), calls and tokens. Every call is also appended to
    <name>_calls.jsonl. by_file: the usage of the calls this instance recorded, per document file name."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.log_path = self.path.with_name(self.path.stem + "_calls.jsonl")
        self._lock = threading.Lock()
        data = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {}
        tokens = ([int(data.get(name) or 0) for name in TOKEN_FIELDS] if "prompt_tokens" in data
                  else self._logged_tokens())
        self.total = Usage(float(data.get("spent_usd", 0.0)), int(data.get("calls", 0)), *tokens)
        self.by_file: dict[str, Usage] = {}

    @property
    def spent(self) -> float:
        return self.total.cost_usd

    @property
    def calls(self) -> int:
        return self.total.calls

    def _logged_tokens(self) -> list[int]:
        """The tokens of the calls in the log, for a ledger written before tokens were counted."""
        tokens = dict.fromkeys(TOKEN_FIELDS, 0)
        if self.log_path.exists():
            with open(self.log_path, encoding="utf-8") as fh:
                for line in fh:
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue
                    for name in TOKEN_FIELDS:
                        tokens[name] += int(rec.get(name) or 0)
        return list(tokens.values())

    def record(self, cost: float, record: dict) -> None:
        call = Usage.of_call(cost, record)
        with self._lock:
            self.total += call
            if record.get("file_name"):
                self.by_file[record["file_name"]] = self.by_file.get(record["file_name"], Usage()) + call
            total = self.total
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"spent_usd": round(total.cost_usd, 6), "calls": total.calls,
                                       **{name: getattr(total, name) for name in TOKEN_FIELDS},
                                       "updated_at": datetime.now(timezone.utc).isoformat()}, indent=1),
                           encoding="utf-8")
            os.replace(tmp, self.path)
            with open(self.log_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({**record, "cost_usd": round(cost, 6), "spent_usd": round(total.cost_usd, 6)})
                         + "\n")

    def take_files(self) -> dict[str, Usage]:
        """The usage per file name recorded since the last take (or since the ledger was opened); starts anew."""
        with self._lock:
            files, self.by_file = self.by_file, {}
        return files


def shrink_scanned_pdf(pdf_bytes: bytes, max_bytes: int = MAX_ATTACH_BYTES) -> bytes:
    """Re-render a scanned PDF as grayscale JPEG pages in a new PDF, lowering resolution/quality until it fits
    max_bytes. Sized by pixels (long side), since scans are often embedded as oversized 72-dpi pages."""
    import pypdfium2 as pdfium

    data = pdf_bytes
    for long_px, quality in ((2400, 80), (2000, 70), (1600, 60), (1200, 50)):
        with PDFIUM:
            src = pdfium.PdfDocument(pdf_bytes)
            try:
                images, scales = [], []
                for i in range(len(src)):
                    page = src[i]
                    scale = min(long_px / max(page.get_size()), 300 / 72)
                    images.append(page.render(scale=scale, grayscale=True).to_pil().convert("L"))
                    scales.append(scale)
            finally:
                src.close()
        buf = io.BytesIO()
        images[0].save(buf, "PDF", resolution=72 * scales[0], quality=quality, save_all=True,
                       append_images=images[1:])
        data = buf.getvalue()
        if len(data) <= max_bytes:
            break
    return data


def scanned_page_chunks(pdf_bytes: bytes, pages: list[int], max_bytes: int = MAX_ATTACH_BYTES,
                        max_pages: int = TRANSCRIBE_PAGES) -> list[tuple[list[int], bytes]]:
    """[(page numbers, a PDF of those pages as grayscale JPEG images)] covering pages in order, each PDF at most
    max_bytes (a single oversized page is a chunk of its own) and max_pages pages."""
    import pypdfium2 as pdfium

    def pdf_of(images: list[tuple]) -> bytes:
        buf = io.BytesIO()
        images[0][1].save(buf, "PDF", resolution=72 * images[0][2], quality=TRANSCRIBE_QUALITY, save_all=True,
                          append_images=[im for _, im, _ in images[1:]])
        return buf.getvalue()

    chunks, cur, cur_bytes = [], [], 0
    with PDFIUM:
        src = pdfium.PdfDocument(pdf_bytes)
        try:
            for n in pages:
                page = src[n - 1]
                scale = min(TRANSCRIBE_LONG_PX / max(page.get_size()), 300 / 72)
                item = (n, page.render(scale=scale, grayscale=True).to_pil().convert("L"), scale)
                size = len(pdf_of([item]))
                if cur and (cur_bytes + size > max_bytes or len(cur) == max_pages):
                    chunks.append(([p for p, _, _ in cur], pdf_of(cur)))
                    cur, cur_bytes = [], 0
                cur.append(item)
                cur_bytes += size
        finally:
            src.close()
    if cur:
        chunks.append(([p for p, _, _ in cur], pdf_of(cur)))
    return chunks


def to_json_schema(s: dict) -> dict:
    """Gemini response_schema (upper-case types, nullable) -> JSON Schema (lower-case types, anyOf null)."""
    out = {}
    for k, v in s.items():
        if k == "type":
            out["type"] = v.lower()
        elif k == "properties":
            out["properties"] = {n: to_json_schema(p) for n, p in v.items()}
        elif k == "items":
            out["items"] = to_json_schema(v)
        elif k != "nullable":
            out[k] = v
    return {"anyOf": [out, {"type": "null"}]} if s.get("nullable") else out


class LiteLLMClient:
    """LLMClient over the LiteLLM proxy: a classification call and an extraction call per document, plus the Job Aid
    metadata call when the run extracts every field. transcript_dir caches transcriptions of scanned documents too
    large to attach (None: no cache)."""

    def __init__(self, api_base: str, api_key: str, ledger: SpendLedger, *, model: str,
                 reasoning_effort: str | None = "low", timeout: int = 240, transcript_dir: str | Path | None = None):
        self.api_base = api_base.rstrip("/")
        self.url = self.api_base + "/v1/chat/completions"
        self.model = model
        self.model_name = f"{model}+{model}"  # <classification model>+<extraction model>
        self.ledger = ledger
        self.reasoning_effort = reasoning_effort
        self.timeout = timeout
        self.transcript_dir = Path(transcript_dir) if transcript_dir else None
        self._key = api_key
        self._local = threading.local()

    def _session(self) -> requests.Session:
        s = getattr(self._local, "session", None)
        if s is None:
            s = self._local.session = requests.Session()
            s.headers.update({"Authorization": f"Bearer {self._key}", "Content-Type": "application/json"})
        return s

    def classify(self, cfg: SideConfig, doc: ParsedDocument) -> dict:
        return self._call("classification", classification_prompt(cfg, doc), doc,
                          self._schema_format("classification", classification_response_schema(cfg)), 4096,
                          params=self._reasoning(max_tokens=4096))

    def extract(self, cfg: SideConfig, doc: ParsedDocument, document_type: str) -> dict:
        return self._call("extraction", extraction_prompt(cfg, doc, document_type), doc,
                          self._schema_format("extraction", extraction_response_schema(cfg)), 8192,
                          params=self._reasoning(max_tokens=8192))

    def extract_metadata(self, cfg: SideConfig, doc: ParsedDocument) -> dict:
        """The Job Aid metadata call, sent as the contract team's extraction sends it: their system prompt, the
        document and an answer template, temperature 0, a JSON-object answer and the model's default reasoning."""
        doc = self._readable(doc)
        return self._call("metadata", user_message(cfg, doc), doc, {"type": "json_object"}, METADATA_OUTPUT_TOKENS,
                          system=system_prompt(cfg.metadata_prompt), params={"temperature": 0},
                          timeout=max(self.timeout, METADATA_TIMEOUT))

    def _readable(self, doc: ParsedDocument) -> ParsedDocument:
        """doc with its scanned pages in a form one request can carry: the PDF (re-rendered smaller if needed) when
        it fits MAX_ATTACH_BYTES, otherwise transcribed to text."""
        if not (doc.ocr_needed and doc.pdf_bytes):
            return doc
        if len(doc.pdf_bytes) > MAX_ATTACH_BYTES:
            pdf = shrink_scanned_pdf(doc.pdf_bytes)
            if len(pdf) > MAX_ATTACH_BYTES:
                return self._transcribe(doc)
            doc = replace(doc, pdf_bytes=pdf)
        return doc

    def _transcribe(self, doc: ParsedDocument) -> ParsedDocument:
        """doc with its scanned pages' text transcribed by the model, a chunk of pages per call (cached by file)."""
        path = None
        texts: dict[int, str] = {}
        if self.transcript_dir:
            path = self.transcript_dir / f"{hashlib.sha256(doc.pdf_bytes).hexdigest()}.json"
            cached = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
            if cached.get("version") == TRANSCRIBE_VERSION and cached.get("model") == self.model:
                texts = {int(p): t for p, t in cached.get("pages", {}).items()}
        todo = [p for p in doc.sparse_pages if p not in texts]
        if todo:
            chunks = scanned_page_chunks(doc.pdf_bytes, todo)
            log.info("transcribing %s: %d scanned pages in %d calls", doc.file_name, len(todo), len(chunks))
            try:
                with ThreadPoolExecutor(min(TRANSCRIBE_WORKERS, len(chunks))) as pool:
                    for got in pool.map(lambda c: self._transcribe_chunk(doc.file_name, *c), chunks):
                        texts.update(got)
            finally:  # keep the chunks that succeeded
                if path and texts:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(json.dumps({"file_name": doc.file_name, "model": self.model,
                                                "version": TRANSCRIBE_VERSION,
                                                "pages": {str(p): t for p, t in sorted(texts.items())}},
                                               ensure_ascii=False, indent=1), encoding="utf-8")
        page_texts = list(doc.page_texts)
        for p in doc.sparse_pages:
            page_texts[p - 1] = texts.get(p, "")
        return replace(doc, page_texts=page_texts, sparse_pages=[], pdf_bytes=None,
                       transcribed_pages=list(doc.sparse_pages))

    def _transcribe_chunk(self, file_name: str, pages: list[int], pdf: bytes) -> dict[int, str]:
        chunk = ParsedDocument(file_name=file_name, file_type="pdf", size_bytes=len(pdf), page_texts=[""] * len(pages),
                               sparse_pages=list(range(1, len(pages) + 1)), pdf_bytes=pdf)
        answer = self._call("transcription", transcription_prompt(file_name, pages), chunk, {"type": "json_object"},
                            TRANSCRIBE_OUTPUT_TOKENS,
                            params=self._reasoning(max_tokens=TRANSCRIBE_OUTPUT_TOKENS, temperature=0))
        items = [i for i in answer.get("pages") or [] if isinstance(i, dict)]
        by_number = {to_int(i.get("page")): to_str(i.get("text")) or "" for i in items}
        if not set(pages) <= set(by_number) and len(items) == len(pages):  # numbered 1..n instead: go by order
            by_number = {p: to_str(i.get("text")) or "" for p, i in zip(pages, items)}
        missing = [p for p in pages if p not in by_number]
        if missing:
            log.warning("transcription %s: no text returned for pages %s", file_name, missing)
        return {p: by_number[p] for p in pages if p in by_number}

    @staticmethod
    def _schema_format(name: str, schema: dict) -> dict:
        return {"type": "json_schema", "json_schema": {"name": name, "schema": to_json_schema(schema)}}

    def _reasoning(self, **params) -> dict:
        return {**params, "reasoning_effort": self.reasoning_effort} if self.reasoning_effort else params

    def key_info(self) -> dict:
        """Spend and budget of the (shared) proxy key, for the run log. Only non-secret fields; {} if unavailable."""
        try:
            r = self._session().get(self.api_base + "/key/info", timeout=60)
            r.raise_for_status()
            info = r.json().get("info") or {}
        except (requests.RequestException, ValueError, AttributeError) as exc:
            log.warning("could not read LiteLLM key info: %s", exc)
            return {}
        return {k: info.get(k) for k in ("key_alias", "spend", "max_budget", "budget_duration", "budget_reset_at")}

    def _call(self, kind: str, prompt: str, doc: ParsedDocument, response_format: dict, max_tokens: int, *,
              system: str | None = None, params: dict | None = None, timeout: int | None = None) -> dict:
        """One chat completion. max_tokens is the worst-case output, for the cost recorded when the proxy doesn't
        answer; params (e.g. max_tokens, reasoning_effort, temperature) go into the request body as given."""
        content = []
        attach = bool(doc.ocr_needed and doc.pdf_bytes)
        pdf = doc.pdf_bytes if attach else None
        shrunk = bool(pdf and len(pdf) > MAX_ATTACH_BYTES)
        if shrunk:
            pdf = shrink_scanned_pdf(pdf)
        if attach:  # scanned page(s): the model reads the page images
            content.append({"type": "file", "file": {
                "file_data": "data:application/pdf;base64," + base64.b64encode(pdf).decode("ascii")}})
        content.append({"type": "text", "text": prompt})
        messages = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": content}]
        body = {"model": self.model, "messages": messages, "response_format": response_format, **(params or {})}
        est_tokens_in = (len(prompt) + len(system or "")) / 2.5 + (doc.page_count * PDF_PAGE_TOKENS if attach else 0)
        estimate = est_tokens_in * PRICE_IN + max_tokens * PRICE_OUT
        masked = False
        for attempt in range(1, MAX_ATTEMPTS + 1):
            rec = {"at": datetime.now(timezone.utc).isoformat(), "file_name": doc.file_name, "call": kind,
                   "attempt": attempt, "pdf_attached": attach}
            if attach:
                rec.update(attach_bytes=len(pdf), attach_shrunk=shrunk)
            t0 = time.time()
            try:
                resp = self._session().post(self.url, json=body, timeout=timeout or self.timeout)
            except requests.RequestException as exc:
                # the proxy may still have run the request: count the worst case
                self.ledger.record(estimate, {**rec, "error": type(exc).__name__, "cost_source": "estimate"})
                if attempt == MAX_ATTEMPTS:
                    raise RuntimeError(f"LiteLLM request failed: {type(exc).__name__}: {exc}") from exc
                log.warning("%s %s: %s, retrying (%d/%d)", kind, doc.file_name, type(exc).__name__, attempt, MAX_ATTEMPTS)
                time.sleep(min(60, 2 ** attempt + random.random()))
                continue
            usage = {}
            data = None
            try:
                data = resp.json()
                usage = (data.get("usage") or {}) if isinstance(data, dict) else {}
            except ValueError:
                pass
            cost, source = _cost(resp, usage)
            details = usage.get("completion_tokens_details") or {}
            rec.update(status=resp.status_code, seconds=round(time.time() - t0, 2),
                       prompt_tokens=usage.get("prompt_tokens"), completion_tokens=usage.get("completion_tokens"),
                       reasoning_tokens=details.get("reasoning_tokens"), cost_source=source,
                       key_spend=resp.headers.get("x-litellm-key-spend"))
            if resp.status_code != 200 or not isinstance(data, dict):
                self.ledger.record(cost, {**rec, "error": (resp.text or "")[:300]})
                flagged = _armor_info_types(data) if resp.status_code == 400 and not masked else []
                if flagged and attempt < MAX_ATTEMPTS:
                    masked = True
                    safe = mask_sensitive(prompt, flagged)
                    if safe != prompt:  # resend once with the numbers Model Armor took for personal data masked
                        log.warning("%s %s: Model Armor flagged %s, resending with those numbers masked", kind,
                                    doc.file_name, ", ".join(flagged))
                        prompt = safe
                        content[-1] = {"type": "text", "text": prompt}
                        continue
                if resp.status_code in RETRY_STATUS and attempt < MAX_ATTEMPTS:
                    log.warning("%s %s: HTTP %s, retrying (%d/%d)", kind, doc.file_name, resp.status_code, attempt,
                                MAX_ATTEMPTS)
                    time.sleep(min(60, 2 ** attempt + random.random()))
                    continue
                raise RuntimeError(f"LiteLLM HTTP {resp.status_code}: {(resp.text or '')[:500]}")
            choice = (data.get("choices") or [{}])[0]
            text = (choice.get("message") or {}).get("content")
            rec["finish_reason"] = choice.get("finish_reason")
            try:
                parsed = _parse_json(text)
            except ValueError as exc:
                self.ledger.record(cost, {**rec, "error": f"invalid JSON: {exc}"})
                if attempt < MAX_ATTEMPTS:
                    continue
                raise RuntimeError(f"invalid JSON from model (finish_reason={choice.get('finish_reason')})") from exc
            self.ledger.record(cost, rec)
            return parsed
        raise RuntimeError("unreachable")


def _armor_info_types(data) -> list[str]:
    """The info types (e.g. CREDIT_CARD_NUMBER) that the gateway's Model Armor sensitive-data filter found in a
    refused request; [] for any other error."""
    try:
        sdp = data["error"]["provider_specific_fields"]["model_armor_response"]["sanitizationResult"][
            "filterResults"]["sdp"]
    except (KeyError, TypeError):
        return []
    found: list[str] = []

    def walk(o):
        if isinstance(o, dict):
            if isinstance(o.get("infoType"), str) and o["infoType"] not in found:
                found.append(o["infoType"])
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(sdp)
    return found


def _cost(resp: requests.Response, usage: dict) -> tuple[float, str]:
    h = resp.headers.get("x-litellm-response-cost")
    try:
        if h not in (None, "", "None"):
            return max(float(h), 0.0), "header"
    except ValueError:
        pass
    return (usage.get("prompt_tokens") or 0) * PRICE_IN + (usage.get("completion_tokens") or 0) * PRICE_OUT, "usage"


def _parse_json(text: str | None) -> dict:
    if not text:
        raise ValueError("empty response")
    t = re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", text)
    out = json.loads(t)
    if not isinstance(out, dict):
        raise ValueError("response is not a JSON object")
    return out
