"""Document repository: every contract file with its extracted metadata, version and links, and the uploads that are
waiting for the pipeline. Selecting a document lists every Job Aid field extracted from it, with where each value was
found, the model's confidence and the quote."""
from __future__ import annotations

import hashlib
from dataclasses import replace
from datetime import date
from pathlib import PurePosixPath
from typing import Any

import pandas as pd
import streamlit as st

from core import charts, components, data, documents, review
from core.components import card_header, date_text, facts, md
from contract_pipeline.parse import IMAGE_KINDS  # noqa: E402 - core.data puts the project root on sys.path
from contract_pipeline.pipeline import SUFFIXES  # noqa: E402

ROW = [0.76, 0.24]
# Column widths in pixels that fit the table card without scrolling sideways on a 1600 px wide window
WIDTHS = {"document": 170, "type": 100, "side": 72, "client": 100, "date": 84, "version": 60, "confidence": 86,
          "status": 100, "linked": 56}
TABLE_HEIGHT = 702
PREVIEW_HEIGHT = 530
READER_HEIGHT = 680
PREVIEW_SCALE = 0.6
PREVIEW_WIDTH = 210
MAX_LINKS = 6
DATE_FIELDS = {"Effective date": "agreement_effective_date", "Uploaded": "uploaded_at"}
DATE_BOUNDS = (date(1970, 1, 1), date(2099, 12, 31))
STATUSES = [*data.STATUS_ORDER, data.STATUS_QUEUED]
STATUS_BADGES: dict[str, Any] = {**charts.STATUS_COLORS, data.STATUS_QUEUED: "violet"}
SIDE_CODES = {label: code for code, label in data.SIDES.items()}
UPLOAD_TYPES = sorted(suffix.lstrip(".") for suffix in SUFFIXES)
FILTER_DEFAULTS: dict[str, Any] = {
    "repo_search": "",
    "repo_types": [],
    "repo_statuses": [],
    "repo_clients": [],
    "repo_date_field": next(iter(DATE_FIELDS)),
    "repo_dates": (),
    "repo_execution": [],
    "repo_roles": [],
    "repo_latest": False,
    "repo_scanned": False,
}
MORE_FILTERS = ["repo_execution", "repo_roles", "repo_latest", "repo_scanned"]
TABLE_KEY = "repo_table"
SELECTED_KEY = "repo_selected"
SIGNATURE_KEY = "repo_signature"
READER_PAGE = "repo_reader_page"
UPLOAD_NONCE = "repo_upload_nonce"
UPLOAD_RESULT = "repo_upload_result"
QUEUE_COLUMNS = ["side", "file_name", "uri", "size", "uploaded_at"]
METADATA_LOADING_HEIGHT = 620
LINE_ITEMS_HEIGHT = 320
QUOTE_CHARS = 200
PARENT_CHARS = 60
SHOW_ALL, SHOW_FOUND, SHOW_MISSING = "All fields", "With a value", "Without a value"
NUMBER_TYPES = ("number", "integer")
NOT_EXTRACTED = "NOT_EXTRACTED"  # outside the field set the document was read with
# Where a value came from (field_provenance.source); DOCUMENT and INHERITED also name the page and the document
SOURCE_TEXT = {
    "MANUAL": ":blue[:material/person:] Set by a reviewer",
    "DEFAULT": "Default value: not stated in the file",
    "CLASSIFICATION": "Follows the document type",
}
EMPTY_TEXT = {"NOT_APPLICABLE": "Not applicable to this document type", NOT_EXTRACTED: "Not extracted"}
SOURCE_LABELS = {"DOCUMENT": "This document", "INHERITED": "Parent agreement", "MANUAL": "Reviewer",
                 "DEFAULT": "Default", "CLASSIFICATION": "Document type", "NOT_FOUND": "Not found",
                 "NOT_APPLICABLE": "Not applicable", NOT_EXTRACTED: "Not extracted"}
SUBFIELD_LABELS = {"acv": "ACV", "tcv": "TCV", "bu_code": "BU code", "product_or_service": "Product or service",
                   "period_label": "Period", "unit_of_measure": "Unit", "billing_frequency": "Billing"}


def plural(count: int, word: str) -> str:
    return f"{count:,} {word}{'' if count == 1 else 's'}"


# ------------------------------------------------------------------ callbacks
def reset_filters() -> None:
    for key, value in FILTER_DEFAULTS.items():
        st.session_state[key] = value


def set_reader_page(page: int) -> None:
    st.session_state[READER_PAGE] = page


def is_set(key: str) -> bool:
    value = st.session_state.get(key, FILTER_DEFAULTS[key])
    if key == "repo_date_field":
        return False
    return bool(value.strip()) if isinstance(value, str) else bool(value)


# ------------------------------------------------------------------ data
def bucket_queue(target: documents.Bucket | None, all_docs: pd.DataFrame) -> tuple[pd.DataFrame, str | None]:
    """Files in the contracts bucket that the pipeline has not processed yet, on the chosen side, and the error when
    the bucket can't be listed."""
    empty = pd.DataFrame({column: pd.Series(dtype=object) for column in QUEUE_COLUMNS})
    empty["uploaded_at"] = pd.to_datetime(empty["uploaded_at"], utc=True)
    if target is None:
        return empty, None
    try:
        files = documents.queued(documents.bucket_files(target), all_docs)
    except Exception as error:  # noqa: BLE001 - missing access or a network failure leaves the queue unknown
        return empty, f"{type(error).__name__}: {error}"
    side = components.current_side()
    if side != data.ALL_SIDES:
        files = files[files["side"].map(data.SIDES) == side]
    return files.reset_index(drop=True), None


def day_values(frame: pd.DataFrame, column: str, tz: str) -> pd.Series:
    """A date column as local calendar days."""
    if column == "uploaded_at":
        return pd.to_datetime(frame[column], utc=True).dt.tz_convert(tz).dt.tz_localize(None).dt.normalize()
    return pd.to_datetime(frame[column], errors="coerce").dt.normalize()


def in_range(days: pd.Series, dates: tuple[date, ...]) -> pd.Series:
    if not dates:
        return pd.Series(True, index=days.index)
    return days.between(pd.Timestamp(dates[0]), pd.Timestamp(dates[-1]))


def apply_filters(docs: pd.DataFrame, f: dict[str, Any], tz: str) -> pd.DataFrame:
    mask = data.search_documents(docs, f["search"])
    for key, column in (("types", "type_label"), ("statuses", "status"), ("clients", "client_label"),
                        ("execution", "execution_label"), ("roles", "role_label")):
        if f[key]:
            mask &= docs[column].isin(f[key])
    if f["latest"]:
        mask &= docs["is_latest_version"]
    if f["scanned"]:
        mask &= docs["ocr_used"]
    if f["dates"]:
        mask &= in_range(day_values(docs, DATE_FIELDS[f["date_field"]], tz), f["dates"])
    return docs[mask]


def filter_queue(queued: pd.DataFrame, f: dict[str, Any], tz: str) -> pd.DataFrame:
    """Queued files match only the filters they can be judged on: the search on their file name, the Queued status
    and the upload date. Filters on extracted metadata hide them."""
    if queued.empty:
        return queued
    hidden = any(f[key] for key in ("types", "clients", "execution", "roles", "scanned"))
    hidden |= bool(f["statuses"]) and data.STATUS_QUEUED not in f["statuses"]
    hidden |= bool(f["dates"]) and DATE_FIELDS[f["date_field"]] != "uploaded_at"
    if hidden:
        return queued.iloc[0:0]
    names = queued["file_name"].str.lower()
    mask = pd.Series(True, index=queued.index)
    for word in f["search"].lower().split():
        mask &= names.str.contains(word, regex=False)
    if f["dates"]:
        mask &= in_range(day_values(queued, "uploaded_at", tz), f["dates"])
    return queued[mask]


def version_text(version: Any, versions: Any) -> str:
    if pd.isna(version) or pd.isna(versions):
        return "v1"
    return f"v{int(version)}" if int(versions) <= 1 else f"v{int(version)} of {int(versions)}"


def table_rows(view: pd.DataFrame, queued: pd.DataFrame, chains: pd.DataFrame, linked: pd.Series, date_field: str,
               tz: str) -> tuple[pd.DataFrame, list[str]]:
    """The table's rows, newest upload first with the queued files on top, and each row's key: the document id, or
    the gs:// URI of a queued file. The date column holds the date the Date filter is set to."""
    uploaded = DATE_FIELDS[date_field] == "uploaded_at"

    def dates(frame: pd.DataFrame) -> Any:
        if uploaded:
            return pd.to_datetime(frame["uploaded_at"], utc=True).dt.tz_convert(tz).reset_index(drop=True)
        if "agreement_effective_date" not in frame:
            return pd.NaT
        return pd.to_datetime(frame["agreement_effective_date"], errors="coerce").to_numpy()

    view = view.sort_values(["uploaded_at", "display_name"], ascending=[False, True])
    chain = chains.reindex(view["document_id"])
    docs = pd.DataFrame({
        "document": view["display_name"].to_numpy(),
        "type": [[label] for label in view["type_label"]],
        "side": [[label] for label in view["side_label"]],
        "client": view["client_short"].to_numpy(),
        "date": dates(view),
        "version": [version_text(v, n) for v, n in zip(chain["version"], chain["versions"])],
        "confidence": (pd.to_numeric(view["extraction_confidence"], errors="coerce") * 100).to_numpy(),
        "status": [[status] for status in view["status"]],
        "linked": view["document_id"].map(linked).fillna(0).to_numpy(dtype=float),
    })
    keys = view["document_id"].tolist()
    if queued.empty:
        return docs, keys
    waiting = pd.DataFrame({
        "document": queued["file_name"].map(lambda name: PurePosixPath(name).name).to_numpy(),
        "type": [[] for _ in range(len(queued))],
        "side": [[data.SIDES.get(side, side)] for side in queued["side"]],
        "client": None,
        "date": dates(queued),
        "version": None,
        "confidence": float("nan"),
        "status": [[data.STATUS_QUEUED] for _ in range(len(queued))],
        "linked": float("nan"),
    })
    return pd.concat([waiting, docs], ignore_index=True), [*queued["uri"], *keys]


# ------------------------------------------------------------------ KPIs
def kpi_row(docs: pd.DataFrame) -> None:
    files = len(docs)
    pages = pd.to_numeric(docs["page_count"], errors="coerce")
    sizes = pd.to_numeric(docs["file_size_bytes"], errors="coerce")
    kinds = docs["file_type"].fillna(docs["file_label"].str.rsplit(".", n=1).str[-1]).str.lower()
    word = int(kinds.isin(["docx", "doc"]).sum())
    email = int(kinds.eq("msg").sum())
    image = int(kinds.isin(["tif", "jpg", *IMAGE_KINDS]).sum())
    split = {"PDF": files - word - email - image, "Word": word, "email": email, "image": image}
    scanned = int(docs["ocr_used"].sum())
    families = docs.loc[docs["family_size"] > 1, "root_document_id"].nunique()
    superseded = int((~docs["is_latest_version"]).sum())
    clients = docs.loc[docs["client_id"].notna(), "client_id"].nunique()
    unidentified = int(docs["client_id"].isna().sum())
    neutral: dict[str, Any] = {"delta_color": "off", "delta_arrow": "off", "border": True}
    with st.container(horizontal=True, gap="small"):
        st.metric("Files", f"{files:,}",
                  " · ".join(f"{count:,} {kind}" for kind, count in split.items() if count or kind in ("PDF", "Word")),
                  icon=":material/description:", help="Contract files the pipeline has read", **neutral)
        st.metric("Pages", f"{int(pages.sum()):,}", f"{pages.mean():.1f} per file" if pages.notna().any() else None,
                  icon=":material/auto_stories:", **neutral)
        st.metric("Scanned (OCR)", f"{scanned:,}", f"{scanned / files:.0%} of files" if files else None,
                  icon=":material/document_scanner:", help="Image-only files whose text was read with OCR",
                  **neutral)
        st.metric("Storage", data.size_text(sizes.sum()) if files else "0 KB",
                  f"{data.size_text(sizes.mean())} per file" if sizes.notna().any() else None,
                  icon=":material/cloud:", **neutral)
        st.metric("Contract families", f"{families:,}", f"{superseded:,} superseded version"
                  f"{'' if superseded == 1 else 's'}", icon=":material/account_tree:",
                  help="Agreements with at least one linked amendment, renewal, order or later version", **neutral)
        st.metric("Clients", f"{clients:,}", f"{unidentified:,} file{'' if unidentified == 1 else 's'} unidentified"
                  if unidentified else "Every file identified", icon=":material/domain:", **neutral)


# ------------------------------------------------------------------ filters and ingestion
def options(order: list[str], present: set[str], key: str) -> list[str]:
    """The values in the data, in order, plus any still selected so that a filter is never lost silently."""
    chosen = set(st.session_state.get(key) or [])
    return [value for value in order if value in present or value in chosen]


def filter_card(docs: pd.DataFrame, queued: pd.DataFrame) -> dict[str, Any]:
    clients = sorted(set(docs["client_label"]) - {data.NO_CLIENT}, key=str.casefold)
    if docs["client_label"].eq(data.NO_CLIENT).any():
        clients.append(data.NO_CLIENT)
    statuses = set(docs["status"]) | ({data.STATUS_QUEUED} if len(queued) else set())
    session = st.session_state
    with st.container(border=True, height="stretch", vertical_alignment="center"):
        with st.container(horizontal=True, gap="small", vertical_alignment="bottom"):
            search = st.text_input(
                "Search", key="repo_search", type="search", placeholder="Name, file, client, counterparty or ID",
                icon=":material/search:", persist_state="session")
            types = st.multiselect(
                "Document type", options(data.TYPE_ORDER, set(docs["type_label"]), "repo_types"), key="repo_types",
                placeholder="All types", persist_state="session", width=250)
            chosen_statuses = st.multiselect(
                "Status", options(STATUSES, statuses, "repo_statuses"), key="repo_statuses",
                placeholder="All statuses", persist_state="session", width=250)
        with st.container(horizontal=True, gap="small", vertical_alignment="bottom"):
            chosen_clients = st.multiselect(
                "Client", options(clients, set(clients), "repo_clients"), key="repo_clients",
                placeholder="All clients", format_func=data.short_company, persist_state="session")
            date_field = st.selectbox("Date", list(DATE_FIELDS), key="repo_date_field", persist_state="session",
                                      width=150)
            dates = st.date_input(
                "Between", value=(), min_value=DATE_BOUNDS[0], max_value=DATE_BOUNDS[1], key="repo_dates",
                persist_state="session", width=230,
                help="Documents dated in this range. The effective date is the one the contract states; "
                     "documents without one are hidden while a range is set.")
            with st.popover("More filters", icon=":material/tune:", help="Execution, family and version filters"):
                execution = st.multiselect(
                    "Execution", options(data.EXECUTION_ORDER, set(docs["execution_label"]), "repo_execution"),
                    key="repo_execution", placeholder="Any execution status", persist_state="session")
                roles = st.multiselect(
                    "Family role", list(data.ROLE_LABELS.values()), key="repo_roles", placeholder="Any role",
                    persist_state="session",
                    help="A family root is an agreement others amend, extend or are issued under; family members "
                         "point to a root")
                latest = st.toggle("Latest versions only", key="repo_latest", persist_state="session",
                                   help="Hide documents that a later version supersedes")
                scanned = st.toggle("Scanned (OCR) only", key="repo_scanned", persist_state="session")
            more = sum(is_set(key) for key in MORE_FILTERS)
            if more:
                st.badge(f"{more} more", color="blue", help="Filters set under More filters")
            st.button("Reset", icon=":material/restart_alt:", type="tertiary", on_click=reset_filters,
                      disabled=not any(is_set(key) for key in FILTER_DEFAULTS), help="Clear every filter")
    return {
        "search": (search or "").strip(),
        "types": types,
        "statuses": chosen_statuses,
        "clients": chosen_clients,
        "date_field": date_field or next(iter(DATE_FIELDS)),
        "dates": tuple(dates) if isinstance(dates, (tuple, list)) else (dates,) if dates else (),
        "execution": execution,
        "roles": roles,
        "latest": bool(latest),
        "scanned": bool(scanned),
    }


def ingestion_card(docs: pd.DataFrame, queued: pd.DataFrame, target: documents.Bucket | None, error: str | None,
                   tz: str) -> None:
    total = len(docs) + len(queued)
    last = docs["extracted_at"].max() if len(docs) else None
    with st.container(border=True, height="stretch", gap="small"):
        controls = card_header(
            "Ingestion", f"Last pipeline run {components.local_time(last, tz)} {components.tz_label(tz)}"
            if last is not None and pd.notna(last) else "The pipeline has not run yet")
        if target is not None:
            controls.button("", icon=":material/sync:", type="tertiary", on_click=documents.bucket_files.clear,
                            help="Check the bucket for new files")
        st.progress(len(docs) / total if total else 0.0, text=f"**{len(docs):,} of {total:,}** files processed")
        counts = docs["status"].value_counts()
        with st.container(horizontal=True, gap="xsmall"):
            for status in data.STATUS_ORDER:
                if counts.get(status, 0):
                    st.badge(f"{counts[status]:,} {status.lower()}", color=STATUS_BADGES[status])
            if len(queued):
                st.badge(f"{len(queued):,} queued", icon=":material/schedule:", color=STATUS_BADGES[data.STATUS_QUEUED])
        if error:
            st.caption(":material/cloud_off: Bucket unavailable",
                       help=f"The contracts bucket could not be listed, so files waiting for the pipeline are not "
                            f"shown.\n\n`{error}`")
        elif target is None:
            st.caption(":material/cloud_off: Uploads are off",
                       help="Set `CONTRACTS_BUCKET` to a Cloud Storage location, such as `gs://my-bucket/contracts`, "
                            "to upload contract files from this page.")
        else:
            st.caption(f":material/cloud: `{target.location}`", help="Uploaded files go to this location")


# ------------------------------------------------------------------ preview
def download(controls, ref: documents.FileRef) -> None:
    controls.download_button(
        "", data=lambda: documents.file_bytes(ref) or b"", file_name=ref.name,
        mime=documents.CONTENT_TYPES.get(ref.kind, "application/octet-stream"), icon=":material/download:",
        on_click="ignore", type="tertiary", help="Download the original file")


def first_page(ref: documents.FileRef, pages: int | None) -> None:
    """A picture of the first page, or the start of a Word file's text."""
    if not documents.available(ref):
        st.info(documents.missing_note(ref), icon=":material/draft:")
        return
    try:
        with st.spinner("Drawing the first page…"):
            found = documents.file_bytes(ref) is not None
            image = documents.render_page(ref, 1, None, PREVIEW_SCALE) if found else None
            text = "" if image is not None or not found else next(
                (t for t in documents.page_texts(ref) if t.strip()), "")
    except Exception as error:  # noqa: BLE001 - a storage or parsing failure leaves the preview empty
        st.warning("The file could not be opened.", icon=":material/broken_image:")
        st.caption(md(f"{type(error).__name__}: {data.truncate(str(error), 300)}"))
        return
    if not found:
        st.info(documents.missing_note(ref), icon=":material/draft:")
        return
    if image is not None:
        with st.container(horizontal=True, horizontal_alignment="center"):
            with st.container(border=True, width="content"):
                st.image(image.png, width=PREVIEW_WIDTH, alt=f"First page of {ref.name}")
        if pages:
            st.caption(f"Page 1 of {pages:,}", text_alignment="center")
    elif text:
        with st.container(border=True, height=220):
            st.caption(md(data.truncate(" ".join(text.split()), 900)))
    else:
        st.caption("The file has no text to preview.")


def link_lines(links: pd.DataFrame) -> list[str]:
    lines = []
    for link in links.head(MAX_LINKS).itertuples(index=False):
        if isinstance(link.document_id, str):
            lines.append(f":green[:material/link:] {md(link.relationship)} **{md(link.name)}**")
        elif link.status == data.LINK_AMBIGUOUS:
            lines.append(f":orange[:material/help:] {md(link.relationship)} **{md(link.name)}** "
                         ":orange[(more than one match)]")
        else:
            lines.append(f":red[:material/link_off:] {md(link.relationship)} **{md(link.name)}** :red[(not uploaded)]")
    if len(links) > MAX_LINKS:
        lines.append(f":gray[and {len(links) - MAX_LINKS} more. Explore the family to see them all.]")
    return lines


def document_preview(doc: pd.Series, rels: pd.DataFrame, chains: pd.DataFrame, tz: str) -> None:
    ref = documents.FileRef.of(doc)
    has_file = documents.available(ref)
    controls = card_header(md(doc["display_name"]), md(ref.name))
    if has_file:
        download(controls, ref)
    with st.container(horizontal=True, gap="xsmall"):
        st.badge(doc["type_label"], icon=":material/description:", color="blue")
        st.badge(doc["side_label"], color="gray")
        st.badge(doc["status"], color=STATUS_BADGES.get(doc["status"], "gray"))
        if not doc["is_latest_version"]:
            st.badge("Superseded", icon=":material/history:", color="gray")
        if doc["ocr_used"]:
            st.badge("Scanned", icon=":material/document_scanner:", color="gray")
    with st.container(horizontal=True, gap="xsmall", wrap=False):
        read = st.button("Read", icon=":material/menu_book:", type="primary", disabled=not has_file,
                         help="Read the file page by page", width="stretch")
        reviewing = st.button("Review", help="Check its metadata in Human review", width="stretch")
        family = st.button("Family", width="stretch", help="Explore its contract family in Contract relationships")
    if doc["status"] != data.STATUS_FAILED:
        fields = len({spec.no for spec in review.side_config(str(doc["side"])).fields})
        st.caption(f":material/arrow_downward: All {fields} Job Aid fields are listed below the table")

    pages = pd.to_numeric(doc["page_count"], errors="coerce")
    pages = int(pages) if pd.notna(pages) else None
    confidence = pd.to_numeric(doc["extraction_confidence"], errors="coerce")
    size = int(doc["family_size"])
    counterparty = doc["counterparty"] if isinstance(doc["counterparty"], str) else None
    if counterparty and counterparty.casefold() == str(doc["client_label"]).casefold():
        counterparty = None
    version = None
    if doc["document_id"] in chains.index:
        number, count = chains.loc[doc["document_id"], ["version", "versions"]]
        if count > 1:
            version = f"{number} of {count}" + (", latest" if doc["is_latest_version"] else ", superseded")
    with st.container(height=PREVIEW_HEIGHT, border=False):
        first_page(ref, pages)
        facts({
            "Client": doc["client_label"],
            "Counterparty": counterparty,
            "Effective": date_text(doc["agreement_effective_date"]) or "Not stated",
            "Execution": doc["execution_label"],
            "Family": doc["role_label"] if size <= 1 else f"{doc['role_label']} of {size} documents",
            "Version": version,
            "Pages": f"{pages:,}" if pages else None,
            "Size": data.size_text(doc["file_size_bytes"]),
            "Confidence": f"{confidence:.0%}" if pd.notna(confidence) else "—",
            "Uploaded": components.local_time(doc["uploaded_at"], tz),
            "Extracted": components.local_time(doc["extracted_at"], tz),
        })
        links = data.document_links(rels, doc["document_id"])
        st.markdown(f"**Linked documents** :gray[· {len(links)}]" if len(links) else "**Linked documents**")
        if links.empty:
            st.caption("No links to other documents.")
        else:
            st.markdown("  \n".join(link_lines(links)))
        if isinstance(doc["error_short"], str):
            st.error(md(doc["error_short"]), icon=":material/error:")
        if doc["issues"]:
            st.markdown("**Review items**")
            components.bullet_list(doc["issues"])

    if read:
        st.session_state[READER_PAGE] = 1
        reader(ref, str(doc["display_name"]))
    if reviewing:
        components.open_review(doc)
    if family:
        components.open_family(doc)


def queued_preview(file: pd.Series, tz: str) -> None:
    ref = documents.FileRef(str(file["side"]), str(file["file_name"]), str(file["uri"]))
    controls = card_header(md(ref.name), "In the contracts bucket")
    download(controls, ref)
    with st.container(horizontal=True, gap="xsmall"):
        st.badge(data.STATUS_QUEUED, icon=":material/schedule:", color=STATUS_BADGES[data.STATUS_QUEUED])
        st.badge(data.SIDES.get(file["side"], file["side"]), color="gray")
    with st.container(horizontal=True, gap="xsmall", wrap=False):
        read = st.button("Read", icon=":material/menu_book:", type="primary", help="Read the file page by page",
                         width="stretch")
        st.button("Review", disabled=True, help="Available after the pipeline runs", width="stretch")
        st.button("Family", disabled=True, help="Available after the pipeline runs", width="stretch")
    with st.container(height=PREVIEW_HEIGHT, border=False):
        st.info("Waiting for the pipeline. Its metadata, version and links appear here once it is processed.",
                icon=":material/hourglass_top:")
        first_page(ref, None)
        facts({
            "Contract side": data.SIDES.get(file["side"], file["side"]),
            "Size": data.size_text(file["size"]),
            "Uploaded": components.local_time(file["uploaded_at"], tz),
            "Location": file["uri"],
        })
    if read:
        st.session_state[READER_PAGE] = 1
        reader(ref, ref.name)


@st.dialog("Read document", width="large", icon=":material/menu_book:")
def reader(ref: documents.FileRef, title: str) -> None:
    try:
        with st.spinner("Opening the file…"):
            found = documents.file_bytes(ref) is not None
            pages = documents.page_count(ref) if found else 0
    except Exception as error:  # noqa: BLE001 - a storage or parsing failure leaves the reader empty
        st.error("The file could not be opened.", icon=":material/error:")
        st.code(f"{type(error).__name__}: {error}", language=None, wrap_lines=True)
        return
    if not found:
        st.info(documents.missing_note(ref), icon=":material/draft:")
        return
    with st.container(horizontal=True, vertical_alignment="center", gap="small"):
        with st.container(gap=None):
            st.markdown(f"**{md(title)}**")
            st.caption(md(ref.name))
        controls = st.container(horizontal=True, horizontal_alignment="right", vertical_alignment="center",
                                width="content")
    if not pages:
        download(controls, ref)
        text = "\n\n".join(documents.page_texts(ref))
        with st.container(height=READER_HEIGHT, border=True):
            if text.strip():
                st.markdown(components.highlight_text(text, None))
            else:
                st.info("The file has no text to show.", icon=":material/draft:")
        return

    page = min(max(int(st.session_state.get(READER_PAGE) or 1), 1), pages)
    if st.session_state.get(READER_PAGE) != page:
        st.session_state[READER_PAGE] = page
    with controls:
        st.button("", icon=":material/chevron_left:", key="repo_reader_prev", on_click=set_reader_page,
                  args=(page - 1,), disabled=page <= 1, help="Previous page")
        st.number_input("Page", min_value=1, max_value=pages, step=1, key=READER_PAGE, label_visibility="collapsed",
                        width=80)
        st.markdown(f"of {pages:,}", width="content")
        st.button("", icon=":material/chevron_right:", key="repo_reader_next", on_click=set_reader_page,
                  args=(page + 1,), disabled=page >= pages, help="Next page")
    download(controls, ref)
    with st.container(height=READER_HEIGHT, border=True):
        with st.spinner("Drawing the page…"):
            image = documents.render_page(ref, page, None, documents.PAGE_SCALE)
        if image is None:
            st.warning("This page could not be drawn.", icon=":material/broken_image:")
        else:
            st.image(image.png, width="stretch", alt=f"Page {page} of {ref.name}")


# ------------------------------------------------------------------ Job Aid metadata
def number_text(value: Any) -> str:
    """'3828000' -> '3,828,000'; '0.375' -> '0.375'."""
    number = pd.to_numeric(value, errors="coerce")
    if pd.isna(number):
        return str(value)
    return f"{float(number):,.6f}".rstrip("0").rstrip(".")


def subfield_label(name: str) -> str:
    return SUBFIELD_LABELS.get(name) or data.humanize_field(name).capitalize()


def subfield_text(name: str, kind: str | None, value: Any) -> str:
    if name == "percent":  # a fraction: 0.05 is 5%
        number = pd.to_numeric(value, errors="coerce")
        return f"{float(number) * 100:g}%" if pd.notna(number) else str(value)
    return number_text(value) if kind in NUMBER_TYPES else str(value)


def metadata_text(spec: review.FieldSpec, value: Any) -> str:
    """A stored Job Aid value as text, such as 01 May 2011 or 3,828,000; empty when there is no value."""
    if value is None or value == "" or value == [] or value == {}:
        return ""
    if spec.type == "date":
        return date_text(pd.to_datetime(value, errors="coerce")) or str(value)
    if spec.type in NUMBER_TYPES:
        return number_text(value)
    if spec.type == "struct" and isinstance(value, dict):
        kinds = dict(spec.struct_fields)
        return " · ".join(f"{subfield_label(name)}: {subfield_text(name, kinds.get(name), part)}"
                          for name, part in value.items() if part not in (None, ""))
    if spec.type == "struct_list" and isinstance(value, list):
        return plural(len(value), "item")
    return " ".join(review.display_value(spec, value).split())


def has_value(view: review.FieldView) -> bool:
    return bool(metadata_text(view.spec, view.value))


def job_aid_views(rv: review.Review) -> list[review.FieldView]:
    """Every Job Aid field of the document's side in Job Aid order, with its value and provenance. Fields outside the
    field set the document was read with are NOT_EXTRACTED."""
    have = {spec.name for spec in rv.cfg.fields}
    views = review.field_views(replace(rv, cfg=review.side_config(rv.side)))
    return [view if view.name in have or view.source != "NOT_FOUND" else replace(view, source=NOT_EXTRACTED)
            for view in views if view.spec is not review.CLIENT_NAME]


def value_cell(view: review.FieldView) -> str:
    text = metadata_text(view.spec, view.value)
    return md(text) if text else f":gray[{EMPTY_TEXT.get(view.source, 'Not found')}]"


def source_cell(view: review.FieldView, names: dict[str, str]) -> str:
    page = f", page {view.page}" if view.page else ""
    if view.source == "DOCUMENT":
        return f"This document{page}"
    if view.source == "INHERITED":
        parent = names.get(view.source_document_id or "", "its parent agreement")
        return (f":violet[:material/subdirectory_arrow_right:] Inherited from "
                f"**{md(data.truncate(parent, PARENT_CHARS))}**{page}")
    return SOURCE_TEXT.get(view.source, "") if has_value(view) else ""


def confidence_cell(view: review.FieldView, minimum: float) -> str:
    if view.confidence is None or not has_value(view):
        return ""
    return f":{review.confidence_color(view.confidence, minimum)}-badge[{view.confidence:.0%}]"


def evidence_cell(view: review.FieldView) -> str:
    if view.spec.type == "struct_list" and has_value(view):
        return "Listed below the table"
    if not view.quote or not has_value(view):
        return ""
    return md(data.truncate(" ".join(str(view.quote).split()), QUOTE_CHARS))


def metadata_table(views: list[review.FieldView], names: dict[str, str], minimum: float) -> pd.DataFrame:
    return pd.DataFrame({
        "No.": [view.spec.no for view in views],
        "Field": [md(view.label) for view in views],
        "Value": [value_cell(view) for view in views],
        "Found in": [source_cell(view, names) for view in views],
        "Confidence": [confidence_cell(view, minimum) for view in views],
        "Evidence": [evidence_cell(view) for view in views],
    })


def csv_value(spec: review.FieldSpec, value: Any) -> str | None:
    """Line items as JSON, dates and numbers as stored, other values as the table shows them."""
    if spec.type == "struct_list":
        return review.text_value(value)
    if spec.type in ("date", *NUMBER_TYPES):
        return None if value in (None, "") else str(value)
    return metadata_text(spec, value) or None


def metadata_csv(views: list[review.FieldView], names: dict[str, str]) -> bytes:
    return data.to_csv(pd.DataFrame({
        "job_aid_no": [view.spec.no for view in views],
        "field": [view.label for view in views],
        "value": [csv_value(view.spec, view.value) for view in views],
        "source": [SOURCE_LABELS.get(view.source, view.source) for view in views],
        "inherited_from": [names.get(view.source_document_id or "") if view.source == "INHERITED" else None
                           for view in views],
        "confidence": [view.confidence for view in views],
        "page": pd.array([view.page for view in views], dtype="Int64"),
        "evidence_quote": [view.quote for view in views],
        "quote_found_in_text": [view.verified for view in views],
        "column": [view.name for view in views],
    }))


def line_items(spec: review.FieldSpec, items: list[Any]) -> None:
    kinds = dict(spec.struct_fields)
    table = pd.DataFrame([item for item in items if isinstance(item, dict)], columns=list(kinds))
    config: dict[str, Any] = {}
    for name, kind in kinds.items():
        if kind in NUMBER_TYPES:
            table[name] = pd.to_numeric(table[name], errors="coerce")
            config[name] = st.column_config.NumberColumn(subfield_label(name), format="localized")
        else:
            config[name] = st.column_config.TextColumn(subfield_label(name),
                                                       width="large" if name == "description" else "medium")
    st.dataframe(table, column_config=config, hide_index=True, placeholder="—",
                 height="content" if len(table) <= 8 else LINE_ITEMS_HEIGHT,
                 alt=f"{review.sentence_case(spec.label)}: {plural(len(table), 'row')}")


def metadata_card(doc: pd.Series, names: dict[str, str]) -> None:
    """Every Job Aid field of the selected document: its value, where it was found, the confidence and the quote."""
    title, name = "Job Aid metadata", md(doc["display_name"])
    with st.container(border=True), st.skeleton(height=METADATA_LOADING_HEIGHT):
        try:
            rv = review.open_review(doc)
        except Exception as error:  # noqa: BLE001 - a BigQuery failure leaves the card without fields
            card_header(title, name)
            st.warning("The metadata could not be loaded from BigQuery.", icon=":material/cloud_off:")
            st.caption(md(f"{type(error).__name__}: {data.truncate(str(error), 300)}"))
            return
        if rv is None:
            card_header(title, name)
            st.info("This document is no longer in BigQuery. Select **Refresh data** in the sidebar to update the "
                    "list.", icon=":material/sync_problem:")
            return
        if rv.failed:
            card_header(title, name)
            st.warning("The pipeline could not process this file, so no metadata was extracted from it.",
                       icon=":material/error:")
            return

        views = job_aid_views(rv)
        numbers = list(dict.fromkeys(view.spec.no for view in views))
        found = {view.spec.no for view in views if has_value(view)}
        shared = [no for no in numbers if sum(view.spec.no == no for view in views) > 1]
        controls = card_header(
            title, f"{name} · {data.SIDES[rv.side]} Job Aid · {len(found)} of {len(numbers)} fields have a value",
            help=f"Every field of the {md(rv.cfg.job_aid)}, in its order, with the value extracted from this "
                 "document, where it was found, how confident the model is and the text it was based on."
                 + (f" Rows that share a number, such as {shared[0]}, are one Job Aid field with more than one value."
                    if shared else ""))
        with controls:
            show = st.segmented_control(
                "Show", [SHOW_ALL, SHOW_FOUND, SHOW_MISSING], default=SHOW_ALL, required=True, key="repo_meta_show",
                persist_state="session", label_visibility="collapsed") or SHOW_ALL
            st.download_button(
                "", data=lambda: metadata_csv(views, names),
                file_name=f"{PurePosixPath(str(doc['file_label'])).stem}_job_aid.csv", mime="text/csv",
                icon=":material/download:", on_click="ignore", type="tertiary",
                help="Download every Job Aid field of this document as CSV")

        shown = [view for view in views if show == SHOW_ALL or has_value(view) == (show == SHOW_FOUND)]
        if not shown:
            st.caption("Every field has a value." if show == SHOW_MISSING else "No field has a value.")
        else:
            st.table(metadata_table(shown, names, rv.min_confidence), hide_index=True, border="horizontal",
                     height="content",
                     alt=f"Job Aid fields of {doc['display_name']}, with each value, where it was found, the "
                         "confidence and the evidence")
        for view in shown:
            if view.spec.type == "struct_list" and has_value(view):
                with st.expander(f"{view.label} · {len(view.value):,}", expanded=True,
                                 icon=":material/receipt_long:"):
                    line_items(view.spec, view.value)
        low = f"{rv.min_confidence:.0%}"
        st.caption(f":material/info: Confidence is how sure the model is of a value: :green-badge[90% or more] "
                   f":yellow-badge[{low} to 89%] :red-badge[below {low}]. A value below {low} sends the document to "
                   "review, where its quote can be checked against the file.")


# ------------------------------------------------------------------ table and preview
def keep_selection(keys: list[str]) -> None:
    """Keep the selected document selected when the rows change, or select the first row when it is gone."""
    signature = hashlib.sha1("\x1f".join(keys).encode()).hexdigest()
    if st.session_state.get(SIGNATURE_KEY) == signature and TABLE_KEY in st.session_state:
        return
    st.session_state[SIGNATURE_KEY] = signature
    if keys:
        selected = st.session_state.get(SELECTED_KEY)
        row = keys.index(selected) if selected in keys else 0
        st.session_state[TABLE_KEY] = {"selection": {"rows": [row], "columns": [], "cells": []}}


@st.fragment
def browser(view: pd.DataFrame, queued: pd.DataFrame, total: int, rels: pd.DataFrame, chains: pd.DataFrame,
            linked: pd.Series, date_field: str, tz: str, names: dict[str, str]) -> None:
    rows, keys = table_rows(view, queued, chains, linked, date_field, tz)
    keep_selection(keys)
    show_side = components.current_side() == data.ALL_SIDES
    types = [t for t in data.TYPE_ORDER if t in set(view["type_label"])]
    statuses = [s for s in STATUSES if s in set(view["status"]) or (s == data.STATUS_QUEUED and len(queued))]
    sides = list(data.SIDES.values())
    if DATE_FIELDS[date_field] == "uploaded_at":
        date_column = st.column_config.DatetimeColumn(
            "Uploaded", format="D MMM YYYY", width=WIDTHS["date"],
            help="When the file was uploaded. The Date filter chooses the date shown here.")
    else:
        date_column = st.column_config.DateColumn(
            "Effective", format="D MMM YYYY", width=WIDTHS["date"],
            help="The date the contract takes effect. The Date filter chooses the date shown here.")

    left, right = st.columns(ROW, gap="small")
    picked: str | None = None
    with left.container(border=True, height="stretch"):
        shown = len(view) + len(queued)
        card_header("Documents", f"{shown:,} of {total:,} documents"
                    + (f" · {len(queued):,} waiting for the pipeline" if len(queued) else ""))
        if rows.empty:
            st.info("No documents match the filters. Change or reset them to see more.",
                    icon=":material/filter_alt_off:")
        else:
            event = st.dataframe(
                rows,
                key=TABLE_KEY,
                on_select="rerun",
                selection_mode="single-row-required",
                column_order=["document", "type", *(["side"] if show_side else []), "client", "date", "version",
                              "confidence", "status", "linked"],
                column_config={
                    "document": st.column_config.TextColumn(
                        "Document", pinned=True, width=WIDTHS["document"] + (0 if show_side else WIDTHS["side"])),
                    "type": st.column_config.MultiselectColumn(
                        "Type", options=types, color=[charts.TYPE_COLORS.get(t, charts.MUTED) for t in types],
                        width=WIDTHS["type"]),
                    "side": st.column_config.MultiselectColumn(
                        "Side", options=sides, color=[charts.SIDE_COLORS[s] for s in sides], width=WIDTHS["side"]),
                    "client": st.column_config.TextColumn("Client", width=WIDTHS["client"]),
                    "date": date_column,
                    "version": st.column_config.TextColumn(
                        "Version", width=WIDTHS["version"],
                        help="Its place in a chain of versions: v1 of 2 is the earlier of two"),
                    "confidence": st.column_config.ProgressColumn(
                        "Confidence", min_value=0.0, max_value=100.0, format="%.0f%%", width=WIDTHS["confidence"],
                        help="The model's confidence in the extracted metadata"),
                    "status": st.column_config.MultiselectColumn(
                        "Status", options=statuses,
                        color=[charts.NAMED_COLORS[STATUS_BADGES[s]] for s in statuses], width=WIDTHS["status"]),
                    "linked": st.column_config.NumberColumn(
                        "Linked", format="%d", width=WIDTHS["linked"], help="Other documents linked to this one"),
                },
                hide_index=True,
                height=TABLE_HEIGHT,
                placeholder="—",
                alt=f"{plural(len(rows), 'document')} in the repository",
            )
            selected = event.selection.rows
            if selected and 0 <= selected[0] < len(keys):
                picked = keys[selected[0]]
                st.session_state[SELECTED_KEY] = picked

    with right.container(border=True, height="stretch"):
        match = view[view["document_id"] == picked] if picked is not None else view.iloc[:0]
        if not match.empty:
            document_preview(match.iloc[0], rels, chains, tz)
        elif picked is not None and picked in set(queued["uri"]):
            queued_preview(queued[queued["uri"] == picked].iloc[0], tz)
        else:
            card_header("Preview")
            st.caption("Select a document to see its first page, metadata and links.")
    if not match.empty:
        metadata_card(match.iloc[0], names)


# ------------------------------------------------------------------ upload
def upload_summary(result: dict[str, Any]) -> None:
    side = result["side"]
    if result["uploaded"]:
        st.success(f"Uploaded {plural(len(result['uploaded']), 'file')} to the {side.lower()} folder. "
                   "They are queued until the pipeline processes them.", icon=":material/cloud_done:")
    if result["skipped"]:
        st.warning(f"Skipped {plural(len(result['skipped']), 'file')} already in the bucket: "
                   f"{', '.join(md(name) for name in result['skipped'])}. Select **Replace files already in the "
                   "bucket** to overwrite them.", icon=":material/content_copy:")
    if result["failed"]:
        st.error(f"{plural(len(result['failed']), 'file')} could not be uploaded.", icon=":material/error:")
        with st.expander("Error details", icon=":material/bug_report:"):
            st.code("\n".join(result["failed"]), language=None, wrap_lines=True)


@st.dialog("Upload documents", width="medium", icon=":material/cloud_upload:", on_dismiss="rerun")
def upload_dialog(all_docs: pd.DataFrame) -> None:
    target = documents.bucket()
    if target is None:
        st.info(
            "Set `CONTRACTS_BUCKET` in the project's `.env` file to a Cloud Storage location, such as "
            "`gs://my-bucket/contracts`, and restart the app. Files are uploaded to its `seller_data/` or `vendor_data/` "
            "folder, so the signed-in account needs the Storage Object Creator and Storage Object Viewer roles on "
            "the bucket.",
            title="Uploads are not set up",
            icon=":material/cloud_off:",
        )
        st.caption("Until then, run the pipeline over the local input folders: "
                   "`python run_pipeline.py --source local`.")
        return

    current = components.current_side()
    default = current if current in SIDE_CODES else next(iter(SIDE_CODES))
    side_label = st.segmented_control("Contract side", list(SIDE_CODES), default=default, required=True,
                                      key="repo_upload_side") or default
    side = SIDE_CODES[side_label]
    st.caption(f"Files go to `{target.uri(side, '')}` and are queued until the pipeline processes them.")
    nonce = st.session_state.get(UPLOAD_NONCE, 0)
    files = st.file_uploader("Contract files", type=UPLOAD_TYPES, accept_multiple_files=True,
                             key=f"repo_upload_{nonce}", help="PDF, Word, Outlook email (.msg) or image files")
    result = st.session_state.get(UPLOAD_RESULT)
    if result:
        upload_summary(result)
    if not files:
        return

    try:
        listed = documents.bucket_files(target)
        in_bucket = set(listed.loc[listed["side"] == side, "file_name"])
    except Exception as error:  # noqa: BLE001 - the upload itself still refuses to overwrite
        in_bucket = set()
        st.caption(":material/warning: The bucket could not be listed, so files already in it are found during "
                   "the upload.", help=f"{type(error).__name__}: {error}")
    processed = set(all_docs.loc[all_docs["side"] == side, "file_label"])
    names = [documents.safe_name(file.name) for file in files]
    repeated = {name for name in names if names.count(name) > 1}
    notes = [
        "Repeated in this upload" if name in repeated else "Already in the bucket" if name in in_bucket
        else "Same name as a processed document" if name in processed else "New"
        for name in names
    ]
    plan = pd.DataFrame({"File": names, "Size": [data.size_text(file.size) for file in files], "Check": notes})
    st.dataframe(plan, hide_index=True, height="content" if len(plan) <= 8 else 320,
                 alt="Files about to be uploaded")
    replace = st.checkbox("Replace files already in the bucket", key="repo_upload_replace",
                          disabled=not (in_bucket & set(names)))
    if not st.button(f"Upload {plural(len(files), 'file')}", type="primary", icon=":material/upload:"):
        return

    from google.api_core.exceptions import PreconditionFailed

    outcome: dict[str, Any] = {"side": side_label, "uploaded": [], "skipped": [], "failed": []}
    progress = st.progress(0.0, text="Uploading…")
    for number, (file, name) in enumerate(zip(files, names)):
        progress.progress(number / len(files), text=f"Uploading {md(name)} ({number + 1} of {len(files)})")
        try:
            documents.upload(target, side, name, file.getvalue(), replace=replace)
            outcome["uploaded"].append(name)
        except PreconditionFailed:
            outcome["skipped"].append(name)
        except Exception as error:  # noqa: BLE001 - report every failure and carry on with the other files
            outcome["failed"].append(f"{name}: {type(error).__name__}: {error}")
    progress.progress(1.0, text="Done")
    documents.bucket_files.clear()
    st.session_state[UPLOAD_RESULT] = outcome
    st.session_state[UPLOAD_NONCE] = nonce + 1
    st.rerun(scope="fragment")


# ------------------------------------------------------------------ page
tz = components.display_tz()
actions = components.page_header(
    "Document repository",
    ":material/folder_open:",
    "Every contract file with its extracted metadata, versions and linked documents, and the uploads waiting for "
    "the pipeline",
)
dataset = components.load()
docs = components.side_docs(dataset)
target = documents.bucket()
queued, bucket_error = bucket_queue(target, dataset.docs)

kpi_row(docs)
filter_col, ingestion_col = st.columns(ROW, gap="small")
with filter_col:
    chosen = filter_card(docs, queued)
with ingestion_col:
    ingestion_card(docs, queued, target, bucket_error, tz)

view = apply_filters(docs, chosen, tz)
browser(view, filter_queue(queued, chosen, tz), len(docs) + len(queued), dataset.rels,
        data.version_chains(dataset.docs), data.linked_counts(dataset.rels), chosen["date_field"], tz,
        dict(zip(dataset.docs["document_id"], dataset.docs["display_name"])))

actions.badge(components.scope_text(docs), icon=":material/filter_alt:", color="gray")
actions.download_button(
    "Export",
    data=lambda: data.export_documents(view),
    file_name="contract_documents.csv",
    mime="text/csv",
    icon=":material/download:",
    on_click="ignore",
    help="The documents that match the filters, with their metadata, as CSV",
)
if actions.button("Upload documents", icon=":material/cloud_upload:", type="primary"):
    st.session_state.pop(UPLOAD_RESULT, None)
    upload_dialog(dataset.docs)
