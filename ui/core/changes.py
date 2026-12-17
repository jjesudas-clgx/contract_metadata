"""How a client's documents are linked to each other, and the documents that are versions of one another.

A connection is one matched document_relationships row between two uploaded documents of one client and side: ``from``
has the relationship to ``to`` (one of RELATIONSHIPS: "SOW 2 ISSUED_UNDER the MSA", "SOW v1 VERSION_OF SOW v2").
``before`` is the earlier document of the pair and ``after`` the later one: the agreement a document is issued under, is
an addendum to, amends, restates, terminates or renews comes before it; an earlier version comes before its later
version; documents that are only RELATED_TO each other are put in date order. A pair of documents linked more than once
is one connection: its parent link, else its most confident link.

A document's versions (``versions``) are the documents joined by VERSION_OF links (an earlier copy and the latest copy)
and, when asked, by restatements, renewals or amendments, version 1 first. ``version_fields`` lays out the extracted
fields of every version side by side.

This module does not decide what changed between documents: the LLM does (core/ai_changes.py).
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

import pandas as pd
import streamlit as st

from core import data, review
from contract_pipeline.config import FieldSpec, SideConfig  # noqa: E402 - core.data puts the project root on sys.path
from contract_pipeline.normalize import is_empty  # noqa: E402
from contract_pipeline.store import plain  # noqa: E402

# The relationships between documents, as stored in document_relationships.relationship
RELATIONSHIPS = ["ISSUED_UNDER", "RELATED_TO", "ADDENDUM_TO", "AMENDS", "AMENDS_AND_RESTATES", "TERMINATES", "RENEWS",
                 "VERSION_OF"]

_STATED = {"DOCUMENT", "MANUAL", "INHERITED", "CLASSIFICATION"}
_PRIORITY = ("agreement_name", "agreement_id", "agreement_effective_date", "fully_executed_date", "expiration_date",
             "agreement_end_date", "term_months", "execution_status", "total_contract_value", "contract_acv",
             "contract_value", "agreement_line_items", "payment_terms", "currency")

EXECUTION_STATUS = FieldSpec(
    no="", name="execution_status", label="Execution status", type="string", scope="DOCUMENT", inherit=False,
    description="Whether the document is signed by every party.", instructions="")
_OUT_OF_SCOPE = ("first_page_text",)  # large and never shown


@dataclass(frozen=True)
class Connection:
    key: str  # the relationship_id
    side: str
    from_id: str  # from_id has the relationship to to_id
    relationship: str  # one of RELATIONSHIPS
    to_id: str
    before_id: str  # the earlier document of the pair
    after_id: str
    method: str | None  # how the pipeline found the link
    confidence: float | None

    @property
    def label(self) -> str:
        """The relationship in words: "Issued under"."""
        return data.RELATIONSHIP_LABELS.get(self.relationship, self.relationship)


# ------------------------------------------------------------------ connections
def _ordered(doc: pd.Series) -> tuple:
    """Date order: effective date, then executed date, then upload time; undated documents last."""
    def day(value: Any) -> str:
        return value.isoformat()[:10] if isinstance(value, date) else "9999-12-31"

    uploaded = doc.get("uploaded_at")
    return (day(doc.get("agreement_effective_date")), day(doc.get("fully_executed_date")),
            str(uploaded) if pd.notna(uploaded) else "", str(doc.get("display_name") or ""), str(doc["document_id"]))


def _orient(rel: pd.Series, docs: pd.DataFrame) -> tuple[str, str]:
    """(before, after) of a linked pair."""
    source, target = str(rel["from_document_id"]), str(rel["to_document_id"])
    if rel["relationship"] == "VERSION_OF":
        return source, target
    if rel["relationship"] == "RELATED_TO":
        a, b = docs.loc[source], docs.loc[target]
        return (target, source) if _ordered(b) <= _ordered(a) else (source, target)
    return target, source


def _linked(docs: pd.DataFrame, rels: pd.DataFrame) -> list[Connection]:
    ids = set(docs.index)
    matched = rels[rels["status"].eq(data.LINK_MATCHED) & rels["relationship"].isin(RELATIONSHIPS)
                   & rels["from_document_id"].isin(ids) & rels["to_document_id"].isin(ids)
                   & rels["from_document_id"].ne(rels["to_document_id"])]
    # one connection per pair of documents: the parent link, else the most confident link
    ranked = matched.assign(_conf=matched["link_confidence"].astype(float).fillna(0.0)).sort_values(
        ["is_parent_link", "_conf", "relationship_id"], ascending=[False, False, True])
    out, seen = [], set()
    for _, rel in ranked.iterrows():
        pair = frozenset((rel["from_document_id"], rel["to_document_id"]))
        if pair in seen:
            continue
        seen.add(pair)
        before, after = _orient(rel, docs)
        confidence = rel["link_confidence"]
        out.append(Connection(
            key=str(rel["relationship_id"]), side=str(rel["side"]), from_id=str(rel["from_document_id"]),
            relationship=str(rel["relationship"]), to_id=str(rel["to_document_id"]), before_id=before,
            after_id=after, method=rel["method_label"] if isinstance(rel["method_label"], str) else None,
            confidence=float(confidence) if pd.notna(confidence) else None))
    return out


def connections(docs: pd.DataFrame, rels: pd.DataFrame) -> list[Connection]:
    """The connections between ``docs`` (one client's documents, from the dataset), in the order of the later
    document's date."""
    if docs.empty:
        return []
    indexed = docs.set_index("document_id", drop=False)
    found = _linked(indexed, rels)
    return sorted(found, key=lambda c: (_ordered(indexed.loc[c.after_id]), _ordered(indexed.loc[c.before_id]), c.key))


def for_relationship(rel: pd.Series, docs: pd.DataFrame) -> Connection | None:
    """The connection of one matched relationship between two uploaded documents of ``docs``."""
    pair = docs[docs["document_id"].isin([rel["from_document_id"], rel["to_document_id"]])]
    if rel.get("status") != data.LINK_MATCHED or len(pair) != 2:
        return None
    found = _linked(pair.set_index("document_id", drop=False), rel.to_frame().T)
    return found[0] if found else None


# ------------------------------------------------------------------ document status
# The relationships that update the earlier document of their pair, and the status that leaves it in.
UPDATE_STATUS = {"AMENDS": "Amended", "AMENDS_AND_RESTATES": "Amended and restated", "RENEWS": "Renewed",
                 "TERMINATES": "Terminated", "VERSION_OF": "Superseded"}
UPDATED_BY = {code: f"{status} by" for code, status in UPDATE_STATUS.items()}
NOT_UPDATED = "Current"
# A termination or a newer version decides the status whatever else happened; otherwise the latest update does.
_FINAL = ("TERMINATES", "VERSION_OF")
STATUS_COLUMNS = ["document_id", "document", "type", "effective", "status", "last_updated", "latest_update",
                  *(code.lower() for code in UPDATE_STATUS), "updates"]


@dataclass(frozen=True)
class Update:
    relationship: str  # one of UPDATE_STATUS
    by_id: str  # the document that updates it
    by_name: str
    on: date | None  # the updating document's effective date, else the date it was fully executed

    @property
    def text(self) -> str:
        """'Amended by Amendment No 1 on 01 Jun 2024'."""
        return f"{UPDATED_BY[self.relationship]} {self.by_name}" + (f" on {self.on:%d %b %Y}" if self.on else "")


def _update_day(doc: pd.Series) -> date | None:
    for column in ("agreement_effective_date", "fully_executed_date"):
        value = doc.get(column)
        if isinstance(value, date):
            return value
    return None


def updates(docs: pd.DataFrame, conns: list[Connection]) -> dict[str, list[Update]]:
    """The updates of each earlier document of ``conns`` (amended, restated, renewed, terminated or superseded by a
    later document), oldest first; undated updates last."""
    indexed = docs.set_index("document_id", drop=False)
    out: dict[str, list[Update]] = {}
    for c in conns:
        if c.relationship not in UPDATE_STATUS or c.after_id not in indexed.index:
            continue
        later = indexed.loc[c.after_id]
        out.setdefault(c.before_id, []).append(
            Update(c.relationship, c.after_id, str(later["display_name"]), _update_day(later)))
    for items in out.values():
        items.sort(key=lambda u: (u.on is None, u.on or date.min, u.by_name))
    return out


def status_of(items: list[Update]) -> tuple[str, Update | None]:
    """A document's status after its updates, and the update that decides it."""
    if not items:
        return NOT_UPDATED, None
    for code in _FINAL:
        final = [u for u in items if u.relationship == code]
        if final:
            return UPDATE_STATUS[code], final[-1]
    return UPDATE_STATUS[items[-1].relationship], items[-1]


def document_status(docs: pd.DataFrame, conns: list[Connection]) -> pd.DataFrame:
    """One row per document of ``docs`` in date order: its status, the latest update and, per kind of update, the
    documents that made it ('Amendment No 1 (01 Jun 2024)')."""
    found = updates(docs, conns)
    rows = []
    for _, doc in sorted(docs.iterrows(), key=lambda item: _ordered(item[1])):
        items = found.get(str(doc["document_id"]), [])
        status, deciding = status_of(items)
        row = {
            "document_id": doc["document_id"], "document": doc["display_name"], "type": doc["type_label"],
            "effective": doc["agreement_effective_date"], "status": status,
            "last_updated": max((u.on for u in items if u.on), default=None),
            "latest_update": deciding.text if deciding else None, "updates": len(items),
        }
        for code in UPDATE_STATUS:
            by = [u.by_name + (f" ({u.on:%d %b %Y})" if u.on else "") for u in items if u.relationship == code]
            row[code.lower()] = "; ".join(by) or None
        rows.append(row)
    return pd.DataFrame(rows, columns=STATUS_COLUMNS)


# ------------------------------------------------------------------ versions
# The relationships that can make a document a new version of another: VERSION_OF always does (an earlier copy and the
# latest copy of one document); a restatement, renewal or amendment can be counted as one too.
VERSION_LINKS = ["VERSION_OF", "AMENDS_AND_RESTATES", "RENEWS", "AMENDS"]
DEFAULT_VERSION_LINKS = ["VERSION_OF", "AMENDS_AND_RESTATES"]


@dataclass(frozen=True)
class Versions:
    """A document and its versions: version 1 (the earliest) first, the latest last."""
    side: str
    ids: tuple[str, ...]
    links: tuple[tuple[Connection, ...], ...]  # per version, its links to the earlier versions; none for version 1

    @property
    def key(self) -> str:
        return self.ids[-1]

    def number(self, doc_id: str) -> int:
        return self.ids.index(doc_id) + 1


def versions(docs: pd.DataFrame, rels: pd.DataFrame, kinds: Sequence[str] = DEFAULT_VERSION_LINKS) -> list[Versions]:
    """The documents of ``docs`` that have more than one version: documents joined by matched relationships of
    ``kinds``, ordered so a document comes after the documents it follows (an earlier copy before the latest, the
    restated agreement before the restatement), in date order where the links leave a choice."""
    kinds = [k for k in kinds if k in VERSION_LINKS]
    if docs.empty or not kinds:
        return []
    indexed = docs.set_index("document_id", drop=False)
    links = _linked(indexed, rels[rels["relationship"].isin(kinds)])
    parent: dict[str, str] = {}

    def root(doc_id: str) -> str:
        while parent.setdefault(doc_id, doc_id) != doc_id:
            parent[doc_id] = parent[parent[doc_id]]
            doc_id = parent[doc_id]
        return doc_id

    for c in links:
        parent[root(c.before_id)] = root(c.after_id)
    groups: dict[str, list[str]] = {}
    for doc_id in list(parent):
        groups.setdefault(root(doc_id), []).append(doc_id)
    out = []
    for members in groups.values():
        inside = set(members)
        edges = [c for c in links if c.before_id in inside]
        ids = _in_order(members, edges, indexed)
        into = {doc_id: tuple(c for c in edges if c.after_id == doc_id) for doc_id in ids}
        out.append(Versions(side=str(indexed.loc[ids[0], "side"]), ids=tuple(ids),
                            links=tuple(into[doc_id] for doc_id in ids)))
    return sorted(out, key=lambda v: (_ordered(indexed.loc[v.ids[-1]]), v.key))


def _in_order(members: list[str], edges: list[Connection], docs: pd.DataFrame) -> list[str]:
    """``members`` with each document after the ones it follows (Kahn's order, date order between equals)."""
    waiting = {doc_id: 0 for doc_id in members}
    for c in edges:
        waiting[c.after_id] += 1
    ready = sorted((d for d, n in waiting.items() if n == 0), key=lambda d: _ordered(docs.loc[d]))
    out: list[str] = []
    while ready:
        doc_id = ready.pop(0)
        out.append(doc_id)
        for c in edges:
            if c.before_id == doc_id:
                waiting[c.after_id] -= 1
                if waiting[c.after_id] == 0:
                    ready.append(c.after_id)
        ready.sort(key=lambda d: _ordered(docs.loc[d]))
    left = sorted((d for d in members if d not in out), key=lambda d: _ordered(docs.loc[d]))  # links in a cycle
    return out + left


# ------------------------------------------------------------------ values
def _text(value: Any) -> str:
    return " ".join(str(value).split())


def _number(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _day(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def number_text(value: Any) -> str:
    """'3828000' -> '3,828,000'; '0.375' -> '0.375'."""
    number = _number(value)
    return _text(value) if number is None else f"{number:,.6f}".rstrip("0").rstrip(".")


def value_text(kind: str, value: Any, sub_fields: tuple[tuple[str, str], ...] = ()) -> str:
    """A stored value for display: 01 May 2011, 3,828,000, Yes, 'Texas, Ohio' or, for a list of items, each item."""
    if is_empty(value):
        return ""
    if kind == "date":
        day = _day(value)
        return day.strftime("%d %b %Y") if day else _text(value)
    if kind in ("number", "integer"):
        return number_text(value)
    if kind == "boolean":
        return "Yes" if value else "No"
    if kind == "string_list":
        return ", ".join(_text(v) for v in value)
    if kind == "struct_list":
        if not isinstance(value, list):
            return ""
        return "; ".join(value_text("struct", item, sub_fields) if isinstance(item, dict) else _text(item)
                         for item in value)
    if kind == "struct" and isinstance(value, dict):
        kinds = dict(sub_fields)
        return " · ".join(f"{data.humanize_field(k)}: {value_text(kinds.get(k, 'string'), v)}"
                          for k, v in value.items() if not is_empty(v))
    return _text(value)


def _provenance(row: dict[str, Any]) -> dict[str, dict]:
    return {p.get("field_name"): p for p in row.get("field_provenance") or [] if isinstance(p, dict)}


def _stated(cfg: SideConfig, row: dict[str, Any], prov: dict[str, dict], spec: FieldSpec) -> bool:
    """Whether the row states the field: extracted, set by a reviewer or inherited, and applying to its type."""
    if spec.name in cfg.not_applicable_for(row.get("document_type")) and \
            (prov.get(spec.name) or {}).get("source") != "MANUAL":
        return False
    return (prov.get(spec.name) or {}).get("source") in _STATED and not is_empty(row.get(spec.name))


def _parts(spec: FieldSpec) -> list[tuple[str, str, str, str | None]]:
    """(field, label, type, sub-field) of each shown part: a struct field by field, others whole."""
    label = review.sentence_case(spec.label)
    if spec.type == "struct" and spec.struct_fields:
        return [(f"{spec.name}.{name}", f"{label} · {data.humanize_field(name)}", kind, name)
                for name, kind in spec.struct_fields]
    return [(spec.name, label, spec.type, None)]


def _execution(row: dict[str, Any]) -> str | None:
    status = row.get("execution_status")
    return data.EXECUTION_LABELS.get(status) if status and status != "UNKNOWN" else None


def _ranking(cfg: SideConfig):
    """Sort key of a field (or column.sub_field): the most telling fields first, then the Job Aid's order."""
    order = {name: i for i, name in enumerate(spec.name for spec in cfg.fields)}

    def rank(name: str) -> tuple:
        base = name.split(".")[0]
        first = _PRIORITY.index(base) if base in _PRIORITY else len(_PRIORITY)
        return first, order.get(base, len(order)), name

    return rank


@dataclass(frozen=True)
class FieldRow:
    """One extracted field across the versions."""
    field: str  # the column, or column.sub_field for a struct's part
    label: str
    section: str
    values: tuple[str, ...]  # per version; "" when the version does not state it

    @property
    def column(self) -> str:
        return self.field.split(".")[0]


def version_fields(cfg: SideConfig, rows: Sequence[dict[str, Any]]) -> list[FieldRow]:
    """The fields any of ``rows`` (stored rows, version 1 first) states, each with its value in every row, most
    telling first. Values a row does not state (defaults, not found, not applying to its type) are empty."""
    if not rows:
        return []
    provs = [_provenance(row) for row in rows]
    out: list[FieldRow] = []
    for spec in cfg.fields:
        if spec.from_classification:  # the document type, which the version cards show
            continue
        whole = [row.get(spec.name) if _stated(cfg, row, prov, spec) else None for row, prov in zip(rows, provs)]
        if all(is_empty(v) for v in whole):
            continue
        for name, label, kind, sub in _parts(spec):
            values = [v.get(sub) if isinstance(v, dict) else None for v in whole] if sub is not None else whole
            if all(is_empty(v) for v in values):
                continue
            sub_fields = spec.struct_fields if sub is None else ()
            out.append(FieldRow(field=name, label=label, section=review.section_of(spec.name),
                                values=tuple(value_text(kind, v, sub_fields) for v in values)))
    status = [_execution(row) or "" for row in rows]
    if any(status):
        out.append(FieldRow(field="execution_status", label=EXECUTION_STATUS.label, section="Agreement",
                            values=tuple(status)))
    rank = _ranking(cfg)
    return sorted(out, key=lambda r: rank(r.field))


# ------------------------------------------------------------------ stored rows
def _query_rows(side: str, document_ids: list[str]) -> dict[str, dict[str, Any]]:
    from google.cloud import bigquery

    s = data.settings()
    table = review.side_config(side).table
    job = data.bq_client().query(
        f"SELECT * EXCEPT({', '.join(_OUT_OF_SCOPE)}) FROM `{s.bq_project}.{s.bq_dataset}.{table}` "
        "WHERE document_id IN UNNEST(@ids)",
        job_config=bigquery.QueryJobConfig(
            query_parameters=[bigquery.ArrayQueryParameter("ids", "STRING", document_ids)]),
    )
    return {row["document_id"]: row for row in (plain(dict(r.items())) for r in job.result())}


@st.cache_data(ttl=f"{data.CACHE_MINUTES}m", max_entries=32, show_spinner=False)
def stored_rows(side: str, versions: tuple[tuple[str, str], ...]) -> dict[str, dict[str, Any]]:
    """The stored rows of one side's documents; ``versions`` is (document_id, row_updated_at) of each, which keys the
    cache so a corrected or re-extracted document is read again."""
    return _query_rows(side, [doc_id for doc_id, _ in versions]) if versions else {}


def load_rows(docs: pd.DataFrame, ids: set[str]) -> dict[str, dict[str, Any]]:
    """The stored rows of the documents ``ids`` (from the dataset frame ``docs``), one query per side."""
    wanted = docs[docs["document_id"].isin(ids)]
    rows: dict[str, dict[str, Any]] = {}
    for side, group in wanted.groupby("side"):
        versions = tuple(sorted(zip(group["document_id"].astype(str), group["row_updated_at"].astype(str))))
        rows.update(stored_rows(str(side), versions))
    return rows
