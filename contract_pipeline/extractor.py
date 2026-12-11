"""Stage 1: one file -> one result row (classification, Job Aid fields, client name, identifiers, citations).

No BigQuery access here. The result is the document-table row plus cited_references (what the document says it
amends, is issued under, ...). The linker (stage 2) resolves the client name to client_id, turns the citations into
document_relationships rows, builds document_hierarchy, resolves inherited values and applies defaults.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from pathlib import Path
from statistics import mean

from . import PIPELINE_VERSION
from .clients import CLIENT_NAME_SOURCES
from .config import SideConfig
from .llm import BudgetExceeded, LLMClient
from .normalize import (coerce, counterparty_aliases, counterparty_key, is_empty, is_own_entity, legal_name_key,
                        normalize_currency, normalize_payment_terms, to_date, to_int, to_str, verify_quote)
from .parse import ParsedDocument, parse_bytes
from .prompts import prompt_version
from .schema import EXECUTION_STATUSES, table_columns

ID_KINDS = ("agreement_numbers", "docusign_envelope_ids", "template_ids", "other_ids")
_POST = {"payment_terms": normalize_payment_terms, "currency": normalize_currency}


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def document_uuid(side: str, file_name: str) -> str:
    """document_id: UUIDv5 of '<side>/<file_name>' (file_name = path relative to the side's input folder), so the
    same file always gets the same id, wherever the input folder is."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"{side}/{file_name}"))


def empty_value(f):
    return [] if f.type in ("string_list", "struct_list") else None


def counterparty_name(cfg: SideConfig, row: dict) -> str | None:
    """The counterparty as extracted: counterparty_field, else the fallback field."""
    return row.get(cfg.counterparty_field) or \
        (row.get(cfg.counterparty_fallback_field) if cfg.counterparty_fallback_field else None)


def aliases_of(cfg: SideConfig, row: dict) -> list[str]:
    """counterparty_aliases of a row: former and d/b/a names stated in its counterparty name or on page 1."""
    return counterparty_aliases(row.get("first_page_text"), counterparty_name(cfg, row), row.get("counterparty_key"),
                                cfg.own_entities)


def empty_row(cfg: SideConfig) -> dict:
    row = {c["name"]: ([] if c["mode"] == "REPEATED" else None) for c in table_columns(cfg)}
    row["identifiers"] = {k: [] for k in ID_KINDS}
    return row


def provenance(field_name: str, source: str, **kw) -> dict:
    p = {"field_name": field_name, "source": source, "source_document_id": None, "page": None,
         "evidence_quote": None, "confidence": None, "quote_verified": None}
    p.update(kw)
    return p


def _conf(v) -> float | None:
    try:
        return round(min(max(float(v), 0.0), 1.0), 3)
    except (TypeError, ValueError):
        return None


def _base_row(cfg, data, file_name, source_uri, uploaded_at, llm, first_page_only, now) -> dict:
    """Document-table row plus cited_references (not a table column: the linker stores citations as
    document_relationships rows)."""
    row = empty_row(cfg)
    row.update(document_id=document_uuid(cfg.side, file_name), file_name=file_name, gcs_uri=source_uri,
               file_type=Path(file_name).suffix.lower().lstrip(".") or None, file_size_bytes=len(data),
               uploaded_at=uploaded_at, pipeline_version=PIPELINE_VERSION,
               prompt_version=prompt_version(cfg.field_set, first_page_only), model_name=getattr(llm, "model_name", None),
               extracted_at=now, row_updated_at=now, cited_references=[])
    return row


def failed_row(cfg: SideConfig, data: bytes, file_name: str, error: str, *, source_uri=None, uploaded_at=None,
               llm=None, first_page_only=False, now=None) -> dict:
    row = _base_row(cfg, data, file_name, source_uri, uploaded_at, llm, first_page_only, now or utcnow())
    row.update(processing_status="FAILED", error_message=str(error)[:2000], needs_review=True,
               review_reasons=["processing: failed - see error_message"],
               field_provenance=[provenance(f.name, "NOT_FOUND") for f in cfg.fields] + [provenance("client_name", "NOT_FOUND")])
    return row


def _merge_identifiers(doc: ParsedDocument, llm_ids: dict | None, row: dict) -> dict:
    out = {k: set(doc.identifiers.get(k, [])) for k in ID_KINDS}
    for k in ID_KINDS:
        out[k] |= {s for s in (to_str(x) for x in (llm_ids or {}).get(k) or []) if s}
    if row.get("agreement_id"):
        out["agreement_numbers"].add(row["agreement_id"])
    if row.get("template_id"):
        out["template_ids"].add(row["template_id"])
    out["docusign_envelope_ids"] = {x.upper() for x in out["docusign_envelope_ids"]}
    return {k: sorted(v) for k, v in out.items()}


def _clean_reference(cfg: SideConfig, ref: dict) -> dict | None:
    rel = ref.get("relationship")
    if rel not in cfg.relationship_types or rel == "VERSION_OF":
        rel = "RELATED_TO"
    rtype = ref.get("referenced_document_type")
    out = {
        "relationship": rel,
        "referenced_document_type": rtype if rtype in cfg.doc_type_codes else None,
        "referenced_title": to_str(ref.get("referenced_title")),
        "referenced_date": to_date(ref.get("referenced_date")),
        "referenced_identifier": to_str(ref.get("referenced_identifier")),
        "evidence_quote": (to_str(ref.get("evidence_quote")) or "")[:1000] or None,
        "page": to_int(ref.get("page")),
    }
    if not any(out[k] for k in ("referenced_title", "referenced_date", "referenced_identifier", "referenced_document_type")):
        return None
    return out


def _client(cfg: SideConfig, item: dict | None, doc: ParsedDocument, doc_id: str
            ) -> tuple[dict, dict, float | None, list[str]]:
    """The client as written on page 1 (the linker turns it into client_id): (client_name and client_name_source,
    provenance entry, confidence, review reasons). A name that is not a company name, is one of our own entities or
    was found after page 1 is ignored."""
    item = item or {}
    name = to_str(item.get("name"))
    page, quote, conf = to_int(item.get("page")), to_str(item.get("quote")), _conf(item.get("confidence"))
    why = None
    if name:
        key = legal_name_key(name)
        if not key:
            why = "not a name"
        elif is_own_entity(key, cfg.own_entities):
            why = "a CoreLogic/Cotality entity"
        elif page is not None and page != 1:
            why = f"found on page {page}, not page 1"
    if not name or why:
        reasons = [f"field: client_name {name!r} ignored: {why}"] if why else []
        return {"client_name": None, "client_name_source": None}, provenance("client_name", "NOT_FOUND"), None, reasons
    source = item.get("source")
    verified = None if page in doc.sparse_pages else verify_quote(quote, doc.page_texts, page)
    reasons = []
    if conf is not None and conf < cfg.review_rules.get("min_field_confidence", 0.7):
        reasons.append(f"field: low confidence client_name ({conf})")
    if verified is False:
        reasons.append("field: evidence quote not found in document text for client_name")
    values = {"client_name": name, "client_name_source": source if source in CLIENT_NAME_SOURCES else None}
    prov = provenance("client_name", "DOCUMENT", source_document_id=doc_id, page=page,
                      evidence_quote=quote[:1000] if quote else None, confidence=conf, quote_verified=verified)
    return values, prov, conf, reasons


def process_document(cfg: SideConfig, data: bytes, file_name: str, *, llm: LLMClient, source_uri: str | None = None,
                     uploaded_at: str | None = None, first_page_only: bool = False, now: str | None = None
                     ) -> tuple[dict, ParsedDocument | None]:
    """Returns (row, parsed document). data is the whole original file; first_page_only reads only its page 1.
    An unparseable file or a failed LLM call (e.g. a guardrail block) gives a FAILED row with the reason;
    BudgetExceeded propagates so the caller can stop the run."""
    now = now or utcnow()
    common = dict(source_uri=source_uri, uploaded_at=uploaded_at, llm=llm, first_page_only=first_page_only, now=now)
    try:
        doc = parse_bytes(data, file_name, first_page_only=first_page_only)
    except Exception as exc:  # unsupported / corrupt file: keep it visible in the table for review
        return failed_row(cfg, data, file_name, f"parse: {exc}", **common), None
    try:
        row = _extract(cfg, data, file_name, doc, llm, source_uri=source_uri, uploaded_at=uploaded_at,
                       first_page_only=first_page_only, now=now)
    except BudgetExceeded:
        raise
    except Exception as exc:
        row = failed_row(cfg, data, file_name, f"llm: {exc}", **common)
        row.update(file_type=doc.file_type, page_count=doc.total_pages)
    return row, doc


def _extract(cfg: SideConfig, data: bytes, file_name: str, doc: ParsedDocument, llm: LLMClient, *, source_uri,
             uploaded_at, first_page_only, now) -> dict:
    row = _base_row(cfg, data, file_name, source_uri, uploaded_at, llm, first_page_only, now)
    doc_id = row["document_id"]
    row.update(file_type=doc.file_type, page_count=doc.total_pages, ocr_used=doc.ocr_needed,
               first_page_text=(doc.page_texts[0] if doc.page_texts else None) or None)
    rules = cfg.review_rules
    reasons: list[str] = []

    cls = llm.classify(cfg, doc) or {}
    dtype = cls.get("document_type")
    if dtype not in cfg.doc_type_codes:
        reasons.append(f"classification: invalid type {dtype!r}")
        dtype = "OTHER"
    cconf = _conf(cls.get("confidence"))
    row.update(document_type=dtype, document_subtype=to_str(cls.get("document_subtype")),
               classification_confidence=cconf, classification_reason=to_str(cls.get("reason")))
    if cconf is None or cconf < rules.get("min_classification_confidence", 0.8):
        reasons.append(f"classification: low confidence ({cconf})")
    if dtype == "OTHER":
        reasons.append("classification: document type OTHER")

    ext = llm.extract(cfg, doc, dtype) or {}
    values = ext.get("fields") or {}
    na = cfg.not_applicable_for(dtype)
    prov, found = [], []
    for f in cfg.fields:
        if f.from_classification:
            row[f.name] = cfg.doc_type_label(dtype)
            prov.append(provenance(f.name, "CLASSIFICATION", source_document_id=doc_id, confidence=cconf))
            continue
        if f.name in na:
            row[f.name] = empty_value(f)
            prov.append(provenance(f.name, "NOT_APPLICABLE"))
            continue
        item = values.get(f.name) or {}
        val = coerce(item.get("value"), f.type, f.struct_fields)
        if f.name in _POST and val:
            val = _POST[f.name](val)
        if is_empty(val):
            row[f.name] = empty_value(f)
            prov.append(provenance(f.name, "NOT_FOUND"))
            continue
        page, quote, conf = to_int(item.get("page")), to_str(item.get("quote")), _conf(item.get("confidence"))
        verified = None if page in doc.sparse_pages else verify_quote(quote, doc.page_texts, page)
        row[f.name] = val
        prov.append(provenance(f.name, "DOCUMENT", source_document_id=doc_id, page=page,
                               evidence_quote=quote[:1000] if quote else None, confidence=conf, quote_verified=verified))
        if conf is not None:
            found.append(conf)
            if conf < rules.get("min_field_confidence", 0.7):
                reasons.append(f"field: low confidence {f.name} ({conf})")
        if verified is False:
            reasons.append(f"field: evidence quote not found in document text for {f.name}")

    client, client_prov, client_conf, client_reasons = _client(cfg, ext.get("client"), doc, doc_id)
    row.update(client)
    prov.append(client_prov)
    reasons += client_reasons
    if client_conf is not None:
        found.append(client_conf)

    status = ext.get("execution_status")
    row.update(
        field_provenance=prov,
        execution_status=status if status in EXECUTION_STATUSES else "UNKNOWN",
        identifiers=_merge_identifiers(doc, ext.get("identifiers"), row),
        cited_references=[r for r in (_clean_reference(cfg, x) for x in ext.get("cited_references") or []) if r],
        counterparty_key=counterparty_key(counterparty_name(cfg, row)),
        extraction_confidence=round(mean(found), 3) if found else None,
        processing_status="SUCCESS", review_reasons=reasons, needs_review=bool(reasons),
    )
    row["counterparty_aliases"] = aliases_of(cfg, row)
    return row
