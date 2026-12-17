"""What changed from one document to a later one, as the LLM finds it by reading both documents.

The model gets both documents' full text (scanned pages transcribed by the model, as the pipeline does, cached in
output/transcripts), how the pipeline links them, and both documents' extracted fields as a guide. It returns a summary
and every change in substance: what changed, CHANGED / ADDED / REMOVED, the earlier and later value or wording, how
significant it is, what it means and the pages and quote it is on. Nothing here compares values itself: the model
decides what changed.

Each check costs a model call, so a check is kept on disk (output/change_checks), keyed by the two documents, their
stored rows' update times, the model and CHECK_VERSION: a document re-extracted or corrected is checked again. The
spend is recorded in the UI's ledger (output/assistant_spend.json).
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd

from core import changes, data, documents, review
from contract_pipeline import llm, parse  # noqa: E402 - core.data puts the project root on sys.path
from contract_pipeline.prompts import render  # noqa: E402

CHECK_VERSION = "c1"  # bump when prompts/document_changes.txt, the schema or the inputs change: re-checks every pair
TEXT_LIMIT = 250_000  # characters of each document's text sent to the model
MAX_TOKENS = 32768
TIMEOUT = 600

CHANGED, ADDED, REMOVED = "Changed", "Added", "Removed"
CHANGE_KINDS = [CHANGED, ADDED, REMOVED]
HIGH, MEDIUM, LOW = "High", "Medium", "Low"
SIGNIFICANCE = [HIGH, MEDIUM, LOW]
_KINDS = {"CHANGED": CHANGED, "ADDED": ADDED, "REMOVED": REMOVED}
_LEVELS = {"HIGH": HIGH, "MEDIUM": MEDIUM, "LOW": LOW}
_PARTY = {"seller": "Cotality customer (sell-side contracts)", "vendor": "Cotality vendor (buy-side contracts)"}

# What a change means for each relationship between the earlier document and the later one.
GUIDANCE = {
    "VERSION_OF": "The earlier document is an earlier copy (a draft or a partially signed copy) of the later one, the "
                  "latest copy of the same document: report every difference, including signatures, names, titles "
                  "and dates added when it was signed.",
    "AMENDS_AND_RESTATES": "The later document amends and restates the earlier agreement and replaces all its terms: "
                           "report every term it changes, adds or drops.",
    "AMENDS": "The later document amends the earlier agreement: report the terms it changes, adds or deletes, with "
              "the earlier agreement's value and the amended one. Terms the amendment does not mention stay in force "
              "and are not changes.",
    "RENEWS": "The later document renews or extends the earlier agreement: report the new term, dates, prices and any "
              "other terms that differ from the earlier agreement.",
    "TERMINATES": "The later document ends, cancels or does not renew the earlier agreement: report what ends, from "
                  "when, the notice given and what survives or is still owed.",
    "ISSUED_UNDER": "The later document is issued under the earlier agreement (an order or SOW under a master "
                    "agreement): report the terms it sets or overrides; terms of the agreement it does not repeat are "
                    "not changes.",
    "ADDENDUM_TO": "The later document is an addendum to the earlier one: report the terms it adds or changes; terms "
                   "it does not repeat are not changes.",
    "RELATED_TO": "The documents are related: report the differences in their terms.",
}

_RESPONSE_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "summary": {"type": "STRING"},
        "changes": {"type": "ARRAY", "items": {
            "type": "OBJECT",
            "properties": {
                "topic": {"type": "STRING"},
                "field": {"type": "STRING", "nullable": True},
                "kind": {"type": "STRING", "enum": list(_KINDS)},
                "earlier": {"type": "STRING", "nullable": True},
                "later": {"type": "STRING", "nullable": True},
                "significance": {"type": "STRING", "enum": list(_LEVELS)},
                "explanation": {"type": "STRING"},
                "earlier_page": {"type": "INTEGER", "nullable": True},
                "later_page": {"type": "INTEGER", "nullable": True},
                "later_quote": {"type": "STRING", "nullable": True},
            },
            "required": ["topic", "kind", "significance", "explanation"],
        }},
    },
    "required": ["summary", "changes"],
}


class CheckError(RuntimeError):
    """The documents could not be compared: the message says why, for the page to show."""


@dataclass(frozen=True)
class AIChange:
    topic: str
    field: str | None  # the extracted field (column) it is about
    kind: str  # CHANGED, ADDED or REMOVED
    earlier: str
    later: str
    significance: str  # HIGH, MEDIUM or LOW
    explanation: str
    earlier_page: int | None
    later_page: int | None
    quote: str | None


@dataclass(frozen=True)
class Check:
    """What the model found changed from ``before_id`` to ``after_id``."""
    before_id: str
    after_id: str
    relationship: str
    summary: str
    changes: tuple[AIChange, ...]
    model: str
    checked_at: str
    note: str | None = None  # what the model could not read

    def counts(self) -> dict[str, int]:
        return {kind: sum(c.kind == kind for c in self.changes) for kind in CHANGE_KINDS}

    def fields(self) -> set[str]:
        """The extracted fields (columns) the changes are about."""
        return {c.field for c in self.changes if c.field}

    def headline(self, limit: int = 3) -> str:
        """The most significant changes in one line: 'Effective date: 01 Jan 2023 → 01 Jan 2024 · +2 more'."""
        if not self.changes:
            return "No changes in substance"
        parts = []
        for c in self.changes[:limit]:
            if c.kind == CHANGED and (c.earlier or c.later):
                parts.append(f"{c.topic}: {data.truncate(c.earlier or 'not stated', 40)} → "
                             f"{data.truncate(c.later or 'not stated', 40)}")
            else:
                parts.append(f"{c.topic} {c.kind.lower()}")
        more = len(self.changes) - limit
        return " · ".join(parts) + (f" · +{more} more" if more > 0 else "")


# ------------------------------------------------------------------ cache
def _model() -> str:
    return data.settings().assistant_model


def _cache_dir() -> Path:
    return data.settings().output_dir / "change_checks"


def _key(before: pd.Series, after: pd.Series, relationship: str) -> str:
    parts = [CHECK_VERSION, _model(), relationship, str(before["document_id"]), str(before["row_updated_at"]),
             str(after["document_id"]), str(after["row_updated_at"])]
    return hashlib.sha256("\x1f".join(parts).encode()).hexdigest()[:32]


def _from_json(payload: dict) -> Check:
    items = tuple(AIChange(**item) for item in payload.pop("changes", []))
    return Check(changes=items, **payload)


def cached(before: pd.Series, after: pd.Series, relationship: str) -> Check | None:
    """The kept check of the pair, or None when the model has not compared these versions of the documents yet."""
    path = _cache_dir() / f"{_key(before, after, relationship)}.json"
    try:
        return _from_json(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError):
        return None


def _keep(before: pd.Series, after: pd.Series, check: Check) -> None:
    folder = _cache_dir()
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{_key(before, after, check.relationship)}.json").write_text(
        json.dumps(asdict(check), ensure_ascii=False, indent=1), encoding="utf-8")


# ------------------------------------------------------------------ inputs
def _client() -> llm.LiteLLMClient:
    s = data.settings()
    if not (s.litellm_api_base and s.litellm_api_key):
        raise CheckError("The LLM is not configured: set LITELLM_API_BASE and LITELLM_API_KEY in .env.")
    return llm.LiteLLMClient(s.litellm_api_base, s.litellm_api_key, llm.SpendLedger(s.assistant_ledger_path),
                             model=s.assistant_model, reasoning_effort=s.reasoning_effort, timeout=TIMEOUT,
                             transcript_dir=s.transcripts_dir)


def _text(client: llm.LiteLLMClient, doc: pd.Series) -> tuple[str, str | None]:
    """The document's text with <<PAGE n>> markers, and a note when it can't be read in full."""
    ref = documents.FileRef.of(doc)
    payload = documents.file_bytes(ref)
    if not payload:
        return "", f"The file of {doc['display_name']} could not be read: {documents.missing_note(ref)}"
    parsed = parse.parse_bytes(payload, ref.name)
    if parsed.ocr_needed and parsed.pdf_bytes:
        parsed = client._transcribe(parsed)  # scanned pages: the model's transcription, cached like the pipeline's
    text = parsed.tagged_text(TEXT_LIMIT)
    if not any(t.strip() for t in parsed.page_texts):
        return "", f"{doc['display_name']} has no readable text."
    if len(text) >= TEXT_LIMIT:
        return text, f"Only the first {TEXT_LIMIT:,} characters of {doc['display_name']} were compared."
    return text, None


def _fields(cfg, row: dict[str, Any] | None) -> str:
    if row is None:
        return "(not available)"
    lines = [f"- {r.field}: {r.values[0]}" for r in changes.version_fields(cfg, [row])]
    return "\n".join(lines) or "(none)"


def _link_text(conn: changes.Connection | None, before: pd.Series, after: pd.Series) -> str:
    if conn is None:
        return f'"{before["display_name"]}" and "{after["display_name"]}" are versions of the same document.'
    names = {str(before["document_id"]): before["display_name"], str(after["document_id"]): after["display_name"]}
    return (f'"{names.get(conn.from_id, conn.from_id)}" {conn.relationship} "{names.get(conn.to_id, conn.to_id)}" '
            f"({conn.label.lower()}).")


def prompt(cfg, before: pd.Series, after: pd.Series, relationship: str, link: str, texts: tuple[str, str],
           rows: tuple[dict | None, dict | None], labels: tuple[str, str]) -> str:
    catalog = "\n".join(f"- {spec.name}: {review.sentence_case(spec.label)}" for spec in cfg.fields
                        if not spec.from_classification)
    return render(
        "document_changes", party=_PARTY.get(str(before["side"]), "Cotality counterparty"),
        company_context=render("company_context"), link=link,
        relationship_guidance=GUIDANCE.get(relationship, GUIDANCE["RELATED_TO"]),
        earlier_label=labels[0], earlier_name=before["display_name"], earlier_file=before["file_label"],
        earlier_type=before["type_label"], later_label=labels[1], later_name=after["display_name"],
        later_file=after["file_label"], later_type=after["type_label"],
        field_catalog=catalog + f"\n- execution_status: {changes.EXECUTION_STATUS.label}",
        earlier_fields=_fields(cfg, rows[0]), later_fields=_fields(cfg, rows[1]),
        earlier_text=texts[0] or "(no readable text)", later_text=texts[1] or "(no readable text)")


# ------------------------------------------------------------------ the check
def _clean(value: Any) -> str:
    return " ".join(str(value).split()) if value not in (None, "") else ""


def _page(value: Any) -> int | None:
    try:
        page = int(value)
    except (TypeError, ValueError):
        return None
    return page if page > 0 else None


def parse_answer(answer: dict, fields: set[str]) -> tuple[str, tuple[AIChange, ...]]:
    """The model's summary and changes; a field the model names that is not an extracted field is dropped."""
    out = []
    for item in answer.get("changes") or []:
        if not isinstance(item, dict) or not _clean(item.get("topic")):
            continue
        field = _clean(item.get("field")).split(".")[0] or None
        out.append(AIChange(
            topic=_clean(item.get("topic")), field=field if field in fields else None,
            kind=_KINDS.get(_clean(item.get("kind")).upper(), CHANGED), earlier=_clean(item.get("earlier")),
            later=_clean(item.get("later")), significance=_LEVELS.get(_clean(item.get("significance")).upper(), LOW),
            explanation=_clean(item.get("explanation")), earlier_page=_page(item.get("earlier_page")),
            later_page=_page(item.get("later_page")), quote=_clean(item.get("later_quote")) or None))
    order = {level: i for i, level in enumerate(SIGNIFICANCE)}
    out.sort(key=lambda c: order[c.significance])  # stable: the model's order within a level
    return _clean(answer.get("summary")), tuple(out)


def check(before: pd.Series, after: pd.Series, relationship: str, *, conn: changes.Connection | None = None,
          rows: dict[str, dict] | None = None, labels: tuple[str, str] = ("earlier", "later")) -> Check:
    """Have the model compare ``before`` with the later ``after`` (dataset documents) and keep the result. ``rows``:
    the stored rows by document_id, for the extracted fields. Raises CheckError."""
    rows = rows or {}
    cfg = review.side_config(str(after["side"]))
    client = _client()
    try:
        (text_before, note_before), (text_after, note_after) = _text(client, before), _text(client, after)
    except Exception as error:  # noqa: BLE001 - Cloud Storage or a transcription failed
        raise CheckError(f"The documents could not be read: {type(error).__name__}: {error}") from error
    if not text_before and not text_after and not rows:
        raise CheckError(" ".join(n for n in (note_before, note_after) if n))
    body = prompt(cfg, before, after, relationship, _link_text(conn, before, after), (text_before, text_after),
                  (rows.get(str(before["document_id"])), rows.get(str(after["document_id"]))), labels)
    request = parse.ParsedDocument(file_name=f"{before['file_label']} → {after['file_label']}", file_type="text",
                                   size_bytes=len(body), page_texts=[""])
    try:
        answer = client._call("change_check", body, request,
                              client._schema_format("document_changes", _RESPONSE_SCHEMA), MAX_TOKENS,
                              params=client._reasoning(max_tokens=MAX_TOKENS, temperature=0))
    except Exception as error:  # noqa: BLE001 - the proxy, a guardrail or the model's answer failed
        raise CheckError(f"The model could not compare the documents: {error}") from error
    fields = {spec.name for spec in cfg.fields} | {"execution_status"}
    summary, found = parse_answer(answer, fields)
    note = " ".join(n for n in (note_before, note_after) if n) or None
    result = Check(before_id=str(before["document_id"]), after_id=str(after["document_id"]),
                   relationship=relationship, summary=summary, changes=found, model=_model(),
                   checked_at=datetime.now(timezone.utc).isoformat(timespec="seconds"), note=note)
    _keep(before, after, result)
    return result


def frame(checks: list[tuple[str, str, Check]]) -> pd.DataFrame:
    """The changes of ``checks`` ((earlier name, later name, check)) as rows, for CSV downloads."""
    rows = [{
        "earlier_document": earlier, "later_document": later, "relationship": c.relationship, "topic": ch.topic,
        "field": ch.field, "change": ch.kind, "significance": ch.significance, "earlier": ch.earlier or None,
        "later": ch.later or None, "explanation": ch.explanation, "earlier_page": ch.earlier_page,
        "later_page": ch.later_page, "quote": ch.quote, "model": c.model, "checked_at": c.checked_at,
        "earlier_document_id": c.before_id, "later_document_id": c.after_id,
    } for earlier, later, c in checks for ch in c.changes]
    columns = ["earlier_document", "later_document", "relationship", "topic", "field", "change", "significance",
               "earlier", "later", "explanation", "earlier_page", "later_page", "quote", "model", "checked_at",
               "earlier_document_id", "later_document_id"]
    out = pd.DataFrame(rows, columns=columns)
    for column in ("earlier_page", "later_page"):
        out[column] = out[column].astype("Int64")
    return out
