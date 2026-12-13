"""Manual upload mode's background run: extract the new files of the contracts bucket and link them into BigQuery.

The run is contract_pipeline.ingest.run_ingest on its own thread, so it carries on while people use the app. One run
at a time for the whole app: every session sees the same run, so overlapping runs can't process a file twice. The
run's log goes to output/logs/ui_ingest_<time>.log, and its last lines are kept for the page.
"""
from __future__ import annotations

import logging
import threading
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import streamlit as st

from core import data, documents
from contract_pipeline.ingest import IngestResult, Progress, run_ingest  # noqa: E402 - core.data sets sys.path
from contract_pipeline.settings import Settings  # noqa: E402

LOG_LINES = 300
_LOGGER = "contract_pipeline"


@dataclass
class Run:
    started_at: datetime
    log_path: Path
    retry_failed: bool
    progress: Progress = field(default_factory=Progress)
    cancel: threading.Event = field(default_factory=threading.Event)
    lines: deque[str] = field(default_factory=lambda: deque(maxlen=LOG_LINES))
    result: IngestResult | None = None
    error: str | None = None
    finished_at: datetime | None = None
    refreshed: bool = False  # the app's caches were cleared after the run

    @property
    def running(self) -> bool:
        return self.finished_at is None


class _Lines(logging.Handler):
    def __init__(self, lines: deque[str]):
        super().__init__(logging.INFO)
        self.lines = lines

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.lines.append(self.format(record))
        except Exception:  # noqa: BLE001 - logging must never break the run
            self.handleError(record)


class _Runs:
    def __init__(self):
        self.lock = threading.Lock()
        self.current: Run | None = None


@st.cache_resource(show_spinner=False)
def _runs() -> _Runs:
    return _Runs()


def current() -> Run | None:
    """The app's latest run: running or finished, or None before the first one."""
    return _runs().current


def start(target: documents.Bucket, *, retry_failed: bool) -> Run:
    """Start a run over the bucket's side folders, unless one is running already; returns the current run."""
    runs = _runs()
    with runs.lock:
        if runs.current is not None and runs.current.running:
            return runs.current
        settings = data.settings()
        now = datetime.now(timezone.utc)
        run = Run(started_at=now, retry_failed=retry_failed,
                  log_path=settings.logs_dir / f"ui_ingest_{now.astimezone():%Y%m%d_%H%M%S}.log")
        folders = {side: target.folder(side) for side in data.SIDES}
        threading.Thread(target=_work, args=(run, settings, target.name, folders), name="contract-ingest",
                         daemon=True).start()
        runs.current = run
    return run


def refresh_once(run: Run) -> None:
    """After a run, read BigQuery and the bucket again (once for the whole app) so every page shows the new data."""
    if not run.running and not run.refreshed:
        run.refreshed = True
        data.refresh()
        documents.bucket_files.clear()


def _work(run: Run, settings: Settings, bucket: str, folders: dict[str, str]) -> None:
    logger = logging.getLogger(_LOGGER)
    lines = _Lines(run.lines)
    lines.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%H:%M:%S"))
    handlers: list[logging.Handler] = [lines]
    try:
        run.log_path.parent.mkdir(parents=True, exist_ok=True)
        logfile = logging.FileHandler(run.log_path, encoding="utf-8")
        logfile.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s"))
        handlers.append(logfile)
    except OSError:
        pass  # the page still shows the log
    level = logger.level
    for handler in handlers:
        logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    try:
        logger.info("manual upload processing: %s, retry failed documents: %s",
                    ", ".join(f"gs://{bucket}/{folder}" for folder in folders.values()),
                    "yes" if run.retry_failed else "no")
        run.result = run_ingest(settings, bucket, folders, retry_failed=run.retry_failed, progress=run.progress,
                                cancel=run.cancel)
    except Exception as error:  # noqa: BLE001 - the page reports any failure
        logger.exception("processing failed")
        run.error = f"{type(error).__name__}: {error}"
    finally:
        for handler in handlers:
            logger.removeHandler(handler)
            handler.close()
        logger.setLevel(level)
        run.finished_at = datetime.now(timezone.utc)
