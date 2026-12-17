"""BigQuery access and data shaping for the UI.

``load_dataset`` reads four result sets once per cache period: every document with its client and contract family,
every relationship row, the client registry and the reviewers' decisions. The pages derive their KPIs, charts and
graphs from these frames in pandas, so a page interaction never queries BigQuery (the Human review page reads the
document under review's full row).
"""
from __future__ import annotations

import re
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Literal

import numpy as np
import pandas as pd
import streamlit as st

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.append(str(PROJECT_ROOT))

from contract_pipeline.settings import Settings  # noqa: E402
from contract_pipeline.store import bigquery_client  # noqa: E402

CACHE_MINUTES = 15

# ------------------------------------------------------------------ labels
NO_CLIENT = "Client not identified"
OTHER_CLIENTS = "Other clients"
ALL_SIDES = "All"
SIDES = {"seller": "Sell-side", "vendor": "Vendor"}
SIDE_OPTIONS = [ALL_SIDES, *SIDES.values()]
TYPE_LABELS = {
    "MSA": "MSA",
    "MLA": "MLA",
    "MASTER_PLATFORM": "Master portal/platform agreement",
    "SERVICE_AGREEMENT": "Service agreement",
    "AGREEMENT_FOR_SERVICE": "Agreement for service",
    "LICENSE": "License agreement",
    "SOFTWARE_LICENSE": "Software license",
    "SAAS_SUBSCRIPTION": "Subscription agreement",
    "END_USER_AGREEMENT": "End user agreement",
    "STRATEGIC_ALLIANCE": "Strategic alliance",
    "MSA_SOW": "MSA + SOW",
    "AFS_SOW": "AFS + SOW",
    "SOW": "SOW",
    "WORK_ORDER": "Work order",
    "SCHEDULE": "Schedule",
    "ORDER_FORM": "Order form",
    "GOVERNMENT_PO": "Government purchase order",
    "CHANGE_REQUEST": "Change request",
    "AMENDMENT": "Amendment",
    "ADDENDUM": "Addendum",
    "EXHIBIT": "Exhibit",
    "APPENDIX": "Appendix",
    "EVALUATION": "Evaluation agreement",
    "NDA": "NDA",
    "MNDA": "MNDA (master NDA)",
    "MNDA_EVAL": "MNDA + evaluation",
    "CERTIFICATE_OF_DESTRUCTION": "Certificate of destruction",
    "LETTER_OF_UNDERSTANDING": "Letter of understanding",
    "LETTER": "Letter (other)",
    "TERMINATION_LETTER": "Termination letter",
    "NON_CONTRACT": "Not a contract (NA)",
    "OTHER": "Other",
}
UNCLASSIFIED = "Unclassified"
TYPE_ORDER = [*TYPE_LABELS.values(), UNCLASSIFIED]
EXECUTION_LABELS = {
    "FULLY_EXECUTED": "Fully executed",
    "PARTIALLY_SIGNED": "Partially signed",
    "UNSIGNED": "Unsigned",
    "UNKNOWN": "Signature unknown",
}
NOT_PROCESSED = "Not processed"
EXECUTION_ORDER = [*EXECUTION_LABELS.values(), NOT_PROCESSED]
RELATIONSHIP_LABELS = {
    "AMENDS": "Amends",
    "AMENDS_AND_RESTATES": "Amends and restates",
    "RENEWS": "Renews",
    "TERMINATES": "Terminates",
    "ADDENDUM_TO": "Addendum to",
    "ISSUED_UNDER": "Issued under",
    "VERSION_OF": "Earlier version of",
    "RELATED_TO": "Related to",
}
METHOD_LABELS = {
    "REFERENCE_MATCH": "Citation match",
    "ENVELOPE": "Same DocuSign envelope",
    "VERSION_MATCH": "First-page match",
    "MANUAL": "Set by a reviewer",
}
ROLE_LABELS = {"ROOT": "Family root", "CHILD": "Family member", "STANDALONE": "Standalone"}
MATCH_LABELS = {
    "REGISTRY": "Registered client",
    "AUTO": "Auto-created client",
    "FAMILY": "Inherited from family",
    "MANUAL": "Set by a reviewer",
}
MATCH_ORDER = [*MATCH_LABELS.values(), NO_CLIENT]
SOURCE_LABELS = {"PARTIES_CLAUSE": "Parties clause", "OPENING_BLOCK": "Opening block of page 1"}

STATUS_PROCESSED = "Processed"
STATUS_REVIEWED = "Reviewed"
STATUS_REVIEW = "Needs review"
STATUS_FAILED = "Failed"
STATUS_REJECTED = "Rejected"
STATUS_ORDER = [STATUS_PROCESSED, STATUS_REVIEWED, STATUS_REVIEW, STATUS_FAILED, STATUS_REJECTED]

# review_decisions.decision values (contract_pipeline.schema.REVIEW_DECISIONS) and how the UI names them.
DECISION_LABELS = {
    "APPROVED": "Approved",
    "CORRECTED": "Corrected",
    "REJECTED": "Rejected",
    "REEXTRACT_REQUESTED": "Re-extraction requested",
    "REOPENED": "Reopened",
}
# Decisions that leave the review open, with the follow-up item each adds: (issue, detail).
PENDING_DECISIONS = {
    "CORRECTED": ("Corrections awaiting approval", "Corrected by {reviewer}; approve it to finish the review"),
    "REOPENED": ("Reopened by a reviewer", "Reopened by {reviewer}"),
    "REEXTRACT_REQUESTED": ("Re-extraction requested",
                            "{reviewer} asked for the file to be processed again"),
}

LINK_MATCHED = "Matched"
LINK_AMBIGUOUS = "Ambiguous"
LINK_UNRESOLVED = "Unresolved"
LINK_NO_PARENT = "No parent"

# The colors st.badge accepts; table chips map them to hex with charts.NAMED_COLORS.
BadgeColor = Literal["red", "orange", "yellow", "blue", "green", "violet", "gray"]


@dataclass(frozen=True)
class ReviewCategory:
    label: str
    color: BadgeColor
    icon: str
    action: str


# review_reasons prefix -> category, most severe first.
REVIEW_CATEGORIES = {
    "processing": ReviewCategory(
        "Processing failure", "red", ":material/error:",
        "The AI service could not process these files. Process them again; if a file was blocked, check that it "
        "is a contract.",
    ),
    "classification": ReviewCategory(
        "Classification check", "orange", ":material/category:",
        "The document type could not be determined. Confirm the type on the source document.",
    ),
    "client": ReviewCategory(
        "Client resolution", "orange", ":material/domain:",
        "No client is named on page 1 or in the document's introduction, or the named client differs from the "
        "contract family. Confirm the client, or pick the right one.",
    ),
    "link": ReviewCategory(
        "Unresolved relationship", "violet", ":material/link_off:",
        "More than one uploaded agreement fits the cited parent, or the matching one was set aside because it would "
        "create a loop or belongs to another client. Pick the right parent. A parent that is not uploaded is not "
        "flagged: it is linked automatically once uploaded.",
    ),
    "missing": ReviewCategory(
        "Missing metadata", "yellow", ":material/rule:",
        "A required field was not found in the document. Confirm the value on the source document.",
    ),
    "field": ReviewCategory(
        "Evidence check", "blue", ":material/troubleshoot:",
        "A value was extracted with low confidence, or its supporting quote was not found in the text.",
    ),
    # Not a pipeline prefix: the UI adds this item while a reviewer's decision leaves the review open.
    "reviewer": ReviewCategory(
        "Reviewer follow-up", "green", ":material/rate_review:",
        "A reviewer saved corrections, reopened the document or asked for it to be processed again. Approve or "
        "reject it to finish the review.",
    ),
}
OTHER_CATEGORY = ReviewCategory("Other check", "gray", ":material/help:", "Review the document.")
CATEGORY_ORDER = [c.label for c in REVIEW_CATEGORIES.values()] + [OTHER_CATEGORY.label]
CATEGORIES_BY_LABEL = {c.label: c for c in [*REVIEW_CATEGORIES.values(), OTHER_CATEGORY]}

# (pattern on the reason after its prefix, issue shared by similar reasons, detail of this reason)
_REASONS: list[tuple[re.Pattern[str], str, str]] = [
    (re.compile(r"(?P<f>\w+)"), "Missing {f}", "Missing {f}"),
    (re.compile(r"no client named.*"), "No client named on page 1 or in the introduction",
     "No client named on page 1, in the introduction or by its contract family"),
    (re.compile(r"the document names '(?P<n>.+?)'.*belongs to (?P<c>\S+?);.*"),
     "Client differs from its contract family", "Names {n}, but its contract family belongs to {c}"),
    (re.compile(r"ambiguous parent match.*"), "Ambiguous parent agreement",
     "More than one uploaded agreement fits the cited parent"),
    (re.compile(r"document type (?P<k>\w+).*"), "Unrecognised document type",
     "Classified as {k}; confirm the document type"),
    (re.compile(r"failed.*"), "Processing failed", "Processing failed"),
    (re.compile(r"low confidence (?P<f>\w+) \((?P<p>[\d.]+)\)"), "Low-confidence field",
     "Low confidence in {f} ({p})"),
    (re.compile(r"evidence quote not found in document text for (?P<f>\w+)"), "Evidence not found in the text",
     "Evidence for {f} not found in the text"),
]

_COMPANY_SUFFIX = re.compile(
    r"[,\s]+(Pty\.? Ltd\.?|LLC|L\.L\.C\.|Inc\.?|Incorporated|Corp\.?|Corporation|Co\.|Company|N\.A\.|L\.P\.|LP|"
    r"Ltd\.?|Limited|plc|GmbH|S\.A\.)$",
    re.IGNORECASE,
)
_SMALL_WORDS = {"a", "an", "and", "as", "at", "by", "for", "from", "in", "of", "on", "or", "the", "to", "under",
                "with", "via"}
_SHORT_WORDS = {"one", "two", "six", "ten", "new", "all", "per", "end", "use", "fee", "tax", "pay", "law", "net",
                "due", "key", "no"}
_WORD_CASE = {"saas": "SaaS", "corelogic": "CoreLogic", "docusign": "DocuSign", "jpmorgan": "JPMorgan"}
# Words followed by a letter that names a part, as in 'Exhibit A' or 'Supplement B'.
_PART_WORDS = {"addendum", "amendment", "annex", "appendix", "article", "attachment", "exhibit", "part", "phase",
               "rider", "schedule", "section", "supplement", "tranche"}
_TITLE_TOKEN = re.compile(r"[A-Za-z0-9']+")

# ------------------------------------------------------------------ queries
_COMMON_COLUMNS = """document_id, file_name, gcs_uri, file_type, file_size_bytes, page_count, ocr_used, uploaded_at,
    client_id, client_name, client_name_source, client_match, document_type, document_subtype,
    classification_confidence, execution_status, agreement_name, agreement_effective_date, fully_executed_date,
    currency, extraction_confidence, needs_review, review_reasons, processing_status, error_message, extracted_at,
    row_updated_at, model_name, pipeline_version, prompt_version"""

DOCUMENTS_SQL = """WITH docs AS (
  SELECT 'seller' AS side, {common}, account AS counterparty, expiration_date AS end_date,
         CAST(total_contract_value AS FLOAT64) AS tcv, CAST(contract_acv AS FLOAT64) AS acv
  FROM `{ds}.sell_side_contract_metadata`
  UNION ALL
  SELECT 'vendor' AS side, {common}, vendor_name AS counterparty, agreement_end_date AS end_date,
         CAST(contract_value.tcv AS FLOAT64) AS tcv, CAST(contract_value.acv AS FLOAT64) AS acv
  FROM `{ds}.vendor_contract_metadata`
)
SELECT d.*, c.client_code, c.client_name AS registry_name, c.registered,
       h.root_document_id, h.parent_document_id, h.parent_relationship, h.depth, h.family_role, h.family_size,
       h.is_latest_version, h.superseded_by_document_id
FROM docs AS d
LEFT JOIN `{ds}.clients` AS c ON c.client_id = d.client_id
LEFT JOIN `{ds}.document_hierarchy` AS h ON h.document_id = d.document_id AND h.side = d.side"""

RELATIONSHIPS_SQL = """SELECT relationship_id, side, client_id, from_document_id, relationship, to_document_id,
       is_parent_link, link_method, match_status, link_confidence, link_reason, citation_index,
       referenced_document_type, referenced_title, referenced_date, referenced_identifier, evidence_quote,
       evidence_page, linked_at
FROM `{ds}.document_relationships`"""

CLIENTS_SQL = """SELECT client_id, client_code, client_name, registered, name_aliases, updated_at
FROM `{ds}.clients`"""

DECISIONS_SQL = """SELECT decision_id, side, document_id, client_id, file_name, decision, reviewer, comment, changes,
       extracted_at, decided_at
FROM `{ds}.review_decisions`
ORDER BY decided_at DESC"""
DECISION_COLUMNS = ["decision_id", "side", "document_id", "client_id", "file_name", "decision", "reviewer", "comment",
                    "changes", "extracted_at", "decided_at"]


@dataclass(frozen=True)
class Dataset:
    docs: pd.DataFrame
    rels: pd.DataFrame
    clients: pd.DataFrame
    decisions: pd.DataFrame  # review_decisions, newest first (empty until a reviewer records one)
    loaded_at: datetime
    source: str  # project.dataset


@st.cache_resource(show_spinner=False)
def settings() -> Settings:
    return Settings.load()


# The gcloud CLI fallback credential is a static token valid for about an hour.
@st.cache_resource(ttl="45m", show_spinner=False)
def bq_client():
    s = settings()
    return bigquery_client(s.bq_project, s.bq_location)


def _frame(client, sql: str) -> pd.DataFrame:
    return client.query(sql).result().to_arrow(create_bqstorage_client=False).to_pandas()


def _decisions_frame(client, sql: str) -> pd.DataFrame:
    """The review_decisions rows; none before the first decision creates the table."""
    from google.api_core.exceptions import NotFound

    try:
        return _frame(client, sql)
    except NotFound:
        return pd.DataFrame(columns=DECISION_COLUMNS)


@st.cache_data(ttl=f"{CACHE_MINUTES}m", show_spinner=False)
def load_dataset() -> Dataset:
    s = settings()
    ds = f"{s.bq_project}.{s.bq_dataset}"
    client = bq_client()
    queries = {
        "docs": (_frame, DOCUMENTS_SQL.format(ds=ds, common=_COMMON_COLUMNS)),
        "rels": (_frame, RELATIONSHIPS_SQL.format(ds=ds)),
        "clients": (_frame, CLIENTS_SQL.format(ds=ds)),
        "decisions": (_decisions_frame, DECISIONS_SQL.format(ds=ds)),
    }
    with ThreadPoolExecutor(max_workers=len(queries)) as pool:
        futures = {name: pool.submit(read, client, sql) for name, (read, sql) in queries.items()}
        frames = {name: future.result() for name, future in futures.items()}
    decisions = _shape_decisions(frames["decisions"])
    docs = _shape_documents(frames["docs"], decisions)
    return Dataset(
        docs=docs,
        rels=_shape_relationships(frames["rels"], docs),
        clients=_shape_clients(frames["clients"]),
        decisions=decisions,
        loaded_at=datetime.now(timezone.utc),
        source=ds,
    )


def refresh() -> None:
    load_dataset.clear()


# ------------------------------------------------------------------ shaping
def _as_list(value: Any) -> list[str]:
    if isinstance(value, (list, tuple, np.ndarray)):
        return [str(v) for v in value]
    return []


def _text(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _bool(series: pd.Series, default: bool) -> pd.Series:
    return series.astype("boolean").fillna(default).astype(bool)


def truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def tidy_title(text: str) -> str:
    """Title-case a name written in capitals ('STATEMENT OF WORK FOR ASP' -> 'Statement of Work for ASP')."""
    letters = [c for c in text if c.isalpha()]
    if len(letters) < 4 or sum(c.isupper() for c in letters) < 0.8 * len(letters):
        return text
    tokens = list(_TITLE_TOKEN.finditer(text))
    last_end = tokens[-1].end() if tokens else -1
    previous: str | None = None

    def word(match: re.Match[str]) -> str:
        nonlocal previous
        token, lower = match.group(0), match.group(0).lower()
        after, previous = previous, lower
        is_edge = after is None or match.end() == last_end
        if lower in _WORD_CASE:
            return _WORD_CASE[lower]
        if len(token) == 1 and (after in _PART_WORDS or match.end() == last_end):
            return token.upper()
        if any(c.isdigit() for c in token) or (len(token) <= 3 and lower not in _SMALL_WORDS | _SHORT_WORDS):
            return token  # codes and acronyms such as SOW, MSA or CW242792
        if lower in _SMALL_WORDS and not is_edge:
            return lower
        return token.capitalize()

    return _TITLE_TOKEN.sub(word, text)


def short_company(name: str) -> str:
    """'United Wholesale Mortgage, LLC' -> 'United Wholesale Mortgage'."""
    previous = None
    while previous != name:
        previous, name = name, _COMPANY_SUFFIX.sub("", name).strip()
    return name or previous or ""


def humanize_field(name: str) -> str:
    return name.replace("_", " ")


def parse_reason(raw: str) -> tuple[str, str, str]:
    """(category, issue, detail) of one ``review_reasons`` entry, e.g. 'missing: agreement_name'."""
    prefix, _, rest = raw.partition(":")
    category = REVIEW_CATEGORIES.get(prefix.strip(), OTHER_CATEGORY).label
    rest = rest.strip()
    patterns = _REASONS[:1] if prefix.strip() == "missing" else _REASONS[1:]
    for pattern, issue, detail in patterns:
        match = pattern.fullmatch(rest)
        if match:
            formatters = {
                "p": lambda v: f"{float(v):.0%}",
                "f": humanize_field,
                "k": lambda v: f"'{TYPE_LABELS.get(v, v)}'",
                "d": str.capitalize,
            }
            values = {key: formatters.get(key, str)(value) for key, value in match.groupdict().items()}
            return category, issue.format(**values), detail.format(**values)
    text = (rest or raw).strip()
    text = text[:1].upper() + text[1:]
    return category, text, text


def clean_error(message: Any) -> str | None:
    """The readable part of a processing error, e.g. 'Content blocked by Model Armor'."""
    text = _text(message)
    if not text:
        return None
    found = re.search(r'"message"\s*:\s*"([^"]+)"', text)
    if found:
        return found.group(1)
    return truncate(re.sub(r"^\w+:\s*", "", text), 220)


def _shape_decisions(df: pd.DataFrame) -> pd.DataFrame:
    df = df.reindex(columns=DECISION_COLUMNS).copy()
    for column in ("extracted_at", "decided_at"):
        df[column] = pd.to_datetime(df[column], utc=True)
    df["changes"] = df["changes"].map(
        lambda value: [dict(c) for c in value] if isinstance(value, (list, tuple, np.ndarray)) else [])
    df["decision_label"] = df["decision"].map(DECISION_LABELS).fillna(df["decision"])
    return df.sort_values("decided_at", ascending=False, kind="stable").reset_index(drop=True)


def _current_decisions(df: pd.DataFrame, decisions: pd.DataFrame) -> pd.DataFrame:
    """Each document's latest review decision, while it still applies: until the file is extracted again."""
    latest = decisions.drop_duplicates(["side", "document_id"], keep="first")
    latest = latest[["side", "document_id", "decision", "decided_at", "reviewer", "extracted_at"]].rename(
        columns={"extracted_at": "decision_extracted_at"})
    merged = df[["side", "document_id", "extracted_at"]].merge(latest, on=["side", "document_id"], how="left")
    reviewed_at = merged["decision_extracted_at"]
    applies = reviewed_at.eq(merged["extracted_at"]) | (reviewed_at.isna() & (merged["extracted_at"] <= merged["decided_at"]))
    merged.loc[~applies, ["decision", "decided_at", "reviewer"]] = None
    merged.index = df.index
    return merged


def _follow_up(category: str, decision: Any, reviewer: Any) -> list[tuple[str, str, str]]:
    """The review item of a decision that leaves the review open, if the document's current decision is one."""
    if decision not in PENDING_DECISIONS:
        return []
    issue, detail = PENDING_DECISIONS[decision]
    return [(category, issue, detail.format(reviewer=reviewer if isinstance(reviewer, str) else "A reviewer"))]


def _shape_documents(df: pd.DataFrame, decisions: pd.DataFrame | None = None) -> pd.DataFrame:
    df = df.copy()
    for column in ("ocr_used", "registered", "needs_review"):
        df[column] = _bool(df[column], False)
    df["is_latest_version"] = _bool(df["is_latest_version"], True)
    df["family_role"] = df["family_role"].fillna("STANDALONE")
    df["family_size"] = df["family_size"].fillna(1).astype(int)
    df["depth"] = df["depth"].fillna(0).astype(int)
    df["root_document_id"] = df["root_document_id"].fillna(df["document_id"])
    df["review_reasons"] = df["review_reasons"].map(_as_list)

    df["side_label"] = df["side"].map(SIDES)
    df["type_label"] = df["document_type"].map(TYPE_LABELS).fillna(UNCLASSIFIED)
    df["execution_label"] = df["execution_status"].map(EXECUTION_LABELS).fillna(NOT_PROCESSED)
    df["role_label"] = df["family_role"].map(ROLE_LABELS).fillna(ROLE_LABELS["STANDALONE"])
    df["match_label"] = df["client_match"].map(MATCH_LABELS).fillna(NO_CLIENT)
    has_client = df["client_id"].notna()
    df["client_label"] = df["registry_name"].fillna(df["client_name"]).where(has_client, NO_CLIENT).fillna(NO_CLIENT)
    df["client_short"] = df["client_label"].map(short_company)

    paths = df["file_name"].map(lambda f: PurePosixPath(str(f).replace("\\", "/")))
    df["file_label"] = paths.map(lambda p: p.name)
    named = df["agreement_name"].map(_text).map(lambda s: tidy_title(s) if isinstance(s, str) else s)
    name = named.where(named.notna(), paths.map(lambda p: p.stem))
    df["display_name"] = name.map(lambda s: truncate(str(s), 64))
    df["short_name"] = name.map(lambda s: truncate(str(s), 30))

    # A reviewer's approval or rejection takes the document out of the review queue until it is extracted again;
    # corrections, a reopen or a re-extraction request keep it in the queue until someone approves or rejects it.
    current = _current_decisions(df, decisions if decisions is not None else _shape_decisions(pd.DataFrame()))
    df["decision"] = current["decision"]
    df["decision_label"] = current["decision"].map(DECISION_LABELS)
    df["decided_at"] = pd.to_datetime(current["decided_at"], utc=True)
    df["reviewer"] = current["reviewer"]
    approved, rejected = df["decision"].eq("APPROVED"), df["decision"].eq("REJECTED")
    pending = df["decision"].isin(list(PENDING_DECISIONS))
    df["reextract_requested"] = df["decision"].eq("REEXTRACT_REQUESTED")
    df["flagged"] = df["needs_review"]
    df["needs_review"] = (df["flagged"] | pending) & ~(approved | rejected)
    df["status"] = np.select(
        [rejected.to_numpy(), df["processing_status"].eq("FAILED").to_numpy(), approved.to_numpy(),
         df["needs_review"].to_numpy()],
        [STATUS_REJECTED, STATUS_FAILED, STATUS_REVIEWED, STATUS_REVIEW],
        STATUS_PROCESSED,
    )
    follow_up = REVIEW_CATEGORIES["reviewer"].label
    df["review_items"] = [
        [parse_reason(r) for r in reasons] + _follow_up(follow_up, decision, reviewer)
        for reasons, decision, reviewer in zip(df["review_reasons"], df["decision"], df["reviewer"])
    ]
    df["review_categories"] = df["review_items"].map(
        lambda items: sorted({c for c, _, _ in items}, key=CATEGORY_ORDER.index))
    df["issues"] = df["review_items"].map(lambda items: [detail for _, _, detail in items])
    df["error_short"] = df["error_message"].map(clean_error)
    df["doc_option"] = _document_options(df)
    return df.reset_index(drop=True)


def _document_options(df: pd.DataFrame) -> pd.Series:
    """Unique selectbox labels: name and client, then the effective date or an id where names repeat."""
    label = df["display_name"] + " · " + df["client_short"]
    dated = df["agreement_effective_date"].map(lambda d: d.isoformat() if isinstance(d, date) else "undated")
    label = label.where(~label.duplicated(keep=False), label + " · " + dated)
    return label.where(~label.duplicated(keep=False), label + " · " + df["document_id"].str[:6])


def _normalized(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (_text(value) or "").lower()).strip()


def _number(title: Any, identifier: Any) -> str:
    """The cited agreement's number, unless the title already ends with it."""
    number, name = _normalized(identifier), _normalized(title)
    return "" if not number or name == number or name.endswith(" " + number) else number


def citation_text(title: Any, kind: Any, when: Any, identifier: Any) -> str:
    cited = _text(title)
    text = tidy_title(cited) if cited else (
        f"{TYPE_LABELS.get(kind, 'Agreement')} (untitled)" if _text(kind) else "Unnamed agreement")
    if isinstance(when, date):
        text += f" dated {when:%d %b %Y}"
    if _number(title, identifier):
        text += f" (no. {_text(identifier)})"
    return text


def _citation_keys(rels: pd.DataFrame) -> list[str]:
    """One key per cited agreement. Citations of the same title by the same client's documents are one agreement,
    unless they disagree on its date or number."""
    rows = [
        ("|".join([side, _text(client) or "", _normalized(title) or _normalized(kind)]),
         when.isoformat() if isinstance(when, date) else "",
         _number(title, identifier))
        for side, client, title, kind, when, identifier in zip(
            rels["side"], rels["client_id"], rels["referenced_title"], rels["referenced_document_type"],
            rels["referenced_date"], rels["referenced_identifier"])
    ]
    frame = pd.DataFrame(rows, columns=["base", "date", "number"])
    split: set[str] = set()
    for column in ("date", "number"):
        stated = frame.loc[frame[column] != "", ["base", column]].drop_duplicates()
        counts = stated.groupby("base").size()
        split |= set(counts[counts > 1].index)
    return [base if base not in split else f"{base}|{when}|{number}" for base, when, number in rows]


def _shape_relationships(rels: pd.DataFrame, docs: pd.DataFrame) -> pd.DataFrame:
    rels = rels.copy()
    rels["is_parent_link"] = _bool(rels["is_parent_link"], False)
    for column in ("citation_index", "evidence_page"):
        rels[column] = rels[column].astype("Int64")
    has_target = rels["to_document_id"].notna()
    rels["status"] = np.select(
        [rels["match_status"].eq("AMBIGUOUS").to_numpy(), has_target.to_numpy(),
         rels["match_status"].eq("UNMATCHED").to_numpy()],
        [LINK_AMBIGUOUS, LINK_MATCHED, LINK_UNRESOLVED],
        LINK_NO_PARENT,
    )
    rels["relationship_label"] = rels["relationship"].map(RELATIONSHIP_LABELS).fillna(rels["relationship"])
    rels["method_label"] = rels["link_method"].map(METHOD_LABELS).fillna(rels["link_method"])
    names = docs.set_index("document_id")["display_name"]
    rels["from_name"] = rels["from_document_id"].map(names)
    rels["to_name"] = rels["to_document_id"].map(names)
    columns = ["referenced_title", "referenced_document_type", "referenced_date", "referenced_identifier"]
    rels["citation"] = [citation_text(*values) for values in rels[columns].itertuples(index=False)]
    rels["citation_key"] = _citation_keys(rels)
    return rels.reset_index(drop=True)


def _shape_clients(clients: pd.DataFrame) -> pd.DataFrame:
    clients = clients.copy()
    clients["name_aliases"] = clients["name_aliases"].map(_as_list)
    clients["registered"] = _bool(clients["registered"], False)
    clients["short_name"] = clients["client_name"].map(short_company)
    return clients.reset_index(drop=True)


# ------------------------------------------------------------------ dashboard views
def filter_side(docs: pd.DataFrame, side: str | None) -> pd.DataFrame:
    return docs[docs["side_label"] == side] if side in SIDES.values() else docs


@dataclass(frozen=True)
class Kpis:
    total: int
    processed: int
    failed: int
    review: int
    straight_through: int
    ocr: int
    avg_classification: float | None
    high_classification: float | None  # share of scored documents at 90% or more
    avg_extraction: float | None
    high_extraction: float | None  # share of scored documents at 90% or more
    latest_run: date | None
    latest_total: int
    latest_review: int
    parent_only: int  # flagged documents left out of `review`: their only open issue is the parent link


PARENT_ONLY = [REVIEW_CATEGORIES["link"].label]


def awaiting_review(docs: pd.DataFrame) -> pd.Series:
    """Documents in the review queue for more than their parent link. An ambiguous or rejected parent (the link:
    reasons) alone does not count: it resolves once the right parent is picked in Human review."""
    return docs["needs_review"] & docs["review_categories"].map(lambda c: list(c) != PARENT_ONLY)


def kpis(docs: pd.DataFrame, tz: str) -> Kpis:
    classification = docs["classification_confidence"].dropna()
    extraction = docs["extraction_confidence"].dropna()
    awaiting = awaiting_review(docs)
    extracted = docs["extracted_at"].dt.tz_convert(tz)
    latest = extracted.max()
    in_latest = (extracted.dt.normalize() == latest.normalize()) if pd.notna(latest) else extracted.notna() & False
    return Kpis(
        total=len(docs),
        processed=int(docs["processing_status"].eq("SUCCESS").sum()),
        failed=int(docs["processing_status"].eq("FAILED").sum()),
        review=int(awaiting.sum()),
        straight_through=int(docs["status"].eq(STATUS_PROCESSED).sum()),
        ocr=int(docs["ocr_used"].sum()),
        avg_classification=float(classification.mean()) if len(classification) else None,
        high_classification=float((classification >= 0.9).mean()) if len(classification) else None,
        avg_extraction=float(extraction.mean()) if len(extraction) else None,
        high_extraction=float((extraction >= 0.9).mean()) if len(extraction) else None,
        latest_run=latest.date() if pd.notna(latest) else None,
        latest_total=int(in_latest.sum()),
        latest_review=int((in_latest & awaiting).sum()),
        parent_only=int((docs["needs_review"] & ~awaiting).sum()),
    )


INTERVALS = ["Auto", "Hour", "Day", "Week", "Month"]
# Auto picks the first bucket whose limit covers the upload span.
_AUTO_BUCKETS = [
    (pd.Timedelta(hours=2), "5min", "5 minutes"),
    (pd.Timedelta(hours=12), "15min", "15 minutes"),
    (pd.Timedelta(days=3), "h", "hour"),
    (pd.Timedelta(days=92), "D", "day"),
    (pd.Timedelta(days=730), "W", "week"),
]
_FIXED_BUCKETS = {"Hour": ("h", "hour"), "Day": ("D", "day"), "Week": ("W", "week"), "Month": ("M", "month")}
INTAKE_SERIES = ["Straight-through", STATUS_REVIEWED, STATUS_REVIEW, STATUS_FAILED, STATUS_REJECTED]
_OPTIONAL_SERIES = {STATUS_REVIEWED, STATUS_REJECTED}  # shown once a reviewer has approved or rejected a document


def _bucket(local: pd.Series, freq: str) -> pd.Series:
    if freq == "W":
        return local.dt.to_period("W-SUN").dt.start_time
    if freq == "M":
        return local.dt.to_period("M").dt.start_time
    return local.dt.floor(freq)


def _bucket_labels(index: pd.DatetimeIndex, freq: str) -> list[str]:
    if index.empty:
        return []
    first, last = index[0], index[-1]  # sorted: built by pd.date_range
    one_day = first.normalize() == last.normalize()
    one_year = first.year == last.year
    fmt = {
        "D": "%d %b" if one_year else "%d %b %Y",
        "W": "Week of %d %b" if one_year else "Week of %d %b %Y",
        "M": "%b %Y",
    }.get(freq, "%H:%M" if one_day else "%d %b %H:%M")
    return [ts.strftime(fmt) for ts in index]


def intake_timeline(docs: pd.DataFrame, interval: str, tz: str) -> tuple[pd.DataFrame, str]:
    """Documents uploaded per time bucket, by outcome, with the running total; and the bucket size in words."""
    local = docs["uploaded_at"].dt.tz_convert(tz).dt.tz_localize(None)
    valid = local.notna()
    if not valid.any():
        return pd.DataFrame(columns=["bucket", *(s for s in INTAKE_SERIES if s not in _OPTIONAL_SERIES),
                                     "Total to date"]), ""
    if interval in _FIXED_BUCKETS:
        freq, unit = _FIXED_BUCKETS[interval]
    else:
        span = local[valid].max() - local[valid].min()
        freq, unit = next(((f, u) for limit, f, u in _AUTO_BUCKETS if span <= limit), ("M", "month"))
    buckets = _bucket(local[valid], freq)
    outcome = docs.loc[valid, "status"].replace({STATUS_PROCESSED: INTAKE_SERIES[0]})
    series = [s for s in INTAKE_SERIES if s not in _OPTIONAL_SERIES or outcome.eq(s).any()]
    columns = ["bucket", *series, "Total to date"]
    counts = pd.crosstab(buckets, outcome).reindex(columns=series, fill_value=0).rename_axis(columns=None)
    step = {"W": "W-MON", "M": "MS"}.get(freq, freq)
    full = pd.date_range(buckets.min(), buckets.max(), freq=step)
    counts = counts.reindex(full, fill_value=0)
    counts["Total to date"] = counts[series].sum(axis=1).cumsum()
    counts = counts.astype(int)
    counts.insert(0, "bucket", _bucket_labels(pd.DatetimeIndex(counts.index), freq))
    return counts.reset_index(drop=True)[columns], unit


def kpi_trends(docs: pd.DataFrame, tz: str) -> dict[str, list[float]]:
    """KPI sparklines per automatic intake bucket: running totals of documents ingested and processed, new
    reviews and failures per bucket, and the running average classification and extraction confidence in percent."""
    scores = {"classification": "classification_confidence", "extraction": "extraction_confidence"}
    keys = ("total", "processed", "review", "failed", *scores)
    local = docs["uploaded_at"].dt.tz_convert(tz).dt.tz_localize(None)
    valid = local.notna()
    if not valid.any():
        return {key: [] for key in keys}
    span = local[valid].max() - local[valid].min()
    freq = next((f for limit, f, _ in _AUTO_BUCKETS if span <= limit), "M")
    frame = pd.DataFrame({
        "bucket": _bucket(local[valid], freq),
        "total": 1,
        "processed": docs.loc[valid, "processing_status"].eq("SUCCESS").astype(int),
        "review": awaiting_review(docs.loc[valid]).astype(int),
        "failed": docs.loc[valid, "processing_status"].eq("FAILED").astype(int),
    })
    for key, column in scores.items():
        confidence = pd.to_numeric(docs.loc[valid, column], errors="coerce")
        frame[f"{key}_scored"] = confidence.notna().astype(int)
        frame[f"{key}_sum"] = confidence.fillna(0.0)
    step = {"W": "W-MON", "M": "MS"}.get(freq, freq)
    grouped = frame.groupby("bucket").sum()
    grouped = grouped.reindex(pd.date_range(grouped.index.min(), grouped.index.max(), freq=step), fill_value=0)
    running = grouped.cumsum()
    trends = {
        "total": [int(v) for v in running["total"]],
        "processed": [int(v) for v in running["processed"]],
        "review": [int(v) for v in grouped["review"]],
        "failed": [int(v) for v in grouped["failed"]],
    }
    for key in scores:
        scored = running[f"{key}_scored"]
        average = (running[f"{key}_sum"] / scored.where(scored > 0) * 100).dropna()
        trends[key] = [round(float(v), 1) for v in average]
    return trends


def pipeline_coverage(docs: pd.DataFrame) -> pd.DataFrame:
    total = len(docs)
    stages = [
        ("Ingested", total),
        ("Classified", int(docs["document_type"].notna().sum())),
        ("Metadata extracted", int(docs["processing_status"].eq("SUCCESS").sum())),
        ("Client identified", int(docs["client_id"].notna().sum())),
        ("Linked to a contract family", int(docs["family_role"].isin(["ROOT", "CHILD"]).sum())),
        ("Straight-through", int(docs["status"].eq(STATUS_PROCESSED).sum())),
    ]
    frame = pd.DataFrame(stages, columns=["stage", "documents"])
    share = frame["documents"] / total if total else frame["documents"] * 0.0
    frame["share"] = share.round(4)
    frame["label"] = [f"{n:,} · {s:.0%}" for n, s in zip(frame["documents"], share)]
    return frame


CLIENT_MIX_TOP = 7
MIX_BY_CLIENT = "Client"
MIX_BY_MATCH = "How identified"


def client_mix(docs: pd.DataFrame, by: str) -> tuple[pd.DataFrame, pd.Series]:
    """The donut's slices in display order (slice, name, documents) and each document's slice."""
    if by == MIX_BY_MATCH:
        slices = docs["match_label"]
        order = MATCH_ORDER
    else:
        identified = docs["client_id"].notna()
        counts = docs.loc[identified, "client_label"].value_counts()
        top = list(counts.index[:CLIENT_MIX_TOP])
        slices = docs["client_label"].where(docs["client_label"].isin(top) | ~identified, OTHER_CLIENTS)
        order = [*top, OTHER_CLIENTS, NO_CLIENT]
    counts = slices.value_counts()
    mix = pd.DataFrame({"slice": [s for s in order if s in counts.index]})
    mix["documents"] = [int(counts[s]) for s in mix["slice"]]
    special = {OTHER_CLIENTS, NO_CLIENT, *MATCH_ORDER}
    mix["name"] = [s if s in special else short_company(s) for s in mix["slice"]]
    return mix, slices


def client_portfolio(docs: pd.DataFrame) -> pd.DataFrame:
    """One row per client, largest first, with the unidentified documents last."""
    if docs.empty:
        return pd.DataFrame(columns=["client", "short_name", "code", "registry", "sides", "documents", "families",
                                     "review", "confidence", "latest_upload"])
    frame = docs.assign(is_root=docs["family_role"].eq("ROOT"))
    grouped = frame.groupby("client_label", sort=False)
    out = grouped.agg(
        code=("client_code", "first"),
        registered=("registered", "max"),
        identified=("client_id", "count"),
        documents=("document_id", "size"),
        families=("is_root", "sum"),
        review=("needs_review", "sum"),
        confidence=("extraction_confidence", "mean"),
        latest_upload=("uploaded_at", "max"),
    )
    sides = grouped["side_label"].unique()
    out["sides"] = [sorted(str(s) for s in sides[name]) for name in out.index]
    out["registry"] = np.select(
        [out["identified"].eq(0).to_numpy(), out["registered"].to_numpy()],
        ["Not identified", "Registered"],
        "Auto-created",
    )
    out = out.rename_axis("client").reset_index()
    out["short_name"] = [c if c == NO_CLIENT else short_company(c) for c in out["client"]]
    out["unidentified"] = out["client"].eq(NO_CLIENT)
    out = out.sort_values(["unidentified", "documents", "client"], ascending=[True, False, True])
    columns = ["client", "short_name", "code", "registry", "sides", "documents", "families", "review", "confidence",
               "latest_upload"]
    return out[columns].reset_index(drop=True)


MIX_TYPE = "Document type"
MIX_EXECUTION = "Execution status"


def document_mix(docs: pd.DataFrame, by: str) -> pd.DataFrame:
    """Documents per type (or execution status) and side, largest first."""
    column, order = ("execution_label", EXECUTION_ORDER) if by == MIX_EXECUTION else ("type_label", TYPE_ORDER)
    sides = [s for s in SIDES.values() if s in set(docs["side_label"])]
    if docs.empty:
        return pd.DataFrame(columns=["category", *sides])
    wide = pd.crosstab(docs[column], docs["side_label"]).reindex(index=order, columns=sides, fill_value=0)
    wide = wide[wide.sum(axis=1) > 0]
    wide = wide.loc[wide.sum(axis=1).sort_values(ascending=False, kind="stable").index]
    return wide.rename_axis(index="category", columns=None).reset_index()


def review_items(docs: pd.DataFrame) -> pd.DataFrame:
    """One row per review reason of each document awaiting review."""
    docs = docs[docs["needs_review"]]
    rows = [
        (doc_id, category, issue, detail)
        for doc_id, items in zip(docs["document_id"], docs["review_items"])
        for category, issue, detail in items
    ]
    items = pd.DataFrame(rows, columns=["document_id", "category", "issue", "detail"])
    columns = ["document_id", "display_name", "client_short", "type_label", "side_label", "extraction_confidence",
               "uploaded_at", "error_short"]
    return items.merge(docs[columns], on="document_id", how="left")


def review_queue(docs: pd.DataFrame) -> pd.DataFrame:
    """Flagged documents per review category, most severe category first."""
    items = review_items(docs)
    columns = ["category", "documents", "share", "top_issue", "clients", "oldest"]
    if items.empty:
        return pd.DataFrame(columns=columns)
    flagged = max(int(docs["needs_review"].sum()), 1)
    grouped = items.groupby("category")
    out = pd.DataFrame({
        "documents": grouped["document_id"].nunique(),
        "clients": grouped["client_short"].nunique(),
        "top_issue": grouped["issue"].agg(lambda s: f"{s.value_counts().index[0]} ({s.value_counts().iloc[0]})"),
        "oldest": grouped["uploaded_at"].min(),
    })
    out = out.reindex([c for c in CATEGORY_ORDER if c in out.index])
    out["share"] = (out["documents"] / flagged).round(4)
    return out.rename_axis("category").reset_index()[columns]


def queue_documents(docs: pd.DataFrame, category: str) -> pd.DataFrame:
    """The documents in one review category, oldest upload first, with their issues in that category."""
    items = review_items(docs)
    items = items[items["category"] == category]
    if items.empty:
        return pd.DataFrame(columns=["document_id", "document", "client", "type", "side", "issues", "error",
                                     "confidence", "uploaded_at"])
    grouped = items.groupby("document_id", sort=False)
    out = grouped.agg(
        document=("display_name", "first"),
        client=("client_short", "first"),
        type=("type_label", "first"),
        side=("side_label", "first"),
        issues=("detail", lambda s: list(dict.fromkeys(s))),
        error=("error_short", "first"),
        confidence=("extraction_confidence", "first"),
        uploaded_at=("uploaded_at", "first"),
    )
    return out.sort_values(["uploaded_at", "document"]).reset_index()


def to_csv(frame: pd.DataFrame) -> bytes:
    """CSV bytes with list cells joined by semicolons and times in ISO format."""
    out = frame.copy()
    for column in out.columns:
        if out[column].map(lambda v: isinstance(v, list)).any():
            out[column] = out[column].map(lambda v: "; ".join(map(str, v)) if isinstance(v, list) else v)
    return out.to_csv(index=False, date_format="%Y-%m-%dT%H:%M:%S%z").encode("utf-8")


def export_documents(docs: pd.DataFrame) -> bytes:
    """Every document with its classification, client, outcome and review reasons, as CSV."""
    return to_csv(pd.DataFrame({
        "document_id": docs["document_id"],
        "file_name": docs["file_label"],
        "agreement_name": docs["agreement_name"],
        "contract_side": docs["side_label"],
        "document_type": docs["type_label"],
        "client": docs["client_label"],
        "client_identified_by": docs["match_label"],
        "status": docs["status"],
        "execution_status": docs["execution_label"],
        "family_role": docs["role_label"],
        "family_size": docs["family_size"],
        "latest_version": docs["is_latest_version"],
        "effective_date": docs["agreement_effective_date"],
        "extraction_confidence": docs["extraction_confidence"].round(3),
        "ocr_used": docs["ocr_used"],
        "page_count": docs["page_count"],
        "uploaded_at": docs["uploaded_at"],
        "review_reasons": docs["issues"],
        "error": docs["error_short"],
        "gcs_uri": docs["gcs_uri"],
    }))


# ------------------------------------------------------------------ repository views
STATUS_QUEUED = "Queued"  # in the contracts bucket, not processed yet
# How a link reads from the document it points to.
INVERSE_RELATIONSHIP_LABELS = {
    "AMENDS": "Amended by",
    "AMENDS_AND_RESTATES": "Amended and restated by",
    "RENEWS": "Renewed by",
    "TERMINATES": "Terminated by",
    "ADDENDUM_TO": "Has addendum",
    "ISSUED_UNDER": "Governs",
    "VERSION_OF": "Later version of",
    "RELATED_TO": "Related to",
}


_EXECUTION_RANK = {"FULLY_EXECUTED": 3, "PARTIALLY_SIGNED": 2, "UNSIGNED": 1}  # as the linker ranks copies


def _rank_text(value: Any) -> str:
    if value is None or (pd.api.types.is_scalar(value) and pd.isna(value)):
        return ""
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


def version_groups(docs: pd.DataFrame) -> dict[str, list[str]]:
    """The copies of each document that has more than one version (a draft and its signed copy, say), keyed by the
    latest copy: their document ids from version 1 to the latest. Older copies point at the latest copy with
    ``superseded_by_document_id``; they are numbered in the order the linker ranks copies to choose the latest:
    unsigned, then partly signed, then fully executed, then by executed, effective and upload date."""
    ids = set(docs["document_id"])
    newer = {doc: successor for doc, successor in zip(docs["document_id"], docs["superseded_by_document_id"])
             if isinstance(successor, str) and successor != doc and successor in ids}

    def latest(doc: str) -> str:
        seen = {doc}
        while doc in newer and newer[doc] not in seen:
            doc = newer[doc]
            seen.add(doc)
        return doc

    older: dict[str, list[str]] = {}
    for doc in newer:
        top = latest(doc)
        if top != doc:
            older.setdefault(top, []).append(doc)
    rank = {doc: (_EXECUTION_RANK.get(status, 0), _rank_text(executed), _rank_text(effective), _rank_text(uploaded),
                  doc)
            for doc, status, executed, effective, uploaded in zip(
                docs["document_id"], docs["execution_status"], docs["fully_executed_date"],
                docs["agreement_effective_date"], docs["uploaded_at"])}
    return {top: [*sorted(copies, key=rank.__getitem__), top] for top, copies in older.items()}


def version_chains(docs: pd.DataFrame) -> pd.DataFrame:
    """Each document's place among the versions of its document (see version_groups): ``version`` (1 is the
    earliest, the latest copy is the last) and ``versions`` (how many there are; 1 for a document with one copy)."""
    ids = docs["document_id"].tolist()
    number, count = dict.fromkeys(ids, 1), dict.fromkeys(ids, 1)
    for members in version_groups(docs).values():
        for position, doc in enumerate(members, start=1):
            number[doc], count[doc] = position, len(members)
    return pd.DataFrame({"version": [number[d] for d in ids], "versions": [count[d] for d in ids]},
                        index=pd.Index(ids, name="document_id"))


def linked_counts(rels: pd.DataFrame) -> pd.Series:
    """How many other documents each document is linked to, counting matched links in either direction."""
    matched = rels.loc[rels["status"].eq(LINK_MATCHED), ["from_document_id", "to_document_id"]]
    pairs = pd.concat([
        matched.set_axis(["document_id", "other"], axis=1),
        matched[["to_document_id", "from_document_id"]].set_axis(["document_id", "other"], axis=1),
    ])
    pairs = pairs[pairs["document_id"] != pairs["other"]].drop_duplicates()
    return pairs.groupby("document_id").size()


def document_links(rels: pd.DataFrame, doc_id: str) -> pd.DataFrame:
    """The documents linked to one document, read from it ("Amends", "Amended by"), then the agreements it cites
    that are not in the repository. Columns: relationship, name, document_id (None for a citation) and status."""
    matched = rels["status"].eq(LINK_MATCHED)
    outgoing = rels[rels["from_document_id"].eq(doc_id) & matched]
    incoming = rels[rels["to_document_id"].eq(doc_id) & matched & rels["from_document_id"].ne(doc_id)]
    cited = rels[rels["from_document_id"].eq(doc_id) & rels["status"].isin([LINK_UNRESOLVED, LINK_AMBIGUOUS])]
    columns = ["relationship", "name", "document_id", "status"]
    parts = [
        pd.DataFrame({"relationship": outgoing["relationship_label"], "name": outgoing["to_name"],
                      "document_id": outgoing["to_document_id"], "status": outgoing["status"]}),
        pd.DataFrame({"relationship": incoming["relationship"].map(INVERSE_RELATIONSHIP_LABELS)
                      .fillna(incoming["relationship_label"]), "name": incoming["from_name"],
                      "document_id": incoming["from_document_id"], "status": incoming["status"]}),
        pd.DataFrame({"relationship": cited["relationship_label"], "name": cited["citation"],
                      "document_id": None, "status": cited["status"]}),
    ]
    filled = [part for part in parts if not part.empty]
    links = pd.concat(filled, ignore_index=True) if filled else pd.DataFrame(columns=columns)
    return links.drop_duplicates(["relationship", "name", "document_id"]).reset_index(drop=True)[columns]


def search_documents(docs: pd.DataFrame, text: str) -> pd.Series:
    """Documents whose name, file name, client, counterparty or id contain every word of ``text`` (any case)."""
    words = text.lower().split()
    if not words:
        return pd.Series(True, index=docs.index)
    haystack = docs["display_name"].astype(str)
    for column in ("agreement_name", "file_label", "client_label", "counterparty", "document_id"):
        haystack = haystack + " " + docs[column].fillna("").astype(str)
    haystack = haystack.str.lower()
    mask = pd.Series(True, index=docs.index)
    for word in words:
        mask &= haystack.str.contains(word, regex=False)
    return mask


def size_text(size: Any) -> str:
    """A file size in KB or MB."""
    value = pd.to_numeric(size, errors="coerce")
    if pd.isna(value):
        return "—"
    return f"{value / 1_000_000:,.1f} MB" if value >= 1_000_000 else f"{max(value / 1_000, 1):,.0f} KB"
