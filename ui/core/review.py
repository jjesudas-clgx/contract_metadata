"""Human review: a document's extracted fields with their evidence, the reviewer's draft corrections, and recording
a decision in BigQuery.

Corrections are written to the document tables as MANUAL values with ``contract_pipeline.linker.relink``, which
relinks the document's group, so inherited values, the client and the parent links follow the correction; extracting
the file again keeps them. Every decision is appended to ``review_decisions``, from which the UI derives each
document's review status.

Draft corrections live in the session state of the review widgets (``persist_state="session"``), keyed by document
and by the stored row's version, so they survive switching documents and are discarded when the row changes.
"""
from __future__ import annotations

import getpass
import json
import os
import re
import subprocess
import sys
import time
import uuid
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from pathlib import Path, PurePosixPath
from typing import Any

import pandas as pd
import streamlit as st

from core import data, documents
from contract_pipeline.clients import ClientRegistry  # noqa: E402 - core.data puts the project root on sys.path
from contract_pipeline.config import ALL_FIELDS, PARENT_RELATIONSHIPS, FieldSpec, SideConfig, load_side  # noqa: E402
from contract_pipeline.extractor import (  # noqa: E402
    add_own_identifiers, canonical, counterparty_name, empty_value, provenance, utcnow)
from contract_pipeline.linker import relink  # noqa: E402
from contract_pipeline.normalize import counterparty_key, is_empty  # noqa: E402
from contract_pipeline.pipeline import SUFFIXES, sync_clients  # noqa: E402
from contract_pipeline.prompts import field_set_of  # noqa: E402
from contract_pipeline.store import BigQueryTableStore, LocalResultStore, plain  # noqa: E402

AUTO = "__auto__"  # hand the client or the parent back to the linker
NONE = "__none__"  # no client / no parent
AUTOMATIC = "(automatic)"  # review_decisions.changes.new_value of a choice handed back to the linker
APPLYING = ("APPROVED", "CORRECTED")  # decisions that save the reviewer's corrections
EDITABLE_TYPES = ("string", "number", "date", "integer", "boolean", "string_list")
NUMBER_TYPES = ("number", "integer")
NOT_STATED = "Not stated"
NOT_EXTRACTED = "NOT_EXTRACTED"  # a FieldView source: outside the field set the document was read with
_BOOL_OPTIONS = ["Yes", "No"]
_MIN_DATE, _MAX_DATE = date(1950, 1, 1), date(2100, 12, 31)
_TYPE_RELATIONSHIP = {"AMENDMENT": "AMENDS", "CHANGE_REQUEST": "AMENDS", "ADDENDUM": "ADDENDUM_TO",
                      "EXHIBIT": "ADDENDUM_TO", "APPENDIX": "ADDENDUM_TO", "TERMINATION_LETTER": "TERMINATES"}

QUEUE_AWAITING = "Awaiting review"
QUEUE_DECIDED = "Approved or rejected"
QUEUE_ALL = "All documents"

# The schema card's sections, for the fields of both sides; fields not listed go to OTHER_SECTION.
SECTIONS: dict[str, tuple[str, ...]] = {
    "Agreement": ("agreement_id", "agreement_name", "agreement_type", "record_type", "subtype", "status_category",
                  "status", "type_of_paper", "template_id", "awt", "brand_pillar", "notes"),
    "Parties": ("account", "customer_legal_entity_name", "client_name", "vendor_name", "corelogic_legal_entity",
                "location", "vendor_signatory_email", "corelogic_signatory"),
    "Dates and term": ("agreement_effective_date", "fully_executed_date", "expiration_date", "agreement_end_date",
                       "term_months", "perpetual", "auto_renew", "auto_renewal_term", "expiration_notice"),
    "Commercial": ("currency", "total_contract_value", "contract_acv", "contract_value", "payment_terms", "fee_type",
                   "annual_fee_increase", "agreement_line_items", "minimums", "ramp_up_pricing",
                   "setup_implementation_fees", "tiered_pricing", "price_increase_notification",
                   "price_increase_frequency"),
    "Legal and risk": ("client_termination_rights", "client_termination_notice_days", "sla_with_monetary_impact",
                       "offshore_notification", "offshore_restriction", "subcontract_restriction"),
    "Internal tracking": ("bu_code", "bu_code_cost_centre", "bu_poc", "requestor", "ai_approval_ticket", "pr_number"),
}
OTHER_SECTION = "Other fields"
SECTION_ICONS = {
    "Agreement": ":material/description:",
    "Parties": ":material/groups:",
    "Dates and term": ":material/event:",
    "Commercial": ":material/payments:",
    "Legal and risk": ":material/gavel:",
    "Internal tracking": ":material/badge:",
    OTHER_SECTION: ":material/more_horiz:",
}
_SECTION_OF = {name: section for section, names in SECTIONS.items() for name in names}
_SECTION_ORDER = {name: i for i, name in enumerate(_SECTION_OF)}

# client_name is not a Job Aid field, but reviewers correct it like one: the linker resolves the client from it.
CLIENT_NAME = FieldSpec(
    no="", name="client_name", label="Client name as written", type="string", scope="DOCUMENT", inherit=False,
    description="The client as the document names it, in the parties clause of its introduction or the opening block "
                "of page 1. The client is matched from it unless a reviewer sets the client.",
    instructions="",
)


class ReviewError(RuntimeError):
    """A decision that could not be recorded, explained for the reviewer."""


# ------------------------------------------------------------------ configuration and stored rows
@st.cache_resource(show_spinner=False)
def side_config(side: str, field_set: str | None = None) -> SideConfig:
    """The side's config with the fields of ``field_set`` (every field when it is None or unknown)."""
    try:
        return load_side(side, field_set or ALL_FIELDS)
    except ValueError:
        return load_side(side, ALL_FIELDS)


@st.cache_resource(ttl="10m", show_spinner=False)
def registry() -> ClientRegistry:
    return ClientRegistry.load()


def _table() -> BigQueryTableStore:
    return BigQueryTableStore(data.bq_client(), data.settings().bq_dataset)


def _query_row(side: str, document_id: str, columns: str = "*") -> dict[str, Any] | None:
    from google.cloud import bigquery

    s = data.settings()
    table = side_config(side).table
    job = data.bq_client().query(
        f"SELECT {columns} FROM `{s.bq_project}.{s.bq_dataset}.{table}` WHERE document_id = @id",
        job_config=bigquery.QueryJobConfig(
            query_parameters=[bigquery.ScalarQueryParameter("id", "STRING", document_id)]),
    )
    rows = [plain(dict(r.items())) for r in job.result()]
    return rows[0] if rows else None


@st.cache_data(ttl=f"{data.CACHE_MINUTES}m", max_entries=64, show_spinner=False)
def full_row(side: str, document_id: str, version: str) -> dict[str, Any] | None:
    """The document's stored row as the pipeline writes it; ``version`` (row_updated_at) keys the cache."""
    return _query_row(side, document_id)


@st.cache_resource(show_spinner=False)
def _review_table_ready() -> bool:
    _table().ensure_review_table()
    return True


def reviewer_default() -> str:
    """The signed-in user's email, else the account running the UI."""
    try:
        if st.user.is_logged_in:
            return str(st.user.get("email") or st.user.get("name") or "")
    except Exception:  # noqa: BLE001 - no authentication configured
        pass
    try:
        return getpass.getuser()
    except Exception:  # noqa: BLE001
        return ""


# ------------------------------------------------------------------ the document under review
def _gen_key(document_id: str) -> str:
    return f"rv_gen_{document_id}"


@dataclass(frozen=True, eq=False)
class Review:
    """One document under review: its dataset row, its stored table row and the config of its field set."""
    doc: pd.Series
    row: dict[str, Any]
    cfg: SideConfig
    salt: str  # changes with the stored row and when the reviewer discards the draft

    @property
    def doc_id(self) -> str:
        return str(self.doc["document_id"])

    @property
    def side(self) -> str:
        return str(self.doc["side"])

    @property
    def failed(self) -> bool:
        return self.row.get("processing_status") != "SUCCESS"

    @property
    def doc_type(self) -> str | None:
        return self.row.get("document_type")

    @property
    def min_confidence(self) -> float:
        return float(self.cfg.review_rules.get("min_field_confidence", 0.7))

    @property
    def min_classification(self) -> float:
        return float(self.cfg.review_rules.get("min_classification_confidence", 0.8))

    @property
    def manual_type(self) -> bool:
        return any(p.get("field_name") == "document_type" and p.get("source") == "MANUAL"
                   for p in self.row.get("field_provenance") or [])

    def key(self, name: str) -> str:
        return f"rv_{self.doc_id}_{self.salt}_{name}"

    def spec(self, name: str) -> FieldSpec:
        return CLIENT_NAME if name == CLIENT_NAME.name else self.cfg.field(name)


def open_review(doc: pd.Series) -> Review | None:
    """The review of a dataset document, or None when its row is no longer in the table."""
    side, doc_id = str(doc["side"]), str(doc["document_id"])
    row = full_row(side, doc_id, str(doc["row_updated_at"]))
    if row is None:
        return None
    cfg = side_config(side, field_set_of(row.get("prompt_version")))
    version = zlib.crc32(str(row.get("row_updated_at")).encode())
    return Review(doc, row, cfg, f"{version:08x}_{st.session_state.get(_gen_key(doc_id), 0)}")


def discard(document_id: str) -> None:
    """Drop the document's draft: its review widgets start again from the stored values."""
    prefix = f"rv_{document_id}_"
    for key in [k for k in st.session_state if str(k).startswith(prefix)]:
        del st.session_state[key]
    st.session_state[_gen_key(document_id)] = st.session_state.get(_gen_key(document_id), 0) + 1


def scope_text(rv: Review) -> str:
    """Which fields and pages the extraction covered, in reviewer terms, e.g. 'Relationship fields, read from page 1'.
    From prompt v3 the full field set includes the Job Aid metadata call, which reads every page even in a first-page
    run; from v4 a first-page run also reads the pages before the document's introduction when it starts after
    page 1."""
    version = rv.row.get("prompt_version") or ""
    field_set = field_set_of(version) or ALL_FIELDS
    name = "All" if field_set == ALL_FIELDS else field_set.replace("_", " ").capitalize()
    if "-full-document-" in version:
        return f"{name} fields, read from every page"
    match = re.match(r"v(\d+)-", version)
    release = int(match.group(1)) if match else 0
    pages = "page 1 up to the introduction" if release >= 4 else "page 1"
    if field_set == ALL_FIELDS and release >= 3:
        return f"All fields: contract details read from every page, parties and links from {pages}"
    return f"{name} fields, read from {pages}"


def unextracted(rv: Review) -> list[FieldSpec]:
    """The side's fields the document's field set does not cover."""
    have = {f.name for f in rv.cfg.fields}
    return [f for f in side_config(rv.side).fields if f.name not in have]


# ------------------------------------------------------------------ fields
def sentence_case(label: str) -> str:
    """'Agreement Effective Date' -> 'Agreement effective date'; acronyms and names such as CoreLogic are kept."""
    def word(token: str, first: bool) -> str:
        parts = token.split("-")
        return "-".join(p if (first and i == 0) or not (p[:1].isupper() and p[1:].islower()) else p.lower()
                        for i, p in enumerate(parts))

    return " ".join(word(token, i == 0) for i, token in enumerate(label.split(" ")))


def section_of(name: str) -> str:
    return _SECTION_OF.get(name, OTHER_SECTION)


SUBFIELD_LABELS = {"acv": "ACV", "tcv": "TCV", "bu_code": "BU code", "product_or_service": "Product or service",
                   "period_label": "Period", "unit_of_measure": "Unit", "billing_frequency": "Billing"}


def subfield_label(name: str) -> str:
    """A struct or line item sub-field's name for people, such as 'ACV' or 'Unit price'."""
    return SUBFIELD_LABELS.get(name) or data.humanize_field(name).capitalize()


def number_text(value: Any) -> str:
    """'3828000' -> '3,828,000'; '0.375' -> '0.375'."""
    number = pd.to_numeric(value, errors="coerce")
    if pd.isna(number):
        return str(value)
    return f"{float(number):,.6f}".rstrip("0").rstrip(".")


def subfield_text(name: str, kind: str | None, value: Any) -> str:
    if name == "percent":  # a fraction: 0.05 is 5%
        number = pd.to_numeric(value, errors="coerce")
        return f"{float(number) * 100:g}%" if pd.notna(number) else str(value)
    return number_text(value) if kind in NUMBER_TYPES else str(value)


def _date_of(value: Any) -> date | None:
    """A stored date (a date or an ISO string, as the pipeline writes it) as a date; None when it is not one."""
    if isinstance(value, date):
        return value if pd.notna(value) else None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:  # pandas reads the other spellings, slowly
        when = pd.to_datetime(value, errors="coerce")
        return when.date() if pd.notna(when) else None


def metadata_text(spec: FieldSpec, value: Any) -> str:
    """A stored Job Aid value as text, such as 01 May 2011 or 3,828,000; empty when there is no value."""
    if value is None or value == "" or value == [] or value == {}:
        return ""
    if spec.type == "date":
        when = _date_of(value)
        return when.strftime("%d %b %Y") if when is not None else str(value)
    if spec.type in NUMBER_TYPES:
        return number_text(value)
    if spec.type == "struct" and isinstance(value, dict):
        kinds = dict(spec.struct_fields)
        return " · ".join(f"{subfield_label(name)}: {subfield_text(name, kinds.get(name), part)}"
                          for name, part in value.items() if part not in (None, ""))
    if spec.type == "struct_list" and isinstance(value, list):
        return f"{len(value):,} item{'' if len(value) == 1 else 's'}"
    return " ".join(display_value(spec, value).split())


@dataclass(frozen=True)
class FieldView:
    spec: FieldSpec
    value: Any
    source: str  # field_provenance.source; NOT_APPLICABLE when the (draft) document type excludes the field
    confidence: float | None
    page: int | None
    quote: str | None
    verified: bool | None
    source_document_id: str | None
    required: bool
    applicable: bool
    editable: bool
    issues: tuple[str, ...]  # review reasons about this field
    # Flagged by a review reason, or required and empty. A quote the metadata call gave that is not in the text is
    # not flagged (its evidence may explain a derived value), so only its chip warns.
    attention: bool

    @property
    def name(self) -> str:
        return self.spec.name

    @property
    def label(self) -> str:
        return sentence_case(self.spec.label)

    def has_evidence(self, document_id: str) -> bool:
        """A quote on a page of this document (an inherited value's quote is in its parent)."""
        return bool(self.quote and self.page) and self.source_document_id in (None, document_id)


def field_views(rv: Review, doc_type: str | None = None) -> list[FieldView]:
    """The document's fields with their provenance; ``doc_type`` (a draft document type) decides which apply."""
    row, cfg = rv.row, rv.cfg
    prov = {p.get("field_name"): p for p in row.get("field_provenance") or []}
    required = set(cfg.review_rules.get("required_fields", []))
    na = cfg.not_applicable_for(doc_type or rv.doc_type)
    reasons = [r for r in row.get("review_reasons") or [] if r.startswith(("missing:", "field:"))]
    out = []
    for spec in (*cfg.fields, CLIENT_NAME):
        p = prov.get(spec.name) or {}
        applicable = spec.name not in na
        source = p.get("source") or "NOT_FOUND"
        if not applicable and source != "MANUAL":
            source = "NOT_APPLICABLE"
        elif applicable and source == "NOT_APPLICABLE":
            source = "NOT_FOUND"
        issues = tuple(data.parse_reason(r)[2] for r in reasons
                       if re.search(rf"\b{re.escape(spec.name)}\b", r.partition(":")[2]))
        confidence, verified, value = p.get("confidence"), p.get("quote_verified"), row.get(spec.name)
        out.append(FieldView(
            spec=spec,
            value=value,
            source=source,
            confidence=confidence,
            page=p.get("page"),
            quote=p.get("evidence_quote"),
            verified=verified,
            source_document_id=p.get("source_document_id"),
            required=spec.name in required,
            applicable=applicable,
            editable=(not rv.failed and applicable and not spec.from_classification and spec.type in EDITABLE_TYPES),
            issues=issues,
            attention=bool(issues) or (not rv.failed and spec.name in required and applicable and is_empty(value)),
        ))
    return out


def job_aid_views(rv: Review) -> list[FieldView]:
    """Every Job Aid field of the document's side in Job Aid order, with its value and provenance. Fields outside the
    field set the document was read with are NOT_EXTRACTED."""
    have = {spec.name for spec in rv.cfg.fields}
    views = field_views(replace(rv, cfg=side_config(rv.side)))
    return [view if view.name in have or view.source != "NOT_FOUND" else replace(view, source=NOT_EXTRACTED)
            for view in views if view.spec is not CLIENT_NAME]


def sections(views: list[FieldView]) -> list[tuple[str, list[FieldView]]]:
    """The views by section, in section order; fields in the order SECTIONS lists them."""
    grouped: dict[str, list[FieldView]] = {}
    for view in views:
        grouped.setdefault(section_of(view.name), []).append(view)
    return [(section, sorted(grouped[section], key=lambda v: _SECTION_ORDER.get(v.name, len(_SECTION_ORDER))))
            for section in [*SECTIONS, OTHER_SECTION] if section in grouped]


def default_focus(views: list[FieldView], document_id: str) -> FieldView | None:
    """The field whose evidence the viewer opens on: the first flagged one with a quote, else the first verified."""
    quoted = [v for v in views if v.has_evidence(document_id)]
    return (next((v for v in quoted if v.issues), None) or next((v for v in quoted if v.verified), None)
            or (quoted[0] if quoted else None))


def reason_details(row: dict[str, Any], prefix: str) -> list[str]:
    """The details of the row's review reasons with a prefix such as 'client'."""
    return [data.parse_reason(r)[2] for r in row.get("review_reasons") or [] if r.startswith(f"{prefix}:")]


@dataclass(frozen=True)
class Chip:
    label: str
    color: data.BadgeColor
    icon: str | None
    help: str


def confidence_color(confidence: float | None, minimum: float) -> data.BadgeColor:
    if confidence is None:
        return "gray"
    return "green" if confidence >= 0.9 else "yellow" if confidence >= minimum else "red"


def chip(view: FieldView, names: dict[str, str], min_confidence: float = 0.7) -> Chip:
    """The badge beside a field: its confidence, or where the value came from. names: document id -> name."""
    conf = view.confidence
    percent = f"{conf:.0%}" if conf is not None else None
    if view.source == "MANUAL":
        return Chip("Reviewer", "blue", ":material/person:", "Set by a reviewer")
    if view.source == "NOT_APPLICABLE":
        return Chip("N/A", "gray", None, "Does not apply to this document type")
    if view.source == "NOT_FOUND":
        return Chip("Not found", "gray", None, "Not found in the pages the AI read")
    if view.source == "DEFAULT":
        return Chip("Default", "gray", None, "Not stated in the document or its parent agreement: the standard "
                                             "default applies")
    if view.source == "INHERITED":
        parent = names.get(view.source_document_id or "", "its parent agreement")
        found = f" with {percent} confidence" if percent else ""
        return Chip("Inherited", "violet", ":material/subdirectory_arrow_right:",
                    f"Not stated in this document: inherited from {parent}, where it was found{found}")
    color = confidence_color(conf, min_confidence)
    if view.source == "CLASSIFICATION":
        return Chip(percent or "Type", color, None, "Follows the document type"
                    + (f", classified with {percent} confidence" if percent else ""))
    page = f" on page {view.page}" if view.page else ""
    evidence = {True: "The quote was found in the text.", False: "The quote was not found in the text: check it.",
                None: "The quote could not be checked against the text."}[view.verified]
    return Chip(percent or "Extracted", color, ":material/warning:" if view.verified is False else None,
                f"Extracted{page}" + (f" with {percent} confidence" if percent else "") + f". {evidence}")


def display_value(spec: FieldSpec, value: Any) -> str:
    """A stored value as text for a read-only field or a change summary."""
    if value is None or value == "" or is_empty(value):
        return ""
    if spec.type == "boolean":
        return "Yes" if value else "No"
    if spec.type == "string_list":
        return ", ".join(map(str, value))
    if spec.type == "struct" and isinstance(value, dict):
        return " · ".join(f"{data.humanize_field(k)}: {v}" for k, v in value.items() if v not in (None, ""))
    if spec.type == "struct_list" and isinstance(value, list):
        return f"{len(value)} item{'s' if len(value) != 1 else ''}"
    return str(value)


def text_value(value: Any) -> str | None:
    """A value as review_decisions.changes stores it: text, JSON for lists and structs, NULL when empty."""
    if value is None or value == "" or value == [] or value == {}:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return str(value)


# ------------------------------------------------------------------ inputs
def _as_date(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10]) if value else None
    except ValueError:
        return None


def initial(spec: FieldSpec, value: Any) -> Any:
    """A stored value as its input widget holds it."""
    if spec.type == "date":
        return _as_date(value)
    if spec.type == "integer":
        return int(value) if value is not None else None
    if spec.type == "boolean":
        return None if value is None else _BOOL_OPTIONS[0 if value else 1]
    if spec.type == "string_list":
        return [str(v) for v in value or []]
    return "" if value is None else str(value)


def from_widget(spec: FieldSpec, raw: Any) -> tuple[Any, str | None]:
    """(value as the table stores it, error) of an input widget's value."""
    if spec.type == "date" and isinstance(raw, date):
        raw = raw.isoformat()
    elif spec.type == "boolean" and isinstance(raw, str):
        raw = {"Yes": True, "No": False}.get(raw)
    value = canonical(spec, raw)
    entered = raw not in (None, "") and not (isinstance(raw, str) and not raw.strip())
    if entered and value is None and spec.type in ("number", "integer", "date"):
        return None, {"date": "Enter a date"}.get(spec.type, "Enter a number")
    return value, None


def field_input(rv: Review, view: FieldView) -> None:
    """The field's input: editable, or a read-only box for a value reviewers can't change here."""
    spec = view.spec
    if not view.editable:
        shown = display_value(spec, view.value)
        st.text_input(view.label, value=shown, disabled=True, label_visibility="collapsed",
                      key=f"{rv.key('ro_' + view.name)}_{zlib.crc32(shown.encode())}")
        return
    common: dict[str, Any] = {"key": rv.key(view.name), "label_visibility": "collapsed", "persist_state": "session"}
    value = initial(spec, view.value)
    if spec.type == "date":
        st.date_input(view.label, value=value, min_value=min(_MIN_DATE, value or _MIN_DATE),
                      max_value=max(_MAX_DATE, value or _MAX_DATE), format="YYYY-MM-DD", **common)
    elif spec.type == "integer":
        st.number_input(view.label, value=value, step=1, placeholder=NOT_STATED, **common)
    elif spec.type == "boolean":
        st.selectbox(view.label, _BOOL_OPTIONS, index=None if value is None else _BOOL_OPTIONS.index(value),
                     placeholder=NOT_STATED, **common)
    elif spec.type == "string_list":
        st.multiselect(view.label, value, default=value, accept_new_options=True, placeholder="Add a value",
                       **common)
    else:
        st.text_input(view.label, value=value, placeholder=NOT_STATED, **common)


def type_codes(rv: Review) -> list[str]:
    codes = rv.cfg.doc_type_codes
    return codes if rv.doc_type in codes or rv.doc_type is None else [*codes, rv.doc_type]


def type_label(code: str | None) -> str:
    return data.TYPE_LABELS.get(code or "", code or data.UNCLASSIFIED)


def type_input(rv: Review) -> None:
    codes = type_codes(rv)
    st.selectbox("Document type", codes, index=codes.index(rv.doc_type) if rv.doc_type in codes else None,
                 format_func=type_label, key=rv.key("document_type"), label_visibility="collapsed",
                 persist_state="session", disabled=rv.failed, placeholder=data.UNCLASSIFIED)


def draft_type(rv: Review) -> str | None:
    """The document type in the draft, before or after its input is drawn."""
    value = st.session_state.get(rv.key("document_type"))
    return value if value in rv.cfg.doc_type_codes else rv.doc_type


def client_default(row: dict[str, Any]) -> str:
    """The client choice that matches the stored row: a reviewer's client, else AUTO."""
    return (row.get("client_id") or NONE) if row.get("client_match") == "MANUAL" else AUTO


def client_choices(clients: pd.DataFrame, current: str) -> dict[str, str]:
    """Client choice -> label: automatic, no client, then every client in the clients table by name."""
    ordered = clients.sort_values("client_name", key=lambda s: s.str.lower())
    choices = {AUTO: f"Automatic · {current}", NONE: "No client"}
    choices.update({cid: f"{name} ({code})" if isinstance(code, str) and code else str(name)
                    for cid, name, code in zip(ordered["client_id"], ordered["client_name"], ordered["client_code"])})
    return choices


def client_input(rv: Review, choices: dict[str, str]) -> None:
    default = client_default(rv.row)
    options = list(choices) if default in choices else [*choices, default]
    st.selectbox("Client", options, index=options.index(default), format_func=lambda c: choices.get(c, c),
                 key=rv.key("client"), label_visibility="collapsed", persist_state="session", disabled=rv.failed)


@dataclass(frozen=True)
class ParentState:
    choice: str  # the reviewer's parent: a document id or NONE; AUTO when the linker chooses
    relationship: str  # relationship offered for a reviewer's parent
    current: str | None  # the parent the document has now, however it was found
    current_relationship: str | None
    method: str | None  # how the current parent was found, in words
    cited: tuple[str, ...] = ()  # parent agreements the document cites that are not uploaded


def parent_state(rels: pd.DataFrame, doc: pd.Series) -> ParentState:
    mine = rels[rels["side"].eq(doc["side"]) & rels["from_document_id"].eq(doc["document_id"])]
    manual = mine[mine["link_method"].eq("MANUAL") & mine["citation_index"].isna()]
    current = doc["parent_document_id"] if isinstance(doc["parent_document_id"], str) else None
    current_rel = doc["parent_relationship"] if isinstance(doc["parent_relationship"], str) else None
    parent_link = mine[mine["is_parent_link"]]
    method = str(parent_link["method_label"].iloc[0]) if len(parent_link) else None
    choice, relationship = AUTO, None
    if len(manual):
        link = manual.iloc[0]
        choice = link["to_document_id"] if isinstance(link["to_document_id"], str) else NONE
        relationship = link["relationship"] if link["relationship"] in PARENT_RELATIONSHIPS else None
    relationship = relationship or (current_rel if current_rel in PARENT_RELATIONSHIPS else None) \
        or _TYPE_RELATIONSHIP.get(doc["document_type"], "ISSUED_UNDER")
    cited = mine[mine["status"].eq(data.LINK_UNRESOLVED) & mine["relationship"].isin(PARENT_RELATIONSHIPS)]
    return ParentState(choice, relationship, current, current_rel, method, tuple(dict.fromkeys(cited["citation"])))


def parent_candidates(docs: pd.DataFrame, doc: pd.Series) -> pd.DataFrame:
    """Documents that can be the parent: same side, processed, not the document or one of its descendants; the
    document's client first."""
    same = docs[docs["side"].eq(doc["side"])]
    children: dict[str, list[str]] = {}
    for child, parent in zip(same["document_id"], same["parent_document_id"]):
        if isinstance(parent, str):
            children.setdefault(parent, []).append(child)
    excluded, todo = {doc["document_id"]}, [doc["document_id"]]
    while todo:
        for child in children.get(todo.pop(), []):
            if child not in excluded:
                excluded.add(child)
                todo.append(child)
    out = same[same["processing_status"].ne("FAILED") & ~same["document_id"].isin(excluded)]
    client = doc["client_id"] if isinstance(doc["client_id"], str) else None
    out = out.assign(_other=~out["client_id"].eq(client) if client else True)
    return out.sort_values(["_other", "display_name"]).drop(columns="_other")


def parent_choices(candidates: pd.DataFrame, state: ParentState, names: dict[str, str]) -> dict[str, str]:
    """Parent choice -> label: automatic (naming the current parent), no parent, then the candidates."""
    if state.choice == AUTO and state.current:
        relation = data.RELATIONSHIP_LABELS.get(state.current_relationship or "", "Linked to")
        auto = f"Automatic · {relation.lower()} {names.get(state.current, 'a document')}"
    else:
        auto = "Automatic · picked from the agreements it cites"
    choices = {AUTO: auto, NONE: "No parent: a standalone agreement"}
    choices.update(zip(candidates["document_id"], candidates["doc_option"]))
    if state.choice not in choices:
        choices[state.choice] = names.get(state.choice, state.choice)
    return choices


def parent_input(rv: Review, choices: dict[str, str], state: ParentState) -> str:
    options = list(choices)
    return st.selectbox("Parent agreement", options, index=options.index(state.choice),
                        format_func=lambda c: choices.get(c, c), key=rv.key("parent"),
                        label_visibility="collapsed", persist_state="session", disabled=rv.failed)


def relationship_input(rv: Review, state: ParentState) -> None:
    st.selectbox("Relationship", PARENT_RELATIONSHIPS, index=PARENT_RELATIONSHIPS.index(state.relationship),
                 format_func=lambda r: data.RELATIONSHIP_LABELS.get(r, r), key=rv.key("relationship"),
                 label_visibility="collapsed", persist_state="session", disabled=rv.failed)


# ------------------------------------------------------------------ the draft
@dataclass(frozen=True)
class Draft:
    fields: dict[str, Any]  # field -> corrected value, as the table stores it
    document_type: str | None = None
    client: str | None = None  # AUTO, NONE or a client_id; None = unchanged
    parent: tuple[str, str | None] | None = None  # (AUTO, NONE or a document id; relationship); None = unchanged
    errors: dict[str, str] = field(default_factory=dict)  # field -> why its input can't be saved

    @property
    def count(self) -> int:
        return (len(self.fields) + (self.document_type is not None) + (self.client is not None)
                + (self.parent is not None))

    @property
    def changed(self) -> bool:
        return self.count > 0


def read_draft(rv: Review, views: list[FieldView], state: ParentState) -> Draft:
    """The reviewer's corrections: the inputs whose value differs from the stored one."""
    if rv.failed:
        return Draft({})
    fields, errors = {}, {}
    for view in views:
        key = rv.key(view.name)
        if not view.editable or key not in st.session_state:
            continue
        value, error = from_widget(view.spec, st.session_state[key])
        if error:
            errors[view.name] = error
        elif value != canonical(view.spec, view.value):
            fields[view.name] = value
    doc_type = draft_type(rv)
    client = st.session_state.get(rv.key("client"), client_default(rv.row))
    choice = st.session_state.get(rv.key("parent"), state.choice)
    relationship = st.session_state.get(rv.key("relationship"), state.relationship) \
        if choice not in (AUTO, NONE) else None
    stored = (state.choice, state.relationship if state.choice not in (AUTO, NONE) else None)
    return Draft(
        fields=fields,
        document_type=doc_type if doc_type != rv.doc_type else None,
        client=client if client != client_default(rv.row) else None,
        parent=(choice, relationship) if (choice, relationship) != stored else None,
        errors=errors,
    )


def change_rows(rv: Review, draft: Draft, state: ParentState) -> list[dict[str, str | None]]:
    """The draft as review_decisions.changes entries."""
    out = [{"field_name": name, "old_value": text_value(rv.row.get(name)), "new_value": text_value(value)}
           for name, value in draft.fields.items()]
    if draft.document_type:
        out.append({"field_name": "document_type", "old_value": rv.doc_type, "new_value": draft.document_type})
    if draft.client is not None:
        new = AUTOMATIC if draft.client == AUTO else None if draft.client == NONE else draft.client
        out.append({"field_name": "client_id", "old_value": rv.row.get("client_id"), "new_value": new})
    if draft.parent is not None:
        choice, relationship = draft.parent
        new = AUTOMATIC if choice == AUTO else None if choice == NONE else choice
        out.append({"field_name": "parent_document_id", "old_value": state.current, "new_value": new})
        if choice not in (AUTO, NONE):
            out.append({"field_name": "parent_relationship", "old_value": state.current_relationship,
                        "new_value": relationship})
    return out


def change_table(rv: Review, draft: Draft, state: ParentState, names: dict[str, str],
                 clients: dict[str, str]) -> pd.DataFrame:
    """The draft for people: field, value before, value after."""
    rows = []
    for name, value in draft.fields.items():
        spec = rv.spec(name)
        rows.append((sentence_case(spec.label), display_value(spec, rv.row.get(name)) or NOT_STATED,
                     display_value(spec, value) or NOT_STATED))
    if draft.document_type:
        rows.append(("Document type", type_label(rv.doc_type), type_label(draft.document_type)))
    if draft.client is not None:
        new = {AUTO: "Automatic, from the client name", NONE: "No client"}.get(draft.client) \
            or clients.get(draft.client, draft.client)
        rows.append(("Client", str(rv.doc["client_label"]), new))
    if draft.parent is not None:
        choice, relationship = draft.parent
        before = names.get(state.current or "", "No parent")
        if state.current and state.current_relationship:
            before = f"{data.RELATIONSHIP_LABELS.get(state.current_relationship, state.current_relationship)} {before}"
        after = {AUTO: "Automatic", NONE: "No parent"}.get(choice) or \
            f"{data.RELATIONSHIP_LABELS.get(relationship or '', relationship)} {names.get(choice, choice)}"
        rows.append(("Parent agreement", before, after))
    return pd.DataFrame(rows, columns=["Field", "Was", "Now"])


# ------------------------------------------------------------------ recording a decision
def _edit(rv: Review, draft: Draft) -> Callable[[dict[str, dict]], None] | None:
    """The relink edit that writes the draft into the document's row as MANUAL values. relink runs it twice (on a
    preview copy, then on the group's rows), so it only sets values."""
    if not (draft.fields or draft.document_type or draft.client):
        return None
    cfg, doc_id = rv.cfg, rv.doc_id

    def edit(rows: dict[str, dict]) -> None:
        r = rows.get(doc_id)
        if r is None:
            return
        entries = list(r.get("field_provenance") or [])
        r["field_provenance"] = entries
        prov = {p.get("field_name"): p for p in entries}

        def put(name: str, value: Any, source: str = "MANUAL") -> None:
            old = prov.get(name) or {}
            if source == "MANUAL":
                kept = old if old.get("source") in ("DOCUMENT", "MANUAL") else {}
                new = provenance(name, "MANUAL", source_document_id=doc_id, page=kept.get("page"),
                                 evidence_quote=kept.get("evidence_quote"), confidence=1.0,
                                 quote_verified=kept.get("quote_verified"))
            else:
                new = provenance(name, source)
            if name in prov:
                prov[name].clear()
                prov[name].update(new)
            else:
                entries.append(new)
                prov[name] = new
            r[name] = value

        reasons = list(r.get("review_reasons") or [])
        if draft.document_type:
            code = draft.document_type
            put("document_type", code)
            r["document_subtype"] = None
            na = cfg.not_applicable_for(code)
            for f in cfg.fields:
                source = (prov.get(f.name) or {}).get("source")
                if f.from_classification:
                    put(f.name, cfg.doc_type_label(code))
                elif f.name in na and source != "MANUAL":
                    put(f.name, empty_value(f), "NOT_APPLICABLE")
                elif f.name not in na and source == "NOT_APPLICABLE":
                    put(f.name, empty_value(f), "NOT_FOUND")  # the linker fills it from the parent or the default
            reasons = [x for x in reasons if not x.startswith("classification:")]
        for name, value in draft.fields.items():
            put(name, empty_value(rv.spec(name)) if is_empty(value) else value)
            if name == CLIENT_NAME.name and is_empty(value):
                r["client_name_source"] = None
        if draft.fields:
            reasons = [x for x in reasons if not (x.startswith("field:") and any(
                re.search(rf"\b{re.escape(n)}\b", x) for n in draft.fields))]
            add_own_identifiers(r)
        r["review_reasons"] = reasons
        if draft.client == AUTO:
            r["client_id"], r["client_match"] = None, None
        elif draft.client == NONE:
            r["client_id"], r["client_match"] = None, "MANUAL"
        elif draft.client:
            r["client_id"], r["client_match"] = draft.client, "MANUAL"
        r["counterparty_key"] = counterparty_key(counterparty_name(cfg, r))

    return edit


def _manual_links(rv: Review, draft: Draft, reviewer: str, comment: str | None) -> dict[str, dict | None]:
    if draft.parent is None:
        return {}
    choice, relationship = draft.parent
    if choice == AUTO:
        return {rv.doc_id: None}
    reason = f"set by {reviewer or 'a reviewer'}" + (f": {comment}" if comment else "")
    return {rv.doc_id: {"relationship": None if choice == NONE else relationship,
                        "to_document_id": None if choice == NONE else choice,
                        "link_confidence": 1.0, "link_reason": reason[:1000]}}


def record(rv: Review, decision: str, *, reviewer: str, comment: str | None, draft: Draft | None = None,
           state: ParentState | None = None) -> dict[str, Any]:
    """Save the draft (for APPROVED and CORRECTED) and append the decision to review_decisions. Returns relink's
    counts ({} when nothing was saved). Raises ReviewError when the side's tables are being written."""
    if decision not in data.DECISION_LABELS:
        raise ValueError(decision)
    comment = (comment or "").strip() or None
    table = _table()
    stats: dict[str, Any] = {}
    changes: list[dict[str, str | None]] = []
    if decision in APPLYING and draft is not None and draft.changed:
        if draft.errors:
            raise ReviewError("Fix the highlighted values first.")
        state = state or ParentState(AUTO, "ISSUED_UNDER", None, None, None)
        changes = change_rows(rv, draft, state)
        with LocalResultStore(data.settings().results_dir).lock(rv.side) as free:
            if not free:
                raise ReviewError(f"{data.SIDES[rv.side]} contracts are being processed right now, so changes "
                                  "can't be saved yet. Try again in a few minutes.")
            stats = relink(rv.cfg, table, [rv.doc_id], registry=registry(), edit=_edit(rv, draft),
                           manual_links=_manual_links(rv, draft, reviewer, comment))
        if stats.get("clients_changed"):
            sync_clients(registry(), table, [side_config(side) for side in data.SIDES])
    after = _query_row(rv.side, rv.doc_id, "client_id, extracted_at") or rv.row
    _review_table_ready()
    table.append_decisions([{
        "decision_id": str(uuid.uuid4()),
        "side": rv.side,
        "document_id": rv.doc_id,
        "client_id": after.get("client_id"),
        "file_name": rv.row.get("file_name"),
        "decision": decision,
        "reviewer": reviewer or None,
        "comment": comment,
        "changes": changes,
        "extracted_at": after.get("extracted_at") or rv.row.get("extracted_at"),
        "decided_at": utcnow(),
    }])
    data.refresh()
    full_row.clear()
    return stats


def history(decisions: pd.DataFrame, doc: pd.Series) -> pd.DataFrame:
    """The document's decisions, newest first."""
    return decisions[decisions["side"].eq(doc["side"]) & decisions["document_id"].eq(doc["document_id"])]


# ------------------------------------------------------------------ re-extraction
@dataclass(frozen=True)
class Rerun:
    args: tuple[str, ...]  # run_pipeline.py arguments
    problem: str | None  # why the run can't start from the UI

    @property
    def command(self) -> str:
        return "python " + subprocess.list2cmdline(["run_pipeline.py", *self.args])


def rerun_plan(rv: Review) -> Rerun:
    """The pipeline run that reads the document's file from the contracts bucket and extracts it again with its field
    set and pages, then relinks it."""
    s = data.settings()
    version = rv.row.get("prompt_version") or ""
    name = str(rv.row.get("file_name") or "").replace("\\", "/")
    args = ("--side", rv.side, "--source", "bucket", "--steps", "extract,link",
            "--fields", field_set_of(version) or ALL_FIELDS, "--pages", "all" if "-full-document-" in version else "first",
            "--only", name, "--force")
    if not (s.litellm_api_base and s.litellm_api_key):
        return Rerun(args, "LITELLM_API_BASE and LITELLM_API_KEY are not set for the UI, so it can't call the model.")
    target = documents.bucket()
    if target is None:
        return Rerun(args, "CONTRACTS_BUCKET is not set, so the pipeline can't read the file from Cloud Storage.")
    try:
        listed = documents.bucket_files(target)
    except Exception as error:  # noqa: BLE001 - the reason the run can't start
        return Rerun(args, f"The contracts bucket could not be listed ({type(error).__name__}: {error}).")
    names = [n for n in listed.loc[listed["side"].eq(rv.side), "file_name"]
             if PurePosixPath(n).suffix.lower() in SUFFIXES]
    if name not in names:
        return Rerun(args, f"The file is not in the contracts bucket at `{target.uri(rv.side, name)}`.")
    matches = [n for n in names if name.lower() in n.lower()]
    if len(matches) > 1:
        return Rerun(args, f"`--only` matches {len(matches)} files, so the run would extract all of them.")
    return Rerun(args, None)


def run_rerun(plan: Rerun, on_line: Callable[[str], None]) -> tuple[int, Path]:
    """Run the pipeline and follow its output: every line goes to on_line. Returns (exit code, log file).

    The run writes to its own log file, so it finishes (and releases the side's lock) even when the page stops
    following it, e.g. because the reviewer closed the dialog."""
    logs = data.settings().logs_dir
    logs.mkdir(parents=True, exist_ok=True)
    log_path = logs / f"review_rerun_{datetime.now():%Y%m%d_%H%M%S}_{uuid.uuid4().hex[:6]}.log"
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"}
    with open(log_path, "w", encoding="utf-8") as out:
        proc = subprocess.Popen([sys.executable, "run_pipeline.py", *plan.args], cwd=data.PROJECT_ROOT, env=env,
                                stdout=out, stderr=subprocess.STDOUT)
    partial = ""
    with open(log_path, encoding="utf-8", errors="replace") as log:
        while True:
            chunk = log.readline()
            if chunk:
                partial += chunk
                if partial.endswith("\n"):
                    on_line(partial.rstrip())
                    partial = ""
                continue
            if proc.poll() is not None:
                for line in (partial + log.read()).splitlines():
                    on_line(line.rstrip())
                break
            time.sleep(0.25)
    data.refresh()
    full_row.clear()
    return proc.returncode, log_path


# ------------------------------------------------------------------ queues
def queue_options(docs: pd.DataFrame) -> list[str]:
    present = {c for cats in docs.loc[docs["needs_review"], "review_categories"] for c in cats}
    return [QUEUE_AWAITING, *[c for c in data.CATEGORY_ORDER if c in present], QUEUE_DECIDED, QUEUE_ALL]


def queue(docs: pd.DataFrame, name: str) -> pd.DataFrame:
    """The documents of a queue: awaiting review and its categories oldest upload first, decided ones newest
    decision first, all documents by name."""
    if name == QUEUE_ALL:
        return docs.sort_values(["display_name", "uploaded_at"])
    if name == QUEUE_DECIDED:
        decided = docs[docs["decision"].isin(["APPROVED", "REJECTED"])]
        return decided.sort_values("decided_at", ascending=False)
    waiting = docs[docs["needs_review"]]
    if name in data.CATEGORIES_BY_LABEL:
        waiting = waiting[waiting["review_categories"].map(lambda c: name in c)]
    return waiting.sort_values(["uploaded_at", "display_name"], na_position="last")
