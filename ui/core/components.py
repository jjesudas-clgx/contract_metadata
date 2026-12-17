"""Page building blocks: headers, card headers, guarded data loading, the time zone, the contract-side filter, links
between pages and small text helpers."""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import streamlit as st
from streamlit.delta_generator import DeltaGenerator

from core import data, graph, review

SIDE_KEY = "side"
DASHBOARD_PAGE = "app_pages/operations_dashboard.py"
GRAPH_PAGE = "app_pages/knowledge_graph.py"
DOCUMENTS_PAGE = "app_pages/document_repository.py"
REVIEW_PAGE = "app_pages/human_review.py"
ASSISTANT_PAGE = "app_pages/ai_assistant.py"
VERSIONS_PAGE = "app_pages/version_changes.py"
VERSIONS_PARAM = "document"  # the Version changes page's query parameter: a version's doc_option
_PAGE_SIDEBAR = "_page_sidebar"
_DATA_SOURCE = "_data_source"
_MARKDOWN = re.compile(r"([\\`*_{}\[\]<>#+\-.!|~$])")


def md(value: Any) -> str:
    """Text shown literally where Streamlit renders Markdown (file names such as 'UWM_Addendum_1.pdf')."""
    return _MARKDOWN.sub(r"\\\1", str(value))


def date_text(value: Any) -> str | None:
    return value.strftime("%d %b %Y") if hasattr(value, "strftime") and pd.notna(value) else None


def facts(rows: dict[str, Any]) -> None:
    """Labelled values as a two-column table, skipping empty values."""
    shown = {label: value for label, value in rows.items()
             if not (value is None or value == "" or (pd.api.types.is_scalar(value) and pd.isna(value)))}
    table = pd.DataFrame({"value": [md(v) for v in shown.values()]}, index=list(shown))
    st.table(table, border="horizontal", hide_header=True)


def bullet_list(items: list[str]) -> None:
    st.markdown("\n".join(f"- {md(item)}" for item in items))


def highlight_text(text: str, quote: str | None) -> str:
    """The text as Markdown, with the quote's first occurrence highlighted."""
    def block(part: str) -> str:
        return md(part).replace("\n", "  \n")

    found = None
    if quote and quote.strip():
        found = re.search(r"\s+".join(re.escape(word) for word in quote.split()), text, re.IGNORECASE)
    if not found:
        return block(text)
    marked = md(" ".join(found.group().split()))
    return f"{block(text[:found.start()])}:green-background[{marked}]{block(text[found.end():])}"


def page_header(title: str, icon: str, caption: str) -> DeltaGenerator:
    """The page title and caption; returns a right-aligned container for page actions."""
    with st.container(horizontal=True, vertical_alignment="center"):
        with st.container(gap=None):
            st.title(title, icon=icon, anchor=False)
            st.caption(caption)
        actions = st.container(
            horizontal=True, horizontal_alignment="right", vertical_alignment="center", width="content")
    return actions


def card_header(title: str, caption: str | None = None, *, help: str | None = None) -> DeltaGenerator:
    """A card's bold title and caption; returns a right-aligned container for the card's controls."""
    with st.container(horizontal=True, vertical_alignment="center", gap="small"):
        with st.container(gap=None):
            st.markdown(f"**{title}**", help=help)
            if caption:
                st.caption(caption)
        controls = st.container(
            horizontal=True, horizontal_alignment="right", vertical_alignment="center", width="content")
    return controls


def load() -> data.Dataset:
    """The cached dataset. When BigQuery can't be read, explain how to fix the access and stop the page."""
    try:
        with st.spinner("Loading contract data from BigQuery…", show_time=True):
            return data.load_dataset()
    except Exception as error:  # noqa: BLE001 - any failure leaves the page without data
        st.error(
            "Sign in with `gcloud auth application-default login`, check that the account can read the "
            "`contract_metadata` dataset, then select **Refresh data** in the sidebar.",
            title="The contract data could not be loaded from BigQuery",
            icon=":material/cloud_off:",
        )
        with st.expander("Error details", icon=":material/bug_report:"):
            st.code(f"{type(error).__name__}: {error}", language=None, wrap_lines=True)
        st.stop()


def display_tz() -> str:
    """The browser's time zone, or UTC when it is unknown."""
    name = st.context.timezone
    if name:
        try:
            ZoneInfo(name)
            return name
        except (KeyError, ValueError):  # ZoneInfoNotFoundError is a KeyError
            pass
    return "UTC"


def tz_label(tz: str) -> str:
    """A short name for a time zone, such as IST, or its IANA name when it has no abbreviation."""
    abbreviation = datetime.now(ZoneInfo(tz)).tzname() or ""
    return abbreviation if abbreviation.isalpha() else tz


def current_side() -> str:
    """The contract side chosen in the sidebar."""
    side = st.session_state.get(SIDE_KEY)
    return side if side in data.SIDE_OPTIONS else data.ALL_SIDES


def side_docs(dataset: data.Dataset) -> pd.DataFrame:
    return data.filter_side(dataset.docs, current_side())


def link_params(side: str | None = None, **params: str) -> dict[str, str]:
    """Query parameters of a link to another page. The link keeps the contract side chosen in the sidebar, unless the
    document it opens is on the other side (``side`` is its side code), when it shows all contracts."""
    current = current_side()
    if current != data.ALL_SIDES and (side is None or data.SIDES.get(side) == current):
        params[SIDE_KEY] = current
    return params


def open_review(doc: pd.Series | dict[str, Any]) -> None:
    """Open a document in Human review: in the queue awaiting review when it is waiting there, else in all documents."""
    st.switch_page(REVIEW_PAGE, query_params=link_params(
        str(doc["side"]), queue=review.QUEUE_AWAITING, doc=str(doc["doc_option"])))


def open_family(doc: pd.Series | dict[str, Any]) -> None:
    """Open a document's contract family on the Contract relationships page."""
    st.switch_page(GRAPH_PAGE, query_params=link_params(
        str(doc["side"]), focus=graph.FOCUS_DOCUMENT, document=str(doc["doc_option"])))


def open_versions(doc: pd.Series | dict[str, Any]) -> None:
    """Open the Version changes page on a document's versions: from this copy to the latest, or from the first
    version to this one when it is the latest."""
    params = link_params(str(doc["side"]), **{VERSIONS_PARAM: str(doc["doc_option"])})
    st.switch_page(VERSIONS_PAGE, query_params=params)


def open_queue(name: str) -> None:
    """Open a review queue (a dashboard exception category) in Human review, at its first document."""
    st.switch_page(REVIEW_PAGE, query_params=link_params(queue=name))


def scope_text(docs: pd.DataFrame) -> str:
    side = current_side()
    kind = "All contracts" if side == data.ALL_SIDES else f"{side} contracts"
    return f"{kind} · {len(docs):,} document{'s' if len(docs) != 1 else ''}"


def local_time(value: datetime | pd.Timestamp | None, tz: str, fmt: str = "%d %b %Y, %H:%M") -> str:
    if value is None or pd.isna(value):
        return "—"
    stamp = pd.Timestamp(value)
    if stamp.tzinfo is None:
        stamp = stamp.tz_localize("UTC")
    return stamp.tz_convert(tz).strftime(fmt)


def reserve_page_sidebar() -> None:
    """Reserve the sidebar area for the page's own items, above the app's footer (call within ``st.sidebar``)."""
    st.session_state[_PAGE_SIDEBAR] = st.container()


def page_sidebar() -> DeltaGenerator:
    """The sidebar area for the page's own items, or the sidebar itself when the page runs on its own."""
    area = st.session_state.get(_PAGE_SIDEBAR)
    return area if area is not None else st.sidebar


def data_status(slot: DeltaGenerator, tz: str, dataset: data.Dataset | None = None) -> None:
    """Where the data comes from and when it was read, for the sidebar. Without a dataset it shows the last one the
    session read, so the footer stays in place while a page loads."""
    if dataset is not None:
        st.session_state[_DATA_SOURCE] = (dataset.source, dataset.loaded_at)
    known = st.session_state.get(_DATA_SOURCE)
    if known is None:
        return
    source, loaded_at = known
    project, _, name = source.rpartition(".")
    slot.caption(
        f":material/database: BigQuery · **{md(name)}**  \n"
        f":material/schedule: Loaded {local_time(loaded_at, tz, '%d %b, %H:%M')} {tz_label(tz)} · "
        f"refreshes every {data.CACHE_MINUTES} min",
        help=f"Dataset `{source}`" if project else None,
    )
