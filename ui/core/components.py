"""Page building blocks: headers, card headers, guarded data loading, the time zone and the contract-side filter."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import streamlit as st
from streamlit.delta_generator import DeltaGenerator

from core import data

SIDE_KEY = "side"
_MARKDOWN = re.compile(r"([\\`*_{}\[\]<>#+\-.!|~$])")


def md(value: Any) -> str:
    """Text shown literally where Streamlit renders Markdown (file names such as 'UWM_Addendum_1.pdf')."""
    return _MARKDOWN.sub(r"\\\1", str(value))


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


def data_status(dataset: data.Dataset, tz: str) -> None:
    """Where the data comes from and when it was read, for the sidebar."""
    project, _, name = dataset.source.rpartition(".")
    st.caption(
        f":material/database: BigQuery · **{md(name)}**  \n"
        f":material/schedule: Loaded {local_time(dataset.loaded_at, tz, '%d %b, %H:%M')} {tz_label(tz)} · "
        f"refreshes every {data.CACHE_MINUTES} min",
        help=f"Dataset `{dataset.source}`" if project else None,
    )


@dataclass(frozen=True)
class Capability:
    icon: str
    title: str
    description: str


def planned_module(summary: str, capabilities: list[Capability]) -> None:
    """The body of a module that is designed but not built yet: what it will do."""
    st.info(summary, title="Next on the roadmap", icon=":material/rocket_launch:")
    st.subheader("Planned capabilities", anchor=False)
    with st.grid(3, gap="small", border=True):
        for capability in capabilities:
            with st.container(gap=None):
                st.markdown(f"{capability.icon} **{capability.title}**")
                st.caption(capability.description)
