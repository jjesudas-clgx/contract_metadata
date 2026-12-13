"""Process the contract files uploaded to the contracts bucket (CONTRACTS_BUCKET), as the UI's manual upload mode does.

Each side's files are in its own folder of the bucket, such as gs://<bucket>/<prefix>seller_data/. A run:
  1. lists the files and keeps only the new ones. A file is skipped when its document (side + path relative to the
     folder, which sets the document_id) is already in BigQuery or has a stored result, or when a processed file of the
     same side has the same content (MD5). Documents whose extraction failed are retried only with retry_failed;
  2. extracts their metadata with LiteLLM, as `python run_pipeline.py --steps extract` does;
  3. links the new results into BigQuery (document tables, document_relationships, document_hierarchy) and refreshes
     the clients table, as `--steps link` does.
"""
from __future__ import annotations

import logging
import re
import threading
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from pathlib import PurePosixPath

from .clients import ClientRegistry
from .config import ALL_FIELDS, load_side
from .extractor import document_uuid
from .llm import LiteLLMClient, SpendLedger, Usage
from .pipeline import SUFFIXES, SourceFile, extract_files, link_side, sync_clients
from .settings import Settings
from .store import BigQueryTableStore, LocalResultStore, bigquery_client, google_credentials

log = logging.getLogger(__name__)

SIDES = ("seller", "vendor")
PROCESSED = "Already processed"
FAILED_BEFORE = "Failed before (not retried)"
SAME_CONTENT = "Same content as {}"


@dataclass
class Progress:
    """What a run is doing: written by the run's threads, read from another thread (a UI) with snapshot()."""
    phase: str = "Starting"
    total: int = 0
    done: int = 0
    counts: Counter = field(default_factory=Counter)
    usage: Usage = field(default_factory=Usage)  # LiteLLM consumption of the run so far
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def update(self, **values) -> None:
        with self._lock:
            for name, value in values.items():
                setattr(self, name, value)

    def file_done(self, status: str, usage: Usage) -> None:
        with self._lock:
            self.done += 1
            self.counts[status] += 1
            self.usage = usage

    def snapshot(self) -> dict:
        with self._lock:
            return {"phase": self.phase, "total": self.total, "done": self.done, "counts": dict(self.counts),
                    "usage": self.usage}


@dataclass(frozen=True)
class FileUsage:
    """The LiteLLM consumption of one file of a run."""
    side: str
    file_name: str
    status: str  # extract_files() status: SUCCESS, FAILED, error or skipped
    usage: Usage


@dataclass
class IngestResult:
    files: dict[str, int] = field(default_factory=dict)  # side -> contract files in its bucket folder
    new: dict[str, int] = field(default_factory=dict)  # side -> files selected for extraction
    skipped: list[tuple[str, str, str]] = field(default_factory=list)  # (side, file name, reason)
    extracted: dict[str, Counter] = field(default_factory=dict)  # side -> extract_files() counts
    linked: dict[str, dict] = field(default_factory=dict)  # side -> link_side() stats
    clients: dict | None = None  # sync_clients() stats
    usage: Usage = field(default_factory=Usage)  # LiteLLM consumption of this run: cost, calls, tokens
    side_usage: dict[str, Usage] = field(default_factory=dict)  # side -> its part of usage
    file_usage: list[FileUsage] = field(default_factory=list)  # each extracted file's part, by side and file name
    stopped: str | None = None  # "cancelled" when the extraction stopped early


_BUCKET = re.compile(r"gs://([a-z0-9][a-z0-9._-]{1,220}[a-z0-9])(?:/(.*))?")


@dataclass(frozen=True)
class Bucket:
    """The contracts bucket (CONTRACTS_BUCKET): each side's files are in <prefix><side>_data/, as <file name>."""
    name: str
    prefix: str  # '' or 'folder/'

    @classmethod
    def parse(cls, location: str | None) -> Bucket | None:
        """gs://bucket or gs://bucket/folder; None when location is empty or not a gs:// location."""
        found = _BUCKET.fullmatch((location or "").strip())
        if not found:
            return None
        prefix = (found.group(2) or "").strip("/")
        return cls(found.group(1), f"{prefix}/" if prefix else "")

    def folder(self, side: str) -> str:
        return f"{self.prefix}{side}_data/"

    def object_name(self, side: str, file_name: str) -> str:
        return f"{self.folder(side)}{file_name}"

    def uri(self, side: str, file_name: str) -> str:
        return f"gs://{self.name}/{self.object_name(side, file_name)}"

    @property
    def location(self) -> str:
        return f"gs://{self.name}/{self.prefix}"


class BucketReader:
    """Lists and reads the bucket's objects, with one storage client per thread (the workers download in parallel)."""

    def __init__(self, project: str, credentials, bucket: str):
        self.project = project
        self.credentials = credentials
        self.bucket = bucket
        self._local = threading.local()

    def client(self):
        client = getattr(self._local, "client", None)
        if client is None:
            from google.cloud import storage

            client = self._local.client = storage.Client(project=self.project, credentials=self.credentials)
        return client

    def read(self, name: str, generation: int | None) -> bytes:
        return self.client().bucket(self.bucket).blob(name, generation=generation).download_as_bytes()


def bucket_files(reader: BucketReader, folder: str, only: str | None = None,
                 limit: int | None = None) -> list[SourceFile]:
    """The contract files under gs://<bucket>/<folder> (recursive, sorted), named by their path relative to folder.
    only: case-insensitive part of that path; limit: at most this many files (as pipeline.input_files does)."""
    files = []
    for blob in reader.client().list_blobs(reader.bucket, prefix=folder):
        name = blob.name[len(folder):]
        if not name or name.endswith("/") or PurePosixPath(name).suffix.lower() not in SUFFIXES:
            continue
        if only and only.lower() not in name.lower():
            continue
        created = blob.time_created
        files.append(SourceFile(name, f"gs://{reader.bucket}/{blob.name}", created.isoformat() if created else None,
                                partial(reader.read, blob.name, blob.generation), blob.size, blob.md5_hash))
    files.sort(key=lambda f: f.name)
    return files[:limit] if limit else files


def select_new(side: str, files: list[SourceFile], known: Callable[[str], str | None], *,
               retry_failed: bool = False) -> tuple[list[SourceFile], list[tuple[SourceFile, str]]]:
    """Split a side's files into the ones to extract and the skipped ones, with the reason. known(document_id): the
    processing_status the document already has (SUCCESS, FAILED), or None for a new document."""
    status = {f.name: known(document_uuid(side, f.name)) for f in files}
    same: dict[str, str] = {}  # md5 -> the first processed or selected file with that content
    for f in files:
        if f.md5 and status[f.name] == "SUCCESS":
            same.setdefault(f.md5, f.name)
    todo: list[SourceFile] = []
    skipped: list[tuple[SourceFile, str]] = []
    for f in files:
        if status[f.name] == "SUCCESS":
            skipped.append((f, PROCESSED))
        elif status[f.name] and not retry_failed:
            skipped.append((f, FAILED_BEFORE))
        elif f.md5 and f.md5 in same:
            skipped.append((f, SAME_CONTENT.format(same[f.md5])))
        else:
            todo.append(f)
            if f.md5:
                same.setdefault(f.md5, f.name)
    return todo, skipped


def run_ingest(settings: Settings, bucket: str, folders: dict[str, str], *, retry_failed: bool = False,
               workers: int = 4, progress: Progress | None = None,
               cancel: threading.Event | None = None) -> IngestResult:
    """Extract the new files of gs://<bucket>/<folders[side]> and link them into BigQuery (see the module docstring).
    cancel: stop starting new files; the files already extracted are still linked."""
    progress = progress or Progress()
    result = IngestResult()
    cfgs = {side: load_side(side, ALL_FIELDS) for side in SIDES}
    registry = ClientRegistry.load()
    results = LocalResultStore(settings.results_dir)
    credentials = google_credentials()

    progress.update(phase="Checking BigQuery for processed documents")
    table = BigQueryTableStore(bigquery_client(settings.bq_project, settings.bq_location, credentials),
                               settings.bq_dataset)
    processed = {side: table.document_status(cfgs[side]) for side in folders}

    progress.update(phase="Listing the files in the bucket")
    reader = BucketReader(settings.bq_project, credentials, bucket)
    todo: dict[str, list[SourceFile]] = {}
    for side, folder in folders.items():
        def known(doc_id: str, side: str = side) -> str | None:
            statuses = {processed[side].get(doc_id), (results.get(side, doc_id) or {}).get("processing_status")}
            return "SUCCESS" if "SUCCESS" in statuses else next((s for s in statuses if s), None)

        files = bucket_files(reader, folder)
        todo[side], skipped = select_new(side, files, known, retry_failed=retry_failed)
        result.files[side], result.new[side] = len(files), len(todo[side])
        result.skipped += [(side, f.name, reason) for f, reason in skipped]
        log.info("bucket %s: %d files in gs://%s/%s, %d new, %d skipped", side, len(files), bucket, folder,
                 len(todo[side]), len(skipped))

    total = sum(len(files) for files in todo.values())
    progress.update(total=total)
    if total:
        if not (settings.litellm_api_base and settings.litellm_api_key):
            raise RuntimeError("LITELLM_API_BASE and LITELLM_API_KEY must be set in .env or the environment "
                               "(see .env.example)")
        ledger = SpendLedger(settings.ledger_path)
        llm = LiteLLMClient(settings.litellm_api_base, settings.litellm_api_key, ledger, model=settings.litellm_model,
                            reasoning_effort=settings.reasoning_effort, transcript_dir=settings.transcripts_dir)
        start = ledger.total
        for side, files in todo.items():
            if not files:
                continue
            progress.update(phase=f"Extracting the {side} contracts with LiteLLM")
            ended: dict[str, str] = {}

            def file_done(file: SourceFile, status: str, _row: dict, ended: dict[str, str] = ended) -> None:
                ended[file.name] = status
                progress.file_done(status, ledger.total - start)

            side_start = ledger.total
            result.extracted[side] = extract_files(
                cfgs[side], files, results, llm, source=f"gs://{bucket}/{folders[side]}", workers=workers,
                cancel=cancel, on_file=file_done)
            result.side_usage[side] = ledger.total - side_start
            spent = ledger.take_files()
            result.file_usage += [FileUsage(side, name, status, spent.get(name, Usage()))
                                  for name, status in sorted(ended.items()) if status != "cancelled"]
        result.usage = ledger.total - start
        if any(c["cancelled"] for c in result.extracted.values()):
            result.stopped = "cancelled"

    for side, cfg in cfgs.items():
        if results.list_pending(side, limit=1):
            progress.update(phase=f"Linking the {side} documents in BigQuery")
            result.linked[side] = link_side(cfg, results, table, registry=registry)
    if result.linked:
        progress.update(phase="Updating the clients table")
        result.clients = sync_clients(registry, table, list(cfgs.values()))
    progress.update(phase="Done")
    log.info("ingest done: %d new of %s files, extracted %s, linked %s; LiteLLM %s%s", total, result.files,
             {side: dict(c) for side, c in result.extracted.items()}, sorted(result.linked), result.usage,
             f", stopped ({result.stopped})" if result.stopped else "")
    return result
