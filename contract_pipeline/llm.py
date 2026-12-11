"""LLM access through the Cotality LiteLLM proxy (OpenAI-compatible /v1/chat/completions), with a hard spend cap.

LiteLLMClient implements LLMClient (classify / extract). Prompts come from prompts.py and response schemas from
schema.py (Gemini format, converted to JSON Schema for response_format). Scanned pages are sent as the PDF itself so
the model reads the page images. BudgetLedger reserves the worst-case cost of every call before it is sent and settles
it with the proxy's x-litellm-response-cost afterwards, so the cumulative spend (kept in a JSON file across runs)
never exceeds the cap.
"""
from __future__ import annotations

import base64
import io
import json
import logging
import os
import random
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol

import requests

from .config import SideConfig
from .parse import PDFIUM, ParsedDocument
from .prompts import classification_prompt, extraction_prompt
from .schema import classification_response_schema, extraction_response_schema

log = logging.getLogger(__name__)

PRICE_IN, PRICE_OUT = 1.5e-6, 7.5e-6  # $/token from the proxy's /v1/model/info; used when the cost header is missing
PDF_PAGE_TOKENS = 1500  # generous input-token estimate for one attached PDF page (image + text layer)
RETRY_STATUS = (408, 429, 500, 502, 503, 504)
MAX_ATTEMPTS = 5
# Model Armor blocks attachments it cannot scan (> 4 MiB); larger scanned PDFs are re-rendered to fit under this
MAX_ATTACH_BYTES = 3 * 1024 * 1024


class LLMClient(Protocol):
    model_name: str

    def classify(self, cfg: SideConfig, doc: ParsedDocument) -> dict: ...

    def extract(self, cfg: SideConfig, doc: ParsedDocument, document_type: str) -> dict: ...


class BudgetExceeded(RuntimeError):
    """The next call could take the cumulative spend over the cap."""


class BudgetLedger:
    """Thread-safe, persistent spend ledger with a hard cap (USD). Every call is also appended to <name>_calls.jsonl."""

    def __init__(self, path: str | Path, cap_usd: float):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.log_path = self.path.with_name(self.path.stem + "_calls.jsonl")
        self.cap = float(cap_usd)
        self._lock = threading.Lock()
        self._reserved = 0.0
        data = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {}
        self.spent = float(data.get("spent_usd", 0.0))
        self.calls = int(data.get("calls", 0))

    def reserve(self, estimate: float) -> None:
        with self._lock:
            if self.spent + self._reserved + estimate > self.cap:
                raise BudgetExceeded(f"budget cap ${self.cap:.2f} reached: spent ${self.spent:.4f}, in flight "
                                     f"${self._reserved:.4f}, next call needs up to ${estimate:.4f}")
            self._reserved += estimate

    def settle(self, estimate: float, cost: float, record: dict) -> None:
        with self._lock:
            self._reserved -= estimate
            self.spent += cost
            self.calls += 1
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"cap_usd": self.cap, "spent_usd": round(self.spent, 6), "calls": self.calls,
                                       "updated_at": datetime.now(timezone.utc).isoformat()}, indent=1), encoding="utf-8")
            os.replace(tmp, self.path)
            with open(self.log_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({**record, "cost_usd": round(cost, 6), "spent_usd": round(self.spent, 6)}) + "\n")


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
    """LLMClient over the LiteLLM proxy: one classification call and one extraction call per document."""

    def __init__(self, api_base: str, api_key: str, ledger: BudgetLedger, *, model: str,
                 reasoning_effort: str | None = "low", timeout: int = 240):
        self.api_base = api_base.rstrip("/")
        self.url = self.api_base + "/v1/chat/completions"
        self.model = model
        self.model_name = f"{model}+{model}"  # <classification model>+<extraction model>
        self.ledger = ledger
        self.reasoning_effort = reasoning_effort
        self.timeout = timeout
        self._key = api_key
        self._local = threading.local()

    def _session(self) -> requests.Session:
        s = getattr(self._local, "session", None)
        if s is None:
            s = self._local.session = requests.Session()
            s.headers.update({"Authorization": f"Bearer {self._key}", "Content-Type": "application/json"})
        return s

    def classify(self, cfg: SideConfig, doc: ParsedDocument) -> dict:
        return self._call("classification", classification_prompt(cfg, doc), classification_response_schema(cfg),
                          doc, 4096)

    def extract(self, cfg: SideConfig, doc: ParsedDocument, document_type: str) -> dict:
        return self._call("extraction", extraction_prompt(cfg, doc, document_type), extraction_response_schema(cfg),
                          doc, 8192)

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

    def _call(self, kind: str, prompt: str, schema: dict, doc: ParsedDocument, max_tokens: int) -> dict:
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
        body = {"model": self.model, "messages": [{"role": "user", "content": content}], "max_tokens": max_tokens,
                "response_format": {"type": "json_schema", "json_schema": {"name": kind, "schema": to_json_schema(schema)}}}
        if self.reasoning_effort:
            body["reasoning_effort"] = self.reasoning_effort
        est_tokens_in = len(prompt) / 2.5 + (doc.page_count * PDF_PAGE_TOKENS if attach else 0)
        estimate = est_tokens_in * PRICE_IN + max_tokens * PRICE_OUT
        for attempt in range(1, MAX_ATTEMPTS + 1):
            self.ledger.reserve(estimate)
            rec = {"at": datetime.now(timezone.utc).isoformat(), "file_name": doc.file_name, "call": kind,
                   "attempt": attempt, "pdf_attached": attach}
            if attach:
                rec.update(attach_bytes=len(pdf), attach_shrunk=shrunk)
            t0 = time.time()
            try:
                resp = self._session().post(self.url, json=body, timeout=self.timeout)
            except requests.RequestException as exc:
                # the proxy may still have run the request: count the worst case
                self.ledger.settle(estimate, estimate, {**rec, "error": type(exc).__name__, "cost_source": "estimate"})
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
                self.ledger.settle(estimate, cost, {**rec, "error": (resp.text or "")[:300]})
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
                self.ledger.settle(estimate, cost, {**rec, "error": f"invalid JSON: {exc}"})
                if attempt < MAX_ATTEMPTS:
                    continue
                raise RuntimeError(f"invalid JSON from model (finish_reason={choice.get('finish_reason')})") from exc
            self.ledger.settle(estimate, cost, rec)
            return parsed
        raise RuntimeError("unreachable")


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
