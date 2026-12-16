"""Manual upload: put new sell-side and vendor contracts in the contracts bucket, then run the pipeline on them: LiteLLM
extracts their metadata, the relationship linker links them, and both go to BigQuery. A document processed before is
never processed again."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pandas as pd
import streamlit as st

from core import components, data, documents, processing
from core.components import card_header, md
from contract_pipeline.extractor import document_uuid  # noqa: E402 - core.data puts the project root on sys.path
from contract_pipeline.ingest import IngestResult  # noqa: E402
from contract_pipeline.llm import SpendLedger, Usage  # noqa: E402
from contract_pipeline.pipeline import SUFFIXES, input_files  # noqa: E402

UPLOAD_TYPES = sorted(suffix.lstrip(".") for suffix in SUFFIXES)
SOURCES = {"files": "Select files", "folder": "Select a folder", "path": "Folder path"}
NONCE = "upload_nonce"
RESULT = "upload_result"
RETRY = "upload_retry_failed"
POLL = "2s"
NEW = "New file"
PROCESSED_BEFORE = "Processed before: uploaded, not extracted again"
BUCKET_COLUMNS = ["side", "file_name", "uri", "size", "uploaded_at", "md5"]
FILE_STATUS = {"SUCCESS": "Extracted", "FAILED": "Failed", "error": "Unreadable", "skipped": "Up to date"}
TOKEN_COLUMNS = ["Input tokens", "Output tokens"]


@dataclass(frozen=True)
class Pick:
    """A file chosen for upload. name: its path in the side's bucket folder."""
    name: str
    size: int
    md5: str
    read: Callable[[], bytes]


@dataclass(frozen=True)
class Check:
    pick: Pick
    upload: bool
    reason: str


def plural(count: int, word: str) -> str:
    return f"{count:,} {word}{'' if count == 1 else 's'}"


def tokens_text(count: int) -> str:
    """A token count, compact: 845, 12.3K, 4.6M."""
    for size, unit in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if count >= size:
            return f"{count / size:.1f}{unit}"
    return f"{count:,}"


def money_format(amount: float) -> str:
    """st.metric format of a cost: cents of small amounts too."""
    return "$%,.2f" if amount >= 1 else "$%,.4f"


# ------------------------------------------------------------------ data
def bucket_listing(target: documents.Bucket) -> tuple[pd.DataFrame, str | None]:
    """The files in the bucket, and the error when it can't be listed."""
    try:
        return documents.bucket_files(target), None
    except Exception as error:  # noqa: BLE001 - the upload itself still refuses to overwrite a file
        return pd.DataFrame(columns=BUCKET_COLUMNS), f"{type(error).__name__}: {error}"


def processed_docs() -> tuple[pd.DataFrame | None, str | None]:
    """The documents in BigQuery, and the error when they can't be read."""
    try:
        with st.spinner("Checking BigQuery for processed documents…"):
            return data.load_dataset().docs, None
    except Exception as error:  # noqa: BLE001 - processing still skips every processed document
        return None, f"{type(error).__name__}: {error}"


@st.cache_data(show_spinner="Reading the folder…", max_entries=20_000)
def file_md5(path: str, mtime_ns: int, size: int) -> str:
    return documents.content_md5(Path(path).read_bytes())


# ------------------------------------------------------------------ choosing files
def uploaded_picks(side: str, source: str) -> list[Pick]:
    directory = source == "folder"
    files = st.file_uploader(
        "Contract folder" if directory else "Contract files",
        type=UPLOAD_TYPES,
        accept_multiple_files="directory" if directory else True,
        key=f"upload_{source}_{side}_{st.session_state.get(NONCE, 0)}",
        help="Choose a folder: its PDF, Word, Outlook email (.msg) and image files are uploaded with their "
             "subfolders." if directory else "PDF, Word, Outlook email (.msg) or image files",
    )
    picks = []
    for file in files or []:
        if directory:  # the name starts with the chosen folder's own name; keep the path inside it
            parts = file.name.replace("\\", "/").split("/")
            name = documents.safe_path("/".join(parts[1:]) or parts[0])
        else:
            name = documents.safe_name(file.name)
        picks.append(Pick(name, file.size, documents.content_md5(file.getvalue()), file.getvalue))
    return picks


def folder_picks(side: str) -> list[Pick]:
    raw = st.text_input(
        "Folder path",
        key=f"upload_path_{side}",
        placeholder=rf"C:\contracts\{side}",
        help="A folder on the computer that runs this app. Its PDF, Word, Outlook email (.msg) and image files are "
             "uploaded with their subfolders, named by their path inside the folder.",
    )
    text = (raw or "").strip().strip('"')
    if not text:
        return []
    root = Path(text).expanduser()
    if not root.is_dir():
        st.error(f"Check the path: `{text}` isn't a folder on this computer.", title="Folder not found",
                 icon=":material/folder_off:")
        return []
    picks = []
    for path in input_files(root):
        stat = path.stat()
        picks.append(Pick(documents.safe_path(path.relative_to(root).as_posix()), stat.st_size,
                          file_md5(str(path), stat.st_mtime_ns, stat.st_size), path.read_bytes))
    if not picks:
        st.warning("The folder and its subfolders have no PDF, Word, Outlook email (.msg) or image files.",
                   icon=":material/draft:")
    return picks


def check(side: str, picks: list[Pick], listed: pd.DataFrame, processed_ids: set[str]) -> list[Check]:
    """Which picks to upload: never a file already in the bucket, by name or by content."""
    in_side = listed[listed["side"] == side]
    in_bucket = set(in_side["file_name"])
    bucket_md5 = dict(zip(in_side["md5"][::-1], in_side["file_name"][::-1]))
    names: set[str] = set()
    chosen_md5: dict[str, str] = {}
    checks = []
    for pick in picks:
        if not pick.name:
            reason = "No usable file name"
        elif pick.name in names:
            reason = "Repeated in this selection"
        elif pick.name in in_bucket:
            reason = "Already in the bucket"
        elif pick.md5 in bucket_md5:
            reason = f"Same content as {bucket_md5[pick.md5]} in the bucket"
        elif pick.md5 in chosen_md5:
            reason = f"Same content as {chosen_md5[pick.md5]}"
        elif not pick.size:
            reason = "Empty file"
        else:
            reason = None
        names.add(pick.name)
        if reason is None:
            chosen_md5.setdefault(pick.md5, pick.name)
            reason = PROCESSED_BEFORE if document_uuid(side, pick.name) in processed_ids else NEW
            checks.append(Check(pick, True, reason))
        else:
            checks.append(Check(pick, False, reason))
    return checks


def side_card(target: documents.Bucket, side: str, label: str, listed: pd.DataFrame,
              processed_ids: set[str]) -> list[Check]:
    with st.container(border=True, height="stretch"):
        card_header(f"{label} contracts", f"Upload to `{target.uri(side, '')}`")
        source = st.segmented_control(
            "Add contracts from", list(SOURCES), format_func=SOURCES.__getitem__, default="files", required=True,
            key=f"upload_source_{side}")
        picks = folder_picks(side) if source == "path" else uploaded_picks(side, source)
        if not picks:
            return []
        checks = check(side, picks, listed, processed_ids)
        table = pd.DataFrame({
            "File": [c.pick.name or "—" for c in checks],
            "Size": [data.size_text(c.pick.size) if c.pick.size else "0 KB" for c in checks],
            "Action": ["Upload" if c.upload else "Skip" for c in checks],
            "Check": [c.reason for c in checks],
        })
        st.dataframe(table, hide_index=True, height="content" if len(table) <= 8 else 320,
                     column_config={"File": st.column_config.TextColumn(width="large")},
                     alt=f"The {label.lower()} files chosen for upload, and whether each one is uploaded or skipped")
        count = sum(c.upload for c in checks)
        st.caption(f"{plural(count, 'file')} to upload · {len(checks) - count:,} skipped")
        return checks


# ------------------------------------------------------------------ uploading
def upload_all(target: documents.Bucket, uploads: list[tuple[str, Pick]]) -> None:
    from google.api_core.exceptions import PreconditionFailed

    outcome: dict[str, Any] = {"uploaded": {}, "skipped": [], "failed": []}
    progress = st.progress(0.0, text="Uploading…")
    for number, (side, pick) in enumerate(uploads):
        progress.progress(number / len(uploads), text=f"Uploading {md(pick.name)} ({number + 1:,} of {len(uploads):,})")
        try:
            documents.upload(target, side, pick.name, pick.read())
            outcome["uploaded"][side] = outcome["uploaded"].get(side, 0) + 1
        except PreconditionFailed:  # uploaded meanwhile by someone else
            outcome["skipped"].append(f"{data.SIDES[side]}: {pick.name}")
        except Exception as error:  # noqa: BLE001 - report every failure and carry on with the other files
            outcome["failed"].append(f"{data.SIDES[side]}: {pick.name}: {type(error).__name__}: {error}")
    progress.progress(1.0, text="Done")
    documents.bucket_files.clear()
    st.session_state[RESULT] = outcome
    st.session_state[NONCE] = st.session_state.get(NONCE, 0) + 1
    st.rerun()


def upload_summary(result: dict[str, Any]) -> None:
    uploaded = result["uploaded"]
    total = sum(uploaded.values())
    if total:
        parts = ", ".join(f"{count:,} {data.SIDES[side].lower()}" for side, count in uploaded.items())
        st.success(f"Uploaded {plural(total, 'file')} ({parts}). Select **Start processing** to extract them.",
                   icon=":material/cloud_done:")
    if result["skipped"]:
        st.warning(f"Skipped {plural(len(result['skipped']), 'file')} that reached the bucket meanwhile: "
                   f"{', '.join(md(name) for name in result['skipped'])}.", icon=":material/content_copy:")
    if result["failed"]:
        st.error(f"{plural(len(result['failed']), 'file')} could not be uploaded.", icon=":material/error:")
        with st.expander("Error details", icon=":material/bug_report:"):
            st.code("\n".join(result["failed"]), language=None, wrap_lines=True)


# ------------------------------------------------------------------ processing
@st.cache_data(show_spinner=False, max_entries=8)
def ledger_total(path: str, mtime_ns: int) -> Usage:
    return SpendLedger(path).total


def spend_text() -> str:
    """The pipeline's LiteLLM consumption to date, from its ledger (output/litellm_spend.json)."""
    path = data.settings().ledger_path
    try:
        total = ledger_total(str(path), path.stat().st_mtime_ns)
    except (OSError, ValueError):
        return "No LiteLLM spend recorded yet"
    return f"LiteLLM to date: ${total.cost_usd:,.2f} · {tokens_text(total.total_tokens)} tokens"


def live_status(run: processing.Run, tz: str) -> None:
    snap = run.progress.snapshot()
    total, done, counts, usage = snap["total"], snap["done"], snap["counts"], snap["usage"]
    text = f"{snap['phase']}…" + (f" · {done:,} of {total:,} files" if total else "")
    st.progress(done / total if total else 0.0, text=text)
    with st.container(horizontal=True, vertical_alignment="center", gap="small"):
        for status, word, color in (("SUCCESS", "extracted", "green"), ("FAILED", "failed", "red"),
                                    ("error", "unreadable", "orange")):
            if counts.get(status):
                st.badge(f"{counts[status]:,} {word}", color=color)
        st.caption(f"Started {components.local_time(run.started_at, tz, '%H:%M')} {components.tz_label(tz)} · "
                   f"LiteLLM so far: ${usage.cost_usd:,.2f}, {tokens_text(usage.total_tokens)} tokens")
        st.space("stretch")
        st.button("Stop", icon=":material/stop_circle:", on_click=run.cancel.set, disabled=run.cancel.is_set(),
                  help="Finish the files in progress, write what was extracted to BigQuery, then stop. Start "
                       "processing again later to do the rest.")
    if run.cancel.is_set():
        st.caption("Stopping after the files in progress…")


def run_summary(run: processing.Run, tz: str) -> None:
    finished = f"{components.local_time(run.finished_at, tz)} {components.tz_label(tz)}"
    if run.error:
        st.error(f"The run stopped at {finished}: `{run.error}`. Results extracted before the failure are kept and "
                 "written to BigQuery by the next run. Check the run log, fix the cause and start processing again.",
                 title="Processing failed", icon=":material/error:")
        return
    result = run.result
    if result is None:
        return
    counts: dict[str, int] = {}
    for side_counts in result.extracted.values():
        for status, count in side_counts.items():
            counts[status] = counts.get(status, 0) + count
    new = sum(result.new.values())
    extracted, failed, unreadable = counts.get("SUCCESS", 0), counts.get("FAILED", 0), counts.get("error", 0)
    not_run = counts.get("cancelled", 0)
    if not new:
        st.info(f"All {plural(sum(result.files.values()), 'file')} in the bucket were processed before, so nothing "
                "was sent to LiteLLM.", title="No new files to process", icon=":material/task_alt:")
    else:
        notes = []
        if failed:
            notes.append(f"{plural(failed, 'document')} failed and {'is' if failed == 1 else 'are'} in BigQuery with "
                         "the status Failed")
        if unreadable:
            notes.append(f"{plural(unreadable, 'file')} could not be read (see the run log)")
        st.success(f"Extracted {plural(extracted, 'new document')} with LiteLLM and wrote the metadata and "
                   f"relationships to BigQuery. {'; '.join(notes) + '.' if notes else ''}",
                   title=f"Processing finished at {finished}", icon=":material/check_circle:")
    if result.stopped == "cancelled":
        st.warning(f"{plural(not_run, 'file')} not started. Start processing again to do them.",
                   title="Stopped", icon=":material/stop_circle:")
    written = sum(stats.get("written", 0) for stats in result.linked.values())
    relationships = sum(stats.get("relationships_written", 0) for stats in result.linked.values())
    with st.container(horizontal=True):
        st.metric("New files", f"{new:,}", border=True)
        st.metric("Extracted", f"{extracted:,}", border=True)
        st.metric("Failed", f"{failed + unreadable:,}", border=True)
        st.metric("Skipped", f"{len(result.skipped):,}", border=True,
                  help="Processed before, failed before (unless retried), or the same content as another file")
        st.metric("Rows written", f"{written:,}", border=True,
                  help=f"Document rows written to BigQuery, with {plural(relationships, 'relationship')}")
    if new:
        usage_summary(result)
    if result.skipped:
        with st.expander(f"Skipped files ({len(result.skipped):,})", icon=":material/skip_next:"):
            skipped = pd.DataFrame(result.skipped, columns=["Side", "File", "Reason"])
            skipped["Side"] = skipped["Side"].map(data.SIDES)
            st.dataframe(skipped, hide_index=True, height="content" if len(skipped) <= 10 else 360,
                         alt="The bucket files this run did not extract, and why")


def usage_summary(result: IngestResult) -> None:
    """The run's LiteLLM cost and tokens: totals, then per document."""
    usage = result.usage
    sent = sum(1 for f in result.file_usage if f.usage.calls)
    average = usage.cost_usd / sent if sent else 0.0
    st.markdown(":material/token: **LiteLLM usage of this run**")
    with st.container(horizontal=True):
        st.metric("Cost", usage.cost_usd, format=money_format(usage.cost_usd), border=True,
                  help="As the LiteLLM proxy reports it; a request that failed or timed out counts its worst-case "
                       "estimate")
        st.metric("Total tokens", usage.total_tokens, format="compact", border=True,
                  help=f"{usage.total_tokens:,} tokens: input and output")
        st.metric("Input tokens", usage.prompt_tokens, format="compact", border=True,
                  help=f"{usage.prompt_tokens:,} tokens: the prompts, the contract text and any scanned pages")
        st.metric("Output tokens", usage.completion_tokens, format="compact", border=True,
                  help=f"{usage.completion_tokens:,} tokens, including {usage.reasoning_tokens:,} reasoning tokens")
        st.metric("LLM calls", usage.calls, format="localized", border=True,
                  help="Requests sent to LiteLLM, retries included")
        st.metric("Cost per document", average, format=money_format(average), border=True,
                  help=f"Average over the {plural(sent, 'document')} sent to LiteLLM")
    if not result.file_usage:
        return
    with st.expander(f"Cost and tokens per document ({len(result.file_usage):,})", icon=":material/payments:"):
        table = pd.DataFrame({
            "Side": [data.SIDES[f.side] for f in result.file_usage],
            "File": [f.file_name for f in result.file_usage],
            "Status": [FILE_STATUS.get(f.status, f.status) for f in result.file_usage],
            "Cost": [f.usage.cost_usd for f in result.file_usage],
            "Input tokens": [f.usage.prompt_tokens for f in result.file_usage],
            "Output tokens": [f.usage.completion_tokens for f in result.file_usage],
            "Reasoning tokens": [f.usage.reasoning_tokens for f in result.file_usage],
            "Calls": [f.usage.calls for f in result.file_usage],
        })
        st.dataframe(
            table, hide_index=True, height="content" if len(table) <= 10 else 360,
            column_config={
                "File": st.column_config.TextColumn(width="large"),
                "Cost": st.column_config.NumberColumn(format="$%.4f"),
                **{name: st.column_config.NumberColumn(format="localized") for name in TOKEN_COLUMNS},
                "Reasoning tokens": st.column_config.NumberColumn(format="localized",
                                                                  help="Part of the output tokens"),
            },
            alt="The LiteLLM cost and tokens of each document this run extracted")
        if len(result.side_usage) > 1:
            st.caption(" · ".join(f"{data.SIDES[side]}: ${u.cost_usd:,.4f}, {u.total_tokens:,} tokens"
                                  for side, u in result.side_usage.items()))


def run_status(was_running: bool, tz: str) -> None:
    @st.fragment(run_every=POLL if was_running else None)
    def status() -> None:
        run = processing.current()
        if run is None:
            st.caption("No processing run since the app started.")
            return
        if run.running:
            live_status(run, tz)
        elif was_running:
            st.rerun(scope="app")  # the run just ended: redraw the page with its results and the buttons enabled
        else:
            run_summary(run, tz)
        with st.expander("Run log", icon=":material/receipt_long:"):
            st.code("\n".join(run.lines.copy()) or "No log lines yet.", language=None, wrap_lines=True,
                    height=320 if len(run.lines) > 12 else "content")
            st.caption(f"Full log: `{run.log_path}`")

    status()


def processing_card(target: documents.Bucket, waiting: pd.DataFrame | None, tz: str) -> None:
    settings = data.settings()
    ready = bool(settings.litellm_api_base and settings.litellm_api_key)
    run = processing.current()
    running = run is not None and run.running
    with st.container(border=True):
        card_header(
            "Processing",
            "Extracts the metadata of the new files in the bucket with LiteLLM, links their relationships and writes "
            "both to BigQuery. Documents processed before are skipped.",
        )
        if waiting is not None:
            counts = waiting["side"].value_counts()
            with st.container(horizontal=True, gap="xsmall"):
                for side, label in data.SIDES.items():
                    count = int(counts.get(side, 0))
                    st.badge(f"{count:,} {label.lower()} {'file' if count == 1 else 'files'} waiting",
                             icon=":material/schedule:", color="violet" if count else "gray")
        if not ready:
            st.warning("Set `LITELLM_API_BASE` and `LITELLM_API_KEY` in the project's `.env` file and restart the app.",
                       title="LiteLLM is not set up", icon=":material/key_off:")
        with st.container(horizontal=True, vertical_alignment="center"):
            retry = st.checkbox(
                "Retry documents that failed before", key=RETRY, disabled=running,
                help="Off: a document whose extraction failed keeps its Failed row and isn't sent to LiteLLM again. "
                     "On: it's extracted again, which costs LiteLLM credits.")
            st.space("stretch")
            st.caption(spend_text())
            if st.button("Start processing", type="primary", icon=":material/play_arrow:",
                         disabled=running or not ready,
                         help="A run is in progress" if running else "Process the new files in the bucket"):
                st.session_state.pop(RESULT, None)
                processing.start(target, retry_failed=retry)
                st.rerun()
        run_status(running, tz)


# ------------------------------------------------------------------ page
tz = components.display_tz()
components.page_header(
    "Manual upload",
    ":material/upload_file:",
    "Upload new sell-side and vendor contracts to Cloud Storage, then extract their metadata and relationships into "
    "BigQuery",
)
target = documents.bucket()
if target is None:
    st.info(
        "Set `CONTRACTS_BUCKET` in the project's `.env` file to a Cloud Storage location, such as "
        "`gs://my-bucket/contract-metadata`, and restart the app. Files are uploaded to its `seller_data/` and "
        "`vendor_data/` folders, so the signed-in account needs the Storage Object Creator and Storage Object Viewer "
        "roles on the bucket.",
        title="Uploads are not set up",
        icon=":material/cloud_off:",
    )
    st.stop()

latest = processing.current()
if latest is not None:
    processing.refresh_once(latest)
listed, list_error = bucket_listing(target)
docs, docs_error = processed_docs()
processed_ids = set(docs["document_id"]) if docs is not None else set()
if list_error:
    st.warning(f"Files already in the bucket can't be checked before the upload, but none is replaced. `{list_error}`",
               title="The bucket could not be listed", icon=":material/cloud_off:")
if docs_error:
    st.warning(f"Processed documents can't be marked before the upload; processing still skips them. `{docs_error}`",
               title="BigQuery could not be read", icon=":material/database:")

plans: dict[str, list[Check]] = {}
for column, (side, label) in zip(st.columns(2), data.SIDES.items()):
    with column:
        plans[side] = side_card(target, side, label, listed, processed_ids)

uploads = [(side, c.pick) for side, checks in plans.items() for c in checks if c.upload]
with st.container(horizontal=True, vertical_alignment="center"):
    clicked = st.button(f"Upload {plural(len(uploads), 'file')}" if uploads else "Upload", type="primary",
                        icon=":material/cloud_upload:", disabled=not uploads,
                        help=None if uploads else "Choose new contract files above first")
    st.caption(f"Files go to `{target.location}` in `seller_data/` or `vendor_data/`; a file already in the bucket "
               "is never replaced.")
if clicked:
    upload_all(target, uploads)
if st.session_state.get(RESULT):
    upload_summary(st.session_state[RESULT])

waiting = documents.queued(listed, docs) if docs is not None and not list_error else None
processing_card(target, waiting, tz)
