"""The AI contract assistant: an agent that answers questions about the contracts from three kinds of evidence, and
cites the documents and pages each answer rests on.

- Structured data: read-only SQL over the contract metadata in BigQuery. A query must be one SELECT over the contract
  dataset; a dry run checks that before it runs, and the bytes it may scan are capped.
- Document intelligence: BM25 full-text search over the pages of the contract files, and a document's extracted
  fields with the page and quote each value was read from.
- Graph intelligence: a document's contract family (master agreement, amendments, SOWs, versions) with the evidence
  of each link, and the agreements the family cites that have not been uploaded.

``Agent.run`` talks to the model through the LiteLLM proxy and yields events as it works (a step starting or
finishing, answer text), recording everything in a ``Turn`` that the page stores and redraws. Every model call is
reserved against the assistant's own spend cap (ASSISTANT_BUDGET_USD) before it is sent and settled with the cost the
proxy reports. Without a model (no LiteLLM key, or the cap is reached) the agent answers in search-only mode: the
passages that best match the question, cited like an answer.
"""
from __future__ import annotations

import json
import math
import re
import time
import unicodedata
import uuid
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from functools import cached_property
from typing import Any, Literal

import pandas as pd
import requests
import streamlit as st

from core import data, documents, review
from core.components import md
from contract_pipeline import llm, schema  # noqa: E402 - core.data puts the project root on sys.path
from contract_pipeline.config import ALL_FIELDS, load_side  # noqa: E402
from contract_pipeline.normalize import is_empty  # noqa: E402
from contract_pipeline.store import plain  # noqa: E402

MAX_ROUNDS = 8  # model calls per question; the last one must answer
MAX_TOKENS = 8192  # per model call, reasoning included
HISTORY_TURNS = 6  # earlier exchanges of the chat sent with a question
ATTEMPTS = 3  # tries of a model call that fails before it streams anything
TIMEOUT = (15, 180)  # connect, read (seconds)
PRICE_FACTOR = 1.1  # the proxy's price over llm.PRICE_IN / PRICE_OUT
RESERVE_FACTOR = 1.25  # margin of the worst-case reservation over the estimate
CHARS_PER_TOKEN = 3.0

SQL_ROWS = 200
SQL_BYTES = 2 * 1024 ** 3
SQL_SECONDS = 60
CELL_CHARS = 300
RESULT_CHARS = 30_000

SEARCH_HITS, SEARCH_MAX_HITS = 8, 15
HITS_PER_DOCUMENT = 2
SNIPPET_WORDS = 45
QUOTE_CHARS = 220
BM25_K1, BM25_B = 1.5, 0.75
FEEDBACK_FILE = "assistant_feedback.jsonl"

ORIGIN_METADATA = "Metadata"
ORIGIN_TEXT = "Contract text"
ORIGIN_FIELD = "Extracted field"
ORIGIN_LINK = "Relationship evidence"


class AssistantError(RuntimeError):
    """A failure explained for the user."""


class ToolError(Exception):
    """A tool call the model should correct; the message is sent back to it."""


# ------------------------------------------------------------------ sources and citations
@dataclass(frozen=True)
class Source:
    """Evidence a tool returned, which an answer cites as [ref]."""
    ref: int
    document_id: str
    side: str
    name: str  # the document's display name
    file_name: str  # the file's base name
    doc_option: str  # the document's label in the pages' document pickers
    page: int | None  # 1-based page of the passage; None for the document's metadata
    quote: str | None  # the passage, highlighted on the page
    origin: str  # ORIGIN_*
    detail: str = ""  # what it supports, such as a field's label


class SourceBook:
    """The sources of one answer, numbered in the order the tools returned them: one per document page."""

    def __init__(self) -> None:
        self.items: dict[int, Source] = {}
        self._refs: dict[tuple[str, int | None], int] = {}

    def add(self, doc: pd.Series, page: int | None = None, quote: str | None = None, origin: str = ORIGIN_METADATA,
            detail: str = "") -> int:
        key = (str(doc["document_id"]), page)
        if key not in self._refs:
            ref = len(self.items) + 1
            self.items[ref] = Source(ref, key[0], str(doc["side"]), str(doc["display_name"]), str(doc["file_label"]),
                                     str(doc["doc_option"]), page, quote, origin, detail)
            self._refs[key] = ref
        return self._refs[key]

    def __len__(self) -> int:
        return len(self.items)


_CITATION = re.compile(r"[ \t]*\[(\d+(?:\s*[,\u2013-]\s*\d+)*)\](?!\()")
_OPEN_CITATION = re.compile(r"[ \t]*\[[\d,\s\u2013-]*$")


def _ref_numbers(text: str) -> list[int]:
    numbers = []
    for part in re.split(r"\s*,\s*", text.strip()):
        bounds = re.split(r"\s*[\u2013-]\s*", part)
        if len(bounds) == 2 and all(b.isdigit() for b in bounds):
            low, high = int(bounds[0]), int(bounds[1])
            numbers += range(low, high + 1) if 0 <= high - low <= 20 else [low, high]
        elif part.isdigit():
            numbers.append(int(part))
    return numbers


@dataclass(frozen=True)
class Answer:
    markdown: str
    cited: list[tuple[int, Source]]  # (number shown, source) in the order first cited


def render_answer(raw: str, book: SourceBook, *, partial: bool = False, badges: bool = True) -> Answer:
    """The answer with its citations renumbered 1, 2, ... in the order they first appear, shown as badges (or as
    [n] when ``badges`` is False). Citations of refs no tool returned are dropped. ``partial`` hides a citation that
    is still streaming."""
    shown: dict[int, int] = {}

    def cite(match: re.Match) -> str:
        refs = [ref for ref in dict.fromkeys(_ref_numbers(match.group(1))) if ref in book.items]
        if not refs:
            return ""
        numbers = [shown.setdefault(ref, len(shown) + 1) for ref in refs]
        return " " + (" ".join(f":blue-badge[{n}]" for n in numbers) if badges
                      else "".join(f"[{n}]" for n in numbers))

    text = _CITATION.sub(cite, raw)
    if partial:
        text = _OPEN_CITATION.sub("", text)
    return Answer(text, [(number, book.items[ref]) for ref, number in shown.items()])


def strip_citations(raw: str) -> str:
    return _CITATION.sub("", raw)


# ------------------------------------------------------------------ turns and events
StepState = Literal["running", "complete", "error"]


@dataclass
class Step:
    """One tool call of an answer, as the reasoning trace shows it."""
    tool: str
    purpose: str
    arguments: dict[str, Any]
    activity: str  # what the assistant is doing while the tool runs
    note: str = ""  # what the model wrote before it called the tool
    state: StepState = "running"
    summary: str = ""
    error: str | None = None
    seconds: float = 0.0
    view: dict[str, Any] = field(default_factory=dict)  # the tool's detail for the trace

    @property
    def title(self) -> str:
        tool = TOOLS.get(self.tool)
        return tool.title if tool else self.tool

    @property
    def icon(self) -> str:
        tool = TOOLS.get(self.tool)
        return tool.icon if tool else ":material/build:"


@dataclass
class Usage:
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    cost: float = 0.0

    def add(self, usage: dict[str, Any], cost: float) -> None:
        self.calls += 1
        self.input_tokens += int(usage.get("prompt_tokens") or 0)
        self.output_tokens += int(usage.get("completion_tokens") or 0)
        self.reasoning_tokens += int((usage.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0)
        self.cost += cost


Mode = Literal["agent", "search"]


@dataclass(eq=False)
class Turn:
    """A question and the assistant's answer, with the steps taken and the sources the tools returned."""
    question: str
    scope: str  # the contract side the question was asked for
    mode: Mode
    model: str
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:10])
    asked_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    steps: list[Step] = field(default_factory=list)
    sources: SourceBook = field(default_factory=SourceBook)
    raw: str = ""  # the answer as the model wrote it: citations are source refs
    state: Literal["running", "complete", "error"] = "running"
    error: str | None = None
    usage: Usage = field(default_factory=Usage)
    seconds: float = 0.0

    def answer(self, *, partial: bool = False) -> Answer:
        return render_answer(self.raw, self.sources, partial=partial)


@dataclass(frozen=True)
class StepStarted:
    step: Step


@dataclass(frozen=True)
class StepFinished:
    step: Step


@dataclass(frozen=True)
class Text:
    delta: str


@dataclass(frozen=True)
class TextDiscarded:
    """The text streamed so far introduced tool calls instead of answering; it is the next step's note."""


Event = StepStarted | StepFinished | Text | TextDiscarded


# ------------------------------------------------------------------ scope
@dataclass(frozen=True, eq=False)
class Scope:
    """What the tools read: the documents of the contract side chosen in the sidebar."""
    side: str  # data.ALL_SIDES or a side label
    docs: pd.DataFrame  # the documents of the side
    all_docs: pd.DataFrame
    rels: pd.DataFrame
    dataset: str  # project.dataset
    decisions: bool  # a reviewer has recorded a decision, so the review_decisions table exists

    @classmethod
    def of(cls, dataset: data.Dataset, side: str) -> Scope:
        docs = data.filter_side(dataset.docs, side)
        rels = dataset.rels[dataset.rels["side"].isin(set(docs["side"]))]
        return cls(side, docs, dataset.docs, rels, dataset.source, not dataset.decisions.empty)

    @property
    def side_codes(self) -> list[str]:
        return [code for code, label in data.SIDES.items() if self.side in (data.ALL_SIDES, label)]

    @cached_property
    def by_id(self) -> dict[str, pd.Series]:
        return {str(doc["document_id"]): doc for _, doc in self.docs.iterrows()}


# ------------------------------------------------------------------ tools
@dataclass(frozen=True)
class Tool:
    name: str
    title: str  # the trace card's title
    icon: str
    activity: str  # what the assistant is doing while the tool runs
    description: str
    parameters: dict[str, Any]  # JSON schema of the arguments
    required: tuple[str, ...]
    run: Callable[[Scope, SourceBook, dict[str, Any], Step], dict[str, Any]]
    busy: Callable[[Scope], str | None] | None = None  # a longer activity, such as building an index

    def spec(self) -> dict[str, Any]:
        purpose = {"type": "string", "description": "Why you call the tool, in a few words the user will read, "
                                                    "such as 'Find MSAs that expire in the next 90 days'."}
        return {"type": "function", "function": {
            "name": self.name, "description": self.description,
            "parameters": {"type": "object", "properties": {**self.parameters, "purpose": purpose},
                           "required": [*self.required, "purpose"]}}}

    def activity_for(self, scope: Scope) -> str:
        return (self.busy(scope) if self.busy else None) or self.activity


def _clip(text: Any, limit: int) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _cell(value: Any) -> Any:
    """A result value for the model: long text and large lists are shortened."""
    value = plain(value)
    if isinstance(value, str):
        return _clip(value, CELL_CHARS) if len(value) > CELL_CHARS else value
    if isinstance(value, (list, dict)):
        text = json.dumps(value, ensure_ascii=False, default=str)
        return value if len(text) <= CELL_CHARS else _clip(text, CELL_CHARS)
    if isinstance(value, float) and math.isnan(value):
        return None
    return value


def _display(value: Any) -> Any:
    """A result value for the trace's table: lists and structs as JSON text."""
    value = plain(value)
    return json.dumps(value, ensure_ascii=False, default=str) if isinstance(value, (list, dict)) else value


def _date_text(value: Any) -> str | None:
    return None if value is None or pd.isna(value) else pd.Timestamp(value).strftime("%Y-%m-%d")


def _size_text(count: int | None) -> str:
    if not count:
        return "0 B"
    for unit in ("B", "KB", "MB", "GB"):
        if count < 1024 or unit == "GB":
            return f"{count:,.0f} {unit}" if unit == "B" else f"{count:,.1f} {unit}"
        count /= 1024
    return ""


def _fit(content: dict[str, Any], rows_key: str = "rows") -> None:
    """Drop rows from the end until the content's JSON is at most RESULT_CHARS long."""
    rows = content.get(rows_key) or []
    original = len(rows)
    while rows and len(json.dumps(content, ensure_ascii=False, default=str)) > RESULT_CHARS:
        del rows[max(1, len(rows) * 3 // 4):]
        if len(rows) == 1:
            break
    if len(rows) < original:
        content["truncated"] = (f"Only {len(rows)} of the {original} rows fit in the result: select fewer or "
                                "shorter columns, or aggregate.")


# ---- query_metadata
_FORBIDDEN_SQL = re.compile(r"INFORMATION_SCHEMA|EXTERNAL_QUERY|\b(?:ML|AI|KEYS)\s*\.\s*\w+\s*\(|`?region-",
                            re.IGNORECASE)


def _bq_message(error: Exception) -> str:
    text = str(getattr(error, "message", None) or error)
    text = re.sub(r"^(?:\d{3}\s+)?(?:GET|POST|PUT|PATCH|DELETE)\s+https?://\S+:\s*", "", text)  # the request line
    return _clip(re.split(r"\n\s*Location:|\n\s*Job ID:", text)[0], 500)


def _query_metadata(scope: Scope, book: SourceBook, args: dict[str, Any], step: Step) -> dict[str, Any]:
    from google.api_core.exceptions import GoogleAPICallError
    from google.cloud import bigquery

    sql = str(args.get("sql") or "").strip().rstrip(";").strip()
    step.view["sql"] = sql
    if not sql:
        raise ToolError("Pass the SQL to run.")
    if _FORBIDDEN_SQL.search(sql):
        raise ToolError("Query only the tables and views of the contract dataset: INFORMATION_SCHEMA, "
                        "EXTERNAL_QUERY and ML or AI functions are not allowed.")
    project, _, dataset = scope.dataset.partition(".")
    client = data.bq_client()

    def config(**options: Any) -> bigquery.QueryJobConfig:
        return bigquery.QueryJobConfig(default_dataset=scope.dataset, maximum_bytes_billed=SQL_BYTES,
                                       use_legacy_sql=False, **options)

    try:
        check = client.query(sql, job_config=config(dry_run=True, use_query_cache=False))
    except GoogleAPICallError as error:
        raise ToolError(f"BigQuery rejected the query: {_bq_message(error)}") from None
    if check.statement_type != "SELECT":
        raise ToolError(f"Only one SELECT statement can run; this is {check.statement_type or 'not a query'}.")
    outside = sorted({f"{t.project}.{t.dataset_id}" for t in check.referenced_tables or []
                      if (t.project, t.dataset_id) != (project, dataset)})
    if outside:
        raise ToolError(f"Query only the contract dataset {scope.dataset}, not {', '.join(outside)}.")
    try:
        job = client.query(sql, job_config=config())
        result = job.result(timeout=SQL_SECONDS, max_results=SQL_ROWS)
        columns = [column.name for column in result.schema]
        rows = [dict(row.items()) for row in result]
    except GoogleAPICallError as error:
        raise ToolError(f"The query failed: {_bq_message(error)}") from None
    except TimeoutError:
        raise ToolError(f"The query ran for more than {SQL_SECONDS} seconds: simplify it.") from None
    total = int(result.total_rows or len(rows))

    refs: list[int | None] = []
    elsewhere = 0
    for row in rows:
        doc_id = row.get("document_id")
        doc = scope.by_id.get(doc_id) if isinstance(doc_id, str) else None
        refs.append(book.add(doc) if doc is not None else None)
        if doc is None and isinstance(doc_id, str) and doc_id in set(scope.all_docs["document_id"]):
            elsewhere += 1
    cite = any(ref is not None for ref in refs)
    content: dict[str, Any] = {
        "columns": (["ref"] if cite else []) + columns,
        "rows": [([ref] if cite else []) + [_cell(row.get(c)) for c in columns] for ref, row in zip(refs, rows)],
        "row_count": total,
    }
    if total > len(rows):
        content["note"] = (f"Only the first {len(rows)} of {total:,} rows are returned: filter or aggregate in SQL "
                           "to see the rest.")
    if elsewhere:
        codes = " or ".join(f"'{code}'" for code in scope.side_codes)
        content["scope_warning"] = (f"{elsewhere} rows are documents outside the scope ({scope.side} contracts): "
                                    f"filter on side = {codes}.")
    _fit(content)

    frame = pd.DataFrame([[_display(row.get(c)) for c in columns] for row in rows], columns=columns)
    if cite:
        frame.insert(0, "ref", pd.array(refs, dtype="Int64"))
    step.view.update(rows=frame, total=total, scanned=job.total_bytes_processed, cached=bool(job.cache_hit))
    scanned = "from cache" if job.cache_hit else f"{_size_text(job.total_bytes_processed)} scanned"
    step.summary = f"{total:,} row{'s' if total != 1 else ''} · {scanned}"
    return content


# ---- search_contract_text
_WORD = re.compile(r"[a-z0-9]+")
_PHRASE = re.compile(r'"([^"]{3,})"')
_STOPWORDS = frozenset(
    "a an and are as at be been by for from has have in into is it its of on or that the their this to was were will "
    "with shall any all such which who what when where how do does".split())


def _stem(word: str) -> str:
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]
    return word


def _normal(text: str) -> str:
    return unicodedata.normalize("NFKC", text).lower()


def _terms(text: str) -> list[str]:
    return [_stem(word) for word in _WORD.findall(_normal(text)) if word not in _STOPWORDS]


FileKey = tuple[str, str, str, str | None]  # document_id, side, file_name, URI


@dataclass(frozen=True)
class TextIndex:
    """BM25 over the pages of the contract files; scanned pages without a text layer are not indexed."""
    pages: tuple[tuple[str, int], ...]  # (document_id, page) of each indexed page
    texts: tuple[str, ...]
    lengths: tuple[int, ...]
    postings: dict[str, dict[int, int]]  # term -> {page index: occurrences}
    average: float
    empty: frozenset[str]  # documents without searchable text

    def search(self, query: str, allowed: set[str], limit: int) -> list[tuple[float, int]]:
        terms = list(dict.fromkeys(_terms(query)))
        scores: dict[int, float] = defaultdict(float)
        total = len(self.pages)
        for term in terms:
            posting = self.postings.get(term)
            if not posting:
                continue
            idf = math.log(1 + (total - len(posting) + 0.5) / (len(posting) + 0.5))
            for i, count in posting.items():
                if self.pages[i][0] in allowed:
                    norm = count + BM25_K1 * (1 - BM25_B + BM25_B * self.lengths[i] / self.average)
                    scores[i] += idf * count * (BM25_K1 + 1) / norm
        phrases = [" ".join(_normal(p).split()) for p in _PHRASE.findall(query)]
        if phrases:
            for i in scores:
                text = " ".join(_normal(self.texts[i]).split())
                scores[i] *= 1 + sum(phrase in text for phrase in phrases)
        ranked = sorted(scores.items(), key=lambda item: -item[1])
        hits, per_document = [], Counter()
        for i, score in ranked:
            doc_id = self.pages[i][0]
            if per_document[doc_id] < HITS_PER_DOCUMENT:
                per_document[doc_id] += 1
                hits.append((score, i))
                if len(hits) == limit:
                    break
        return hits


_INDEXED: set[int] = set()  # hashes of the file lists whose index is built


def _files(docs: pd.DataFrame) -> tuple[FileKey, ...]:
    return tuple(sorted(
        (str(d["document_id"]), str(d["side"]), str(d["file_name"] or ""),
         d["gcs_uri"] if isinstance(d["gcs_uri"], str) else None)
        for _, d in docs.iterrows()))


@st.cache_resource(show_spinner=False, max_entries=2)
def text_index(files: tuple[FileKey, ...]) -> TextIndex:
    pages: list[tuple[str, int]] = []
    texts: list[str] = []
    lengths: list[int] = []
    postings: dict[str, dict[int, int]] = defaultdict(dict)
    empty = set()
    for doc_id, side, name, uri in files:
        try:
            page_texts = documents.page_texts(documents.FileRef(side, name, uri))
        except Exception:  # noqa: BLE001 - a file that can't be read has no text to search
            page_texts = []
        found = False
        for number, text in enumerate(page_texts, start=1):
            words = _terms(text)
            if not words:
                continue
            found = True
            i = len(pages)
            pages.append((doc_id, number))
            texts.append(text)
            lengths.append(len(words))
            for term, count in Counter(words).items():
                postings[term][i] = count
        if not found:
            empty.add(doc_id)
    _INDEXED.add(hash(files))
    return TextIndex(tuple(pages), tuple(texts), tuple(lengths), dict(postings),
                     sum(lengths) / max(len(lengths), 1), frozenset(empty))


def _indexing(scope: Scope) -> str | None:
    if hash(_files(scope.all_docs)) in _INDEXED:
        return None
    return f"Indexing the text of {len(scope.all_docs):,} contract files for search (first search only)"


def _snippet(text: str, terms: set[str], size: int = SNIPPET_WORDS) -> str:
    """The window of ``size`` words with the most query terms (distinct first), starting just before the first."""
    words = text.split()
    if len(words) <= size:
        return " ".join(words)
    found = [{_stem(w) for w in _WORD.findall(_normal(word))} & terms for word in words]
    best, best_key = 0, (-1, -1)
    counts: Counter = Counter()
    for i, matched in enumerate(found):
        counts.update(matched)
        if i >= size:
            counts.subtract(found[i - size])
        if i >= size - 1:
            key = (sum(1 for c in counts.values() if c > 0), sum(counts.values()))
            if key > best_key:
                best, best_key = i - size + 1, key
    first = next((j for j in range(best, best + size) if found[j]), best)
    start = max(0, min(first - 4, len(words) - size))
    return " ".join(words[start:start + size])


def _search_text(scope: Scope, book: SourceBook, args: dict[str, Any], step: Step) -> dict[str, Any]:
    query = " ".join(str(args.get("query") or "").split())
    if not _terms(query):
        raise ToolError("Pass the words to search for.")
    try:
        limit = min(max(int(args.get("limit") or SEARCH_HITS), 1), SEARCH_MAX_HITS)
    except (TypeError, ValueError):
        limit = SEARCH_HITS
    wanted = {str(i) for i in args.get("document_ids") or [] if i}
    in_scope = set(scope.docs["document_id"])
    allowed = in_scope & wanted if wanted else in_scope
    if wanted and not allowed:
        raise ToolError("None of the document_ids is a document in scope: take them from query_metadata results.")
    step.view["query"] = query
    index = text_index(_files(scope.all_docs))
    terms = set(_terms(query))
    hits = []
    for _, i in index.search(query, allowed, limit):
        doc_id, page = index.pages[i]
        doc = scope.by_id[doc_id]
        passage = _snippet(index.texts[i], terms)
        ref = book.add(doc, page, passage, ORIGIN_TEXT)
        hits.append({"ref": ref, "document_id": doc_id, "document": doc["display_name"], "file": doc["file_label"],
                     "client": doc["client_short"], "type": doc["type_label"], "page": page, "text": passage})
    unsearchable = allowed & index.empty
    searched = len(allowed - index.empty)
    content: dict[str, Any] = {"query": query, "documents_searched": searched, "hits": hits}
    if unsearchable:
        content["not_searchable"] = (f"{len(unsearchable)} of the {len(allowed)} documents searched are scanned images "
                                     "without a text layer, so their text can't be searched; their extracted metadata "
                                     "is in BigQuery.")
    if not hits:
        content["note"] = "No passage matches: try other words or synonyms, or query the metadata."
    step.view.update(hits=hits, searched=searched, unsearchable=len(unsearchable))
    documents_hit = len({hit["document_id"] for hit in hits})
    step.summary = (f"{len(hits)} passage{'s' if len(hits) != 1 else ''} in {documents_hit} "
                    f"document{'s' if documents_hit != 1 else ''}" if hits else "No matching passage")
    return content


# ---- get_document and get_contract_family
def _resolve(scope: Scope, reference: Any) -> pd.Series | list[dict[str, Any]]:
    """The document a document_id or a name names, or the candidates when a name fits several."""
    key = " ".join(str(reference or "").split())
    if not key:
        raise ToolError("Pass a document_id or a document name.")
    if key in scope.by_id:
        return scope.by_id[key]
    docs = scope.docs
    haystack = (docs["file_label"].astype(str) + " | " + docs["display_name"].astype(str) + " | "
                + docs["agreement_name"].fillna("").astype(str)).str.lower()
    found = docs[haystack.str.contains(key.lower(), regex=False)]
    if found.empty:
        raise ToolError(f"No document in scope matches '{key}'. Find its document_id with query_metadata, e.g. "
                        "LOWER(file_name) LIKE '%...%'.")
    if len(found) == 1:
        return scope.by_id[str(found.iloc[0]["document_id"])]
    return [{"document_id": d["document_id"], "document": d["display_name"], "file": d["file_label"],
             "type": d["type_label"], "client": d["client_short"]} for _, d in found.head(10).iterrows()]


def _candidates(found: list[dict[str, Any]], step: Step) -> dict[str, Any]:
    step.view["candidates"] = found
    step.summary = f"{len(found)} documents match: the model picks one"
    return {"candidates": found, "note": "Several documents match: call again with one document_id."}


def _get_document(scope: Scope, book: SourceBook, args: dict[str, Any], step: Step) -> dict[str, Any]:
    found = _resolve(scope, args.get("document"))
    if isinstance(found, list):
        return _candidates(found, step)
    doc = found
    row = review.full_row(str(doc["side"]), str(doc["document_id"]), str(doc["row_updated_at"])) or {}
    provenance = {p.get("field_name"): p for p in row.get("field_provenance") or [] if isinstance(p, dict)}
    fields, missing, table = [], [], []
    for spec in review.side_config(str(doc["side"])).fields:
        value = row.get(spec.name)
        evidence = provenance.get(spec.name) or {}
        if is_empty(value):
            missing.append(spec.label)
            continue
        entry: dict[str, Any] = {"field": spec.name, "label": spec.label, "value": _cell(value)}
        if evidence.get("source"):
            entry["source"] = evidence["source"]
        page, quote = evidence.get("page"), evidence.get("evidence_quote")
        origin = scope.by_id.get(str(evidence.get("source_document_id") or doc["document_id"]), doc)
        if page and quote:
            entry.update(page=int(page), quote=_clip(quote, QUOTE_CHARS),
                         ref=book.add(origin, int(page), str(quote), ORIGIN_FIELD, spec.label))
            if origin is not doc:
                entry["inherited_from"] = origin["display_name"]
        if evidence.get("confidence") is not None:
            entry["confidence"] = round(float(evidence["confidence"]), 2)
        fields.append(entry)
        table.append({"Field": spec.label, "Value": _clip(_display(value), 120), "Page": entry.get("page"),
                      "ref": entry.get("ref")})
    overview = {
        "ref": book.add(doc), "document_id": doc["document_id"], "document": doc["display_name"],
        "file": doc["file_label"], "side": doc["side_label"], "client": doc["client_label"],
        "type": doc["type_label"], "subtype": doc["document_subtype"], "execution": doc["execution_label"],
        "review_status": doc["status"], "pages": int(doc["page_count"] or 0), "scanned": bool(doc["ocr_used"]),
        "family_role": doc["role_label"], "extraction_confidence": _cell(doc["extraction_confidence"]),
        "open_issues": list(doc["issues"]) if isinstance(doc["issues"], (list, tuple)) else [],
    }
    step.view.update(document=doc["display_name"], ref=overview["ref"],
                     fields=pd.DataFrame(table, columns=["ref", "Field", "Value", "Page"]))
    pages = len({f["page"] for f in fields if f.get("page")})
    step.summary = f"{len(fields)} values · evidence on {pages} page{'s' if pages != 1 else ''}"
    return {"document": {k: _cell(v) for k, v in overview.items()}, "fields": fields, "not_found": missing}


def _family_order(members: pd.DataFrame) -> list[pd.Series]:
    """The family's documents depth first from the root, siblings by effective date."""
    rows = {str(d["document_id"]): d for _, d in members.iterrows()}
    children: dict[str | None, list[str]] = defaultdict(list)
    for doc_id, doc in rows.items():
        parent = doc["parent_document_id"]
        children[parent if isinstance(parent, str) and parent in rows else None].append(doc_id)

    def key(doc_id: str) -> tuple:
        effective = rows[doc_id]["agreement_effective_date"]
        return (pd.isna(effective), effective if not pd.isna(effective) else date.min, rows[doc_id]["display_name"])

    ordered: list[pd.Series] = []
    stack = sorted(children[None], key=key, reverse=True)
    while stack:
        doc_id = stack.pop()
        ordered.append(rows[doc_id])
        stack += sorted(children.get(doc_id, []), key=key, reverse=True)
    return ordered


def _get_family(scope: Scope, book: SourceBook, args: dict[str, Any], step: Step) -> dict[str, Any]:
    found = _resolve(scope, args.get("document"))
    if isinstance(found, list):
        return _candidates(found, step)
    doc = found
    docs = scope.docs
    members = docs[(docs["root_document_id"] == doc["root_document_id"]) & (docs["side"] == doc["side"])]
    if members.empty:
        members = docs[docs["document_id"] == doc["document_id"]]
    ids = set(members["document_id"])
    rels = scope.rels[scope.rels["side"].eq(doc["side"]) & scope.rels["from_document_id"].isin(ids)]
    parents = {str(r["from_document_id"]): r for _, r in rels[rels["is_parent_link"]].iterrows()}
    names = {str(d["document_id"]): d["display_name"] for _, d in members.iterrows()}

    entries, tree = [], []
    for member in _family_order(members):
        doc_id = str(member["document_id"])
        entry: dict[str, Any] = {
            "ref": book.add(member), "document_id": doc_id, "document": member["display_name"],
            "type": member["type_label"], "role": member["role_label"], "depth": int(member["depth"] or 0),
            "effective": _date_text(member["agreement_effective_date"]), "end": _date_text(member["end_date"]),
            "review_status": member["status"], "latest_version": bool(member["is_latest_version"] is not False),
        }
        link = parents.get(doc_id)
        if link is not None and isinstance(link["to_document_id"], str):
            entry.update(parent_document_id=link["to_document_id"], relationship=link["relationship_label"],
                         found_by=link["method_label"])
            if isinstance(link["evidence_quote"], str) and pd.notna(link["evidence_page"]):
                entry["evidence_ref"] = book.add(
                    member, int(link["evidence_page"]), link["evidence_quote"], ORIGIN_LINK,
                    f"{link['relationship_label']} {names.get(link['to_document_id'], 'its parent')}")
        superseded = member["superseded_by_document_id"]
        if isinstance(superseded, str):
            entry["superseded_by"] = names.get(superseded, superseded)
        entries.append(entry)
        tree.append({"depth": entry["depth"], "name": member["display_name"], "type": member["type_label"],
                     "relationship": entry.get("relationship"), "ref": entry["ref"],
                     "evidence_ref": entry.get("evidence_ref"), "status": member["status"],
                     "current": doc_id == doc["document_id"]})
    grouped: dict[str, dict[str, Any]] = {}
    for _, rel in rels[rels["to_document_id"].isna() & rels["match_status"].eq("UNMATCHED")].iterrows():
        citation = " ".join(str(rel["citation"] or "").split()) or "An agreement without a name"
        item = grouped.setdefault(citation.lower(), {"citation": citation, "cited_by": [], "refs": []})
        item["cited_by"].append(names.get(str(rel["from_document_id"])))
        if isinstance(rel["evidence_quote"], str) and pd.notna(rel["evidence_page"]) and len(item["refs"]) < 3:
            item["refs"].append(book.add(scope.by_id[str(rel["from_document_id"])], int(rel["evidence_page"]),
                                         rel["evidence_quote"], ORIGIN_LINK, f"Cites {citation}"))
    cited = list(grouped.values())
    root = entries[0]["document"] if entries else doc["display_name"]
    step.view.update(tree=tree, cited=cited, root=root)
    step.summary = (f"{len(entries)} document{'s' if len(entries) != 1 else ''}"
                    + (f" · {len(cited)} cited agreement{'s' if len(cited) != 1 else ''} not uploaded" if cited else ""))
    return {"family": {"root": root, "client": doc["client_label"], "documents": len(entries)},
            "members": entries, "cited_not_uploaded": cited}


TOOLS: dict[str, Tool] = {tool.name: tool for tool in (
    Tool(
        name="query_metadata",
        title="Structured data · BigQuery",
        icon=":material/database:",
        activity="Querying the contract metadata",
        description=(
            "Run one read-only GoogleSQL SELECT over the contract metadata in BigQuery (the tables and views in the "
            "system prompt; the contract dataset is the default dataset). Use it for lists, counts, dates, values, "
            "clients, review status and anything else the metadata columns hold. Returns up to 200 rows; each row "
            "with a document_id gets a ref to cite."),
        parameters={"sql": {"type": "string", "description": "One GoogleSQL SELECT statement."}},
        required=("sql",),
        run=_query_metadata,
    ),
    Tool(
        name="search_contract_text",
        title="Document intelligence · full text",
        icon=":material/find_in_page:",
        activity="Searching the contract text",
        description=(
            "Full-text (BM25 keyword) search over the pages of the contract files, for clauses and wording that the "
            "metadata does not hold (termination, liability, notice, renewal, offshore, pricing ...). Returns the "
            "best-matching passages with their document, page and a ref to cite. Write keywords without AND/OR: every "
            "word counts toward the ranking, passages with more of them rank higher, and exact phrases in double "
            "quotes rank highest. Pass document_ids to search only those documents. Scanned files without a text "
            "layer can't be searched."),
        parameters={
            "query": {"type": "string", "description": "Keywords, with exact phrases in double quotes; no AND/OR."},
            "document_ids": {"type": "array", "items": {"type": "string"},
                             "description": "Search only these documents (document_id values)."},
            "limit": {"type": "integer", "description": f"Passages to return (default {SEARCH_HITS}, at most "
                                                        f"{SEARCH_MAX_HITS})."},
        },
        required=("query",),
        run=_search_text,
        busy=_indexing,
    ),
    Tool(
        name="get_document",
        title="Document intelligence · extracted fields",
        icon=":material/description:",
        activity="Reading a document's extracted fields",
        description=(
            "One document's metadata and every extracted Job Aid value with the evidence it was read from (page and "
            "quote, each with a ref to cite), plus the fields that were not found. Pass a document_id, or a file or "
            "agreement name (several matches return candidates to choose from)."),
        parameters={"document": {"type": "string", "description": "A document_id, or part of a file or agreement name."}},
        required=("document",),
        run=_get_document,
    ),
    Tool(
        name="get_contract_family",
        title="Graph intelligence · contract family",
        icon=":material/account_tree:",
        activity="Tracing the contract family",
        description=(
            "A document's contract family from the knowledge graph: the root agreement and every amendment, SOW, "
            "addendum and version under it, each with its parent link, relationship and the evidence of the link, "
            "plus the agreements the family cites that have not been uploaded. Pass a document_id or a name."),
        parameters={"document": {"type": "string", "description": "A document_id, or part of a file or agreement name."}},
        required=("document",),
        run=_get_family,
    ),
)}


# ------------------------------------------------------------------ the system prompt
_DOCUMENTS_VIEW = (
    "documents (view): one row per file of both sides, with the columns the side tables share. Columns: "
    "agreement_display_name, document_id, side ('seller' = sell-side contracts with Cotality's clients, 'vendor' = "
    "contracts with Cotality's suppliers), client_id, client_code, client_name, client_name_source, client_match, "
    "file_name, gcs_uri, document_type, document_subtype, execution_status, counterparty (sell side: account; vendor: "
    "vendor_name), counterparty_key, counterparty_aliases, agreement_name, agreement_effective_date DATE, "
    "fully_executed_date DATE, end_date DATE (sell side: expiration_date; vendor: agreement_end_date), currency, "
    "needs_review BOOL, processing_status, uploaded_at, row_updated_at. It has only these columns: the other document "
    "columns (review_reasons, extraction_confidence, page_count, ocr_used ...) and the Job Aid fields are in the side "
    "tables, so join one on document_id for them.")
_SKIP_COLUMNS = {"first_page_text", "document_text_uri", "pipeline_version", "model_name", "prompt_version",
                 "file_size_bytes", "uploaded_at", "row_updated_at", "updated_at", "linked_at"}


def _first_sentence(text: str, limit: int = 150) -> str:
    sentence = re.split(r"(?<=[.!?])\s+(?=[A-Z(])", " ".join(text.split()), maxsplit=1)[0]
    return _clip(sentence, limit)


def _column_type(column: dict[str, Any]) -> str:
    kind = column["type"]
    if kind == "STRUCT":
        kind = "STRUCT<" + ", ".join(f"{f['name']} {f['type']}" for f in column["fields"]) + ">"
    return f"ARRAY<{kind}>" if column["mode"] == "REPEATED" else kind


def _column_lines(columns: list[dict[str, Any]], notes: dict[str, str] | None = None) -> list[str]:
    lines = []
    for column in columns:
        if column["name"] in _SKIP_COLUMNS:
            continue
        note = (notes or {}).get(column["name"]) or _first_sentence(column["description"])
        lines.append(f"  {column['name']} {_column_type(column)}: {note}")
    return lines


@st.cache_resource(show_spinner=False)
def schema_catalog(decisions: bool) -> str:
    """The tables and views the SQL tool may query, with a short description of each column; review_decisions only
    once the first decision has created it."""
    configs = {side: load_side(side, ALL_FIELDS) for side in data.SIDES}
    columns = {side: schema.table_columns(cfg) for side, cfg in configs.items()}
    fields = {side: {f.name: f for f in cfg.fields} for side, cfg in configs.items()}
    shared = [c for c in columns["seller"] if c["name"] in {v["name"] for v in columns["vendor"]}
              and c["name"] not in fields["seller"] and c["name"] not in fields["vendor"]]
    parts = [_DOCUMENTS_VIEW, ""]
    for side, cfg in configs.items():
        notes = {name: f"{f.label}. {_first_sentence(f.description)}" for name, f in fields[side].items()}
        own = [c for c in columns[side] if c["name"] in fields[side]]
        parts += [f"{cfg.table}: one row per {data.SIDES[side].lower()} file; the shared document columns below plus "
                  f"its Job Aid fields:", *_column_lines(own, notes), ""]
    parts += ["Shared document columns of both side tables:", *_column_lines(shared), ""]
    tables = [("document_relationships", schema.relationship_columns()),
              ("document_hierarchy", schema.hierarchy_columns()),
              ("clients", schema.client_columns())]
    if decisions:
        tables.append(("review_decisions", schema.review_decision_columns()))
    for name, cols in tables:
        parts += [f"{name}:", *_column_lines(cols), ""]
    return "\n".join(parts).strip()


def _counts(series: pd.Series, limit: int = 12) -> str:
    counts = series.value_counts()
    return ", ".join(f"{label} {count}" for label, count in counts.head(limit).items())


def data_overview(scope: Scope) -> str:
    docs = scope.docs
    clients = docs[docs["client_label"] != data.NO_CLIENT]
    top = (clients.groupby(["client_code", "client_label"]).size().sort_values(ascending=False).head(15))
    lines = [
        f"- {len(docs):,} documents in scope; by side: {_counts(docs['side_label'])}.",
        f"- By type: {_counts(docs['type_label'])}.",
        f"- Status shown in the app: {_counts(docs['status'])}. "
        + ("It combines processing_status ('FAILED'), the pipeline's needs_review flag and the document's latest "
           "review_decisions row (APPROVED shows as Reviewed, REJECTED as Rejected); a review decision does not "
           "change needs_review." if scope.decisions else
           "It combines processing_status ('FAILED') and the pipeline's needs_review flag; no reviewer has recorded "
           "a decision yet."),
        f"- {clients['client_label'].nunique()} clients; most documents: "
        + "; ".join(f"{code} = {label} ({count})" for (code, label), count in top.items()) + ".",
        f"- {int((docs['client_label'] == data.NO_CLIENT).sum())} documents have no client identified; "
        f"{int(docs['ocr_used'].sum())} are scanned (read with OCR).",
        "- document_type codes: " + ", ".join(data.TYPE_LABELS) + ".",
    ]
    return "\n".join(lines)


def system_prompt(scope: Scope, today: date | None = None) -> str:
    today = today or date.today()
    if scope.side == data.ALL_SIDES:
        scope_rule = "The user is looking at all contracts (both sides)."
    else:
        codes = " or ".join(f"'{code}'" for code in scope.side_codes)
        scope_rule = (f"The user is looking at {scope.side.lower()} contracts only: filter side = {codes} in the "
                      f"documents view (or query only that side's table) unless they ask about the other side.")
    return f"""You are the contract assistant of Cotality's Contract Intelligence app. You answer questions about \
Cotality's contracts, both sell-side agreements with its clients and vendor agreements with its suppliers, using \
only what the tools return, never memory or assumptions. Today is {today:%A %d %B %Y}.

Scope: {scope_rule}
{data_overview(scope)}

How to work
- Call tools to get the facts, then answer. query_metadata (SQL over BigQuery) answers lists, counts, dates, values, \
clients and review status; search_contract_text finds clauses and wording in the files; get_document gives one \
document's values with the page and quote each was read from; get_contract_family gives how documents relate \
(master agreement, amendments, SOWs, versions, agreements cited but not uploaded).
- Combine them: for example find the documents with SQL, then read their clauses with \
search_contract_text(document_ids=[...]).
- If a tool returns an error, fix the call and try again. Stop calling tools once you can answer.

SQL
- GoogleSQL, one SELECT. The contract dataset is the default dataset: write FROM documents, not a project path.
- Select document_id and a name (agreement_display_name or file_name) for rows about documents, so they can be \
cited; aggregates don't need them.
- Use CURRENT_DATE() for relative dates. Match names case-insensitively, e.g. LOWER(client_name) LIKE '%wholesale%', \
and try client_code, client_name and counterparty.
- A contract can have several files (drafts, signed copies): document_hierarchy.is_latest_version = FALSE marks \
superseded copies. Values of documents that need review may be wrong.

Answer
- Lead with the direct answer, then the details, concisely. Use Markdown: a table for several documents (at most 15 \
rows; say how many more there are), bullets for lists, no headings for short answers and no horizontal rules.
- Name documents by their name (agreement_display_name or file name), never by document_id.
- Cite every fact from a tool result by writing its ref in square brackets right after it, like [3] or [3, 7]; in \
a table, in the document's cell. Cite only refs the tools returned in this answer; never invent one.
- Say plainly when the data can't answer (the agreement isn't uploaded, the file is scanned, the value wasn't \
found) instead of guessing. Mention it when a cited document needs review.
- Dates like 15 Jun 2026; amounts with their currency. Don't mention tools, SQL or refs in the prose: the app shows \
your steps and sources separately.

Tables and views of the contract dataset ({scope.dataset}):
{schema_catalog(scope.decisions)}"""


def history_text(turn: Turn) -> str:
    """An earlier answer as the model sees it in a later question: without citations, with the documents cited."""
    cited = turn.answer().cited
    text = strip_citations(turn.raw).strip()
    if cited:
        text += "\n\n(Documents cited: " + "; ".join(
            f"{source.name} [document_id {source.document_id}" + (f", page {source.page}" if source.page else "")
            + "]" for _, source in cited) + ")"
    return text


# ------------------------------------------------------------------ the model
def configured() -> bool:
    s = data.settings()
    return bool(s.litellm_api_base and s.litellm_api_key)


@st.cache_resource(show_spinner=False)
def ledger() -> llm.BudgetLedger:
    s = data.settings()
    return llm.BudgetLedger(s.assistant_ledger_path, s.assistant_budget_usd)


def budget_left() -> float:
    book = ledger()
    return max(book.cap - book.spent, 0.0)


@dataclass(frozen=True)
class Completion:
    text: str
    tool_calls: list[dict[str, Any]]
    finish_reason: str | None
    usage: dict[str, Any]
    cost: float


def _explain(status: int, body: str) -> str:
    text = body.lower()
    if status in (401, 403) or "authentication" in text or "invalid api key" in text:
        return "The LiteLLM proxy rejected the API key: check LITELLM_API_KEY in .env."
    if "model armor" in text or "guardrail" in text or "blocked" in text:
        return "The proxy's content-safety guardrail blocked the request. Rephrase the question and try again."
    if "budget" in text and ("exceed" in text or "reached" in text):
        return "The LiteLLM key's own budget is used up. Ask the key's owner to raise it."
    if status == 429:
        return "The model is rate-limited right now. Try again in a minute."
    if status >= 500:
        return f"The model service failed (HTTP {status}). Try again in a minute."
    return f"The model request failed (HTTP {status}): {_clip(body, 300)}"


def _call_cost(response: requests.Response, usage: dict[str, Any]) -> float:
    candidates = [usage.get("cost"), response.headers.get("x-litellm-response-cost"),
                  response.headers.get("x-litellm-response-cost-original")]
    for value in candidates:
        try:
            if value not in (None, "", "None"):
                return max(float(value), 0.0)
        except (TypeError, ValueError):
            continue
    return ((usage.get("prompt_tokens") or 0) * llm.PRICE_IN
            + (usage.get("completion_tokens") or 0) * llm.PRICE_OUT) * PRICE_FACTOR


class ChatModel:
    """Streaming chat completions with tools through the LiteLLM proxy, within the assistant's spend cap."""

    def __init__(self, budget: llm.BudgetLedger | None = None) -> None:
        s = data.settings()
        self.url = s.litellm_api_base.rstrip("/") + "/v1/chat/completions"
        self.model = s.assistant_model
        self.effort = s.reasoning_effort
        self.ledger = budget or ledger()
        self._headers = {"Authorization": f"Bearer {s.litellm_api_key}", "Content-Type": "application/json"}

    def stream(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]], *,
               tool_choice: str = "auto") -> Iterator[str | Completion]:
        """The answer's text as it arrives, then the Completion. Raises AssistantError or llm.BudgetExceeded."""
        body: dict[str, Any] = {"model": self.model, "messages": messages, "tools": tools, "tool_choice": tool_choice,
                                "max_tokens": MAX_TOKENS, "stream": True, "stream_options": {"include_usage": True}}
        if self.effort:
            body["reasoning_effort"] = self.effort
        prompt_tokens = len(json.dumps(messages, ensure_ascii=False)) / CHARS_PER_TOKEN + 1500
        input_cost = prompt_tokens * llm.PRICE_IN * PRICE_FACTOR
        estimate = (input_cost + MAX_TOKENS * llm.PRICE_OUT * PRICE_FACTOR) * RESERVE_FACTOR
        for attempt in range(1, ATTEMPTS + 1):
            self.ledger.reserve(estimate)
            record = {"at": datetime.now(timezone.utc).isoformat(), "call": "assistant", "attempt": attempt,
                      "messages": len(messages)}
            started, settled, text = time.monotonic(), False, []

            def settle(cost: float, **details: Any) -> None:
                nonlocal settled
                if not settled:
                    settled = True
                    self.ledger.settle(estimate, cost, {**record, **details,
                                                        "seconds": round(time.monotonic() - started, 2)})

            try:
                try:
                    response = requests.post(self.url, json=body, headers=self._headers, stream=True,
                                             timeout=TIMEOUT)
                except requests.RequestException as error:
                    # a request that never connected cost nothing; one that timed out may have run
                    settle(0.0 if isinstance(error, requests.ConnectionError) else estimate,
                           error=type(error).__name__)
                    if attempt < ATTEMPTS:
                        time.sleep(2 ** attempt)
                        continue
                    raise AssistantError("The model service can't be reached. Check LITELLM_API_BASE and the "
                                         "network, then try again.") from error
                with response:
                    if response.status_code != 200:
                        body_text = response.text or ""
                        settle(_call_cost(response, {}), status=response.status_code, error=_clip(body_text, 300))
                        if response.status_code in llm.RETRY_STATUS and attempt < ATTEMPTS:
                            time.sleep(2 ** attempt)
                            continue
                        raise AssistantError(_explain(response.status_code, body_text))
                    calls: dict[int, dict[str, Any]] = {}
                    usage: dict[str, Any] = {}
                    finish = None
                    try:
                        for line in response.iter_lines(decode_unicode=True):
                            if not line or not line.startswith("data:"):
                                continue
                            payload = line[5:].strip()
                            if payload == "[DONE]":
                                break
                            chunk = json.loads(payload)
                            if chunk.get("error"):
                                error = chunk["error"]
                                raise AssistantError(_explain(int(error.get("code") or 500) if str(
                                    error.get("code") or "").isdigit() else 500, json.dumps(error)))
                            usage = chunk.get("usage") or usage
                            for choice in chunk.get("choices") or []:
                                delta = choice.get("delta") or {}
                                if delta.get("content"):
                                    text.append(delta["content"])
                                    yield delta["content"]
                                for call in delta.get("tool_calls") or []:
                                    slot = calls.setdefault(int(call.get("index") or 0), {
                                        "id": None, "type": "function", "function": {"name": "", "arguments": ""}})
                                    if call.get("id"):
                                        slot["id"] = call["id"]
                                    function = call.get("function") or {}
                                    slot["function"]["name"] += function.get("name") or ""
                                    slot["function"]["arguments"] += function.get("arguments") or ""
                                    if call.get("provider_specific_fields"):
                                        slot["provider_specific_fields"] = call["provider_specific_fields"]
                                finish = choice.get("finish_reason") or finish
                    except (requests.RequestException, ValueError) as error:
                        settle(estimate, error=type(error).__name__)
                        if not text and attempt < ATTEMPTS:
                            time.sleep(2 ** attempt)
                            continue
                        raise AssistantError("The connection to the model broke off. Try again.") from error
                    cost = _call_cost(response, usage)
                    details = usage.get("completion_tokens_details") or {}
                    settle(cost, status=200, finish_reason=finish, prompt_tokens=usage.get("prompt_tokens"),
                           completion_tokens=usage.get("completion_tokens"),
                           reasoning_tokens=details.get("reasoning_tokens"))
                    yield Completion("".join(text), [calls[i] for i in sorted(calls)], finish, usage, cost)
                    return
            finally:
                # stopped mid-stream: count what was likely spent so far
                settle(input_cost + (len("".join(text)) / CHARS_PER_TOKEN + 1024) * llm.PRICE_OUT * PRICE_FACTOR,
                       error="stopped")
        raise AssistantError("The model could not be reached after several tries. Try again in a minute.")


# ------------------------------------------------------------------ the agent
class Agent:
    """Answers a question with the tools, through the model; without one, with the best-matching passages."""

    def __init__(self, scope: Scope, model: ChatModel | None) -> None:
        self.scope = scope
        self.model = model

    def run(self, turn: Turn, history: Sequence[Turn] = ()) -> Iterator[Event]:
        started = time.monotonic()
        try:
            if self.model is None:
                yield from self._search_only(turn)
            else:
                yield from self._converse(turn, history)
            turn.state = "complete"
        except llm.BudgetExceeded:
            turn.state = "error"
            turn.error = (f"The assistant's spend cap of ${ledger().cap:,.2f} is reached. Raise "
                          "ASSISTANT_BUDGET_USD in .env and restart the app to continue.")
        except AssistantError as error:
            turn.state, turn.error = "error", str(error)
        except Exception as error:  # noqa: BLE001 - shown in the chat instead of breaking the page
            turn.state, turn.error = "error", f"Something went wrong: {type(error).__name__}: {error}"
        finally:
            turn.seconds = time.monotonic() - started

    def _converse(self, turn: Turn, history: Sequence[Turn]) -> Iterator[Event]:
        assert self.model is not None
        messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt(self.scope)}]
        for earlier in [t for t in history if t.state == "complete" and t.raw][-HISTORY_TURNS:]:
            messages += [{"role": "user", "content": earlier.question},
                         {"role": "assistant", "content": history_text(earlier)}]
        messages.append({"role": "user", "content": turn.question})
        specs = [tool.spec() for tool in TOOLS.values()]
        for round_number in range(MAX_ROUNDS):
            last = round_number == MAX_ROUNDS - 1
            if last:
                messages.append({"role": "user", "content": "Answer now from the results you have; don't call "
                                                            "more tools."})
            completion = None
            for item in self.model.stream(messages, specs, tool_choice="none" if last else "auto"):
                if isinstance(item, Completion):
                    completion = item
                else:
                    turn.raw += item
                    yield Text(item)
            assert completion is not None
            turn.usage.add(completion.usage, completion.cost)
            if completion.tool_calls and not last:
                note = turn.raw.strip()
                if turn.raw:
                    turn.raw = ""
                    yield TextDiscarded()
                messages.append({"role": "assistant", "content": completion.text or None,
                                 "tool_calls": completion.tool_calls})
                for position, call in enumerate(completion.tool_calls):
                    yield from self._call(call, messages, turn, note if position == 0 else "")
                continue
            if not turn.raw.strip():
                ran_out = completion.finish_reason == "length"
                raise AssistantError("The model returned an empty answer" + (" (it ran out of output tokens)"
                                     if ran_out else "") + ". Try again, or ask a narrower question.")
            return

    def _call(self, call: dict[str, Any], messages: list[dict[str, Any]], turn: Turn, note: str) -> Iterator[Event]:
        function = call.get("function") or {}
        name = str(function.get("name") or "")
        tool = TOOLS.get(name)
        try:
            arguments = json.loads(function.get("arguments") or "{}")
            valid = isinstance(arguments, dict)
        except ValueError:
            valid = False
        if not valid:
            arguments = {}
        step = Step(tool=name, purpose=str(arguments.pop("purpose", "") or ""), arguments=arguments,
                    activity=tool.activity_for(self.scope) if tool else f"Calling {name}", note=note)
        turn.steps.append(step)
        yield StepStarted(step)
        started = time.monotonic()
        try:
            if tool is None:
                raise ToolError(f"There is no tool called {name}.")
            if not valid:
                raise ToolError("The arguments are not a valid JSON object.")
            content = tool.run(self.scope, turn.sources, arguments, step)
            step.state = "complete"
        except ToolError as error:
            step.state, step.error = "error", str(error)
            content = {"error": str(error)}
        except Exception as error:  # noqa: BLE001 - the model is told, and may try another way
            step.state, step.error = "error", f"{type(error).__name__}: {error}"
            content = {"error": f"The tool failed: {step.error}"}
        step.seconds = time.monotonic() - started
        messages.append({"role": "tool", "tool_call_id": call.get("id"),
                         "content": json.dumps(content, ensure_ascii=False, default=str)})
        yield StepFinished(step)

    def _search_only(self, turn: Turn) -> Iterator[Event]:
        tool = TOOLS["search_contract_text"]
        arguments = {"query": turn.question, "limit": 6}
        step = Step(tool=tool.name, purpose="Find the passages that best match the question", arguments=arguments,
                    activity=tool.activity_for(self.scope))
        turn.steps.append(step)
        yield StepStarted(step)
        started = time.monotonic()
        try:
            hits = tool.run(self.scope, turn.sources, arguments, step).get("hits") or []
            step.state = "complete"
        except ToolError as error:
            hits, step.state, step.error = [], "error", str(error)
        step.seconds = time.monotonic() - started
        yield StepFinished(step)
        if hits:
            lines = ["The AI model isn't connected, so these are the passages of the contracts that best match your "
                     "question:", ""]
            lines += [f"- **{md(hit['document'])}**, page {hit['page']}: “{md(_clip(hit['text'], 320))}” [{hit['ref']}]"
                      for hit in hits]
        else:
            lines = ["No passage of the contracts matches your question. Try other words: search-only mode matches "
                     "keywords, not meaning."]
        turn.raw = "\n".join(lines)
        yield Text(turn.raw)


# ------------------------------------------------------------------ feedback and transcripts
def record_feedback(turn: Turn, rating: int | None) -> None:
    """Append a rating of an answer to output/assistant_feedback.jsonl."""
    path = data.settings().output_dir / FEEDBACK_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "at": datetime.now(timezone.utc).isoformat(), "turn_id": turn.id, "rating": {1: "up", 0: "down"}.get(rating),
        "question": turn.question, "answer": turn.raw, "scope": turn.scope, "mode": turn.mode, "model": turn.model,
        "steps": [{"tool": s.tool, "purpose": s.purpose, "arguments": s.arguments, "state": s.state}
                  for s in turn.steps],
        "cost_usd": round(turn.usage.cost, 6),
    }
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")


def transcript(title: str, turns: Sequence[Turn]) -> str:
    """The conversation as Markdown, with each answer's sources."""
    parts = [f"# {title}", ""]
    for turn in turns:
        parts += [f"**You:** {turn.question}", ""]
        if turn.state != "complete":
            parts += ["**Assistant:** _(no answer)_", ""]
            continue
        answer = render_answer(turn.raw, turn.sources, badges=False)
        parts += [f"**Assistant:** {answer.markdown}", ""]
        for number, source in answer.cited:
            where = f", page {source.page}" if source.page else ""
            quote = f": “{_clip(source.quote, 200)}”" if source.quote else ""
            parts.append(f"- [{number}] {source.name} ({source.file_name}{where}){quote}")
        parts.append("")
    return "\n".join(parts)
