"""Pipeline steps for one side (seller or vendor), and the shared clients table.

extract  input files -> classify + extract with the LLM -> one result JSON per file in output/results/<side>/pending.
         Resumable: a file whose stored result is successful and up to date is skipped.
link     pending results -> the linker -> BigQuery (document table, document_relationships, document_hierarchy);
         loaded results move to output/results/<side>/loaded. A change to config/clients.json relinks every result.
         Then sync_clients writes the clients table (the registered clients plus the AUTO clients documents name).
"""
from __future__ import annotations

import logging
import threading
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .clients import ClientRegistry, client_rows
from .config import ALL_FIELDS, SideConfig
from .extractor import document_uuid, process_document, utcnow
from .linker import fingerprint, run_linker
from .llm import LiteLLMClient
from .prompts import field_set_of, prompt_version
from .store import BigQueryTableStore, LocalResultStore

log = logging.getLogger(__name__)

SUFFIXES = {".pdf", ".docx", ".doc", ".msg", ".tif", ".tiff", ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp"}


@dataclass(frozen=True)
class SourceFile:
    """A contract file to extract. name: its path relative to the side's folder, which sets its document_id; uri: where
    it is (file:/// or gs://), stored as gcs_uri; read: returns its bytes; md5: base64 MD5 of the content, if known."""
    name: str
    uri: str
    uploaded_at: str | None
    read: Callable[[], bytes] = field(repr=False, compare=False)
    size: int | None = None
    md5: str | None = None


def input_files(root: Path, only: str | None = None, limit: int | None = None) -> list[Path]:
    """Contract files under root (recursive, sorted). only: case-insensitive part of the path relative to root."""
    if not root.is_dir():
        raise FileNotFoundError(f"input folder not found: {root}")
    paths = sorted(p for p in root.rglob("*") if p.is_file() and p.suffix.lower() in SUFFIXES)
    if only:
        paths = [p for p in paths if only.lower() in p.relative_to(root).as_posix().lower()]
    return paths[:limit] if limit else paths


def local_files(root: Path, only: str | None = None, limit: int | None = None) -> list[SourceFile]:
    """input_files() as SourceFiles."""
    files = []
    for path in input_files(root, only, limit):
        stat = path.stat()
        files.append(SourceFile(path.relative_to(root).as_posix(), path.resolve().as_uri(),
                                datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(), path.read_bytes,
                                stat.st_size))
    return files


def is_up_to_date(prev: dict | None, field_set: str, first_page_only: bool) -> bool:
    """A stored successful result made with the current prompts and pages, for this or the full field set."""
    if not prev or prev.get("processing_status") != "SUCCESS":
        return False
    return prev.get("prompt_version") in {prompt_version(field_set, first_page_only),
                                          prompt_version(ALL_FIELDS, first_page_only)}


def _extract_one(cfg: SideConfig, file: SourceFile, results: LocalResultStore, llm: LiteLLMClient,
                 first_page_only: bool, force: bool) -> tuple[str, dict]:
    prev = results.get(cfg.side, document_uuid(cfg.side, file.name))
    if not force and is_up_to_date(prev, cfg.field_set, first_page_only):
        return "skipped", prev
    row, _ = process_document(cfg, file.read(), file.name, llm=llm, source_uri=file.uri, uploaded_at=file.uploaded_at,
                              first_page_only=first_page_only)
    results.put_pending(cfg.side, row)
    return row["processing_status"], row


def extract_files(cfg: SideConfig, files: list[SourceFile], results: LocalResultStore, llm: LiteLLMClient, *,
                  source: str, first_page_only: bool = True, workers: int = 4, force: bool = False,
                  cancel: threading.Event | None = None,
                  on_file: Callable[[SourceFile, str, dict], None] | None = None) -> Counter:
    """Extract the side's files (source: where they are, for the log). Returns counts per status: SUCCESS, FAILED
    (stored as a FAILED row), skipped, error (not stored, see the log) and cancelled: files not started because
    ``cancel`` was set. on_file(file, status, row) is called as each file ends."""
    counts: Counter = Counter()
    log.info("extract %s: %d files in %s (%s, field set %r), %d workers; spent so far $%.4f",
             cfg.side, len(files), source, "first page" if first_page_only else "all pages", cfg.field_set, workers,
             llm.ledger.spent)

    def work(file: SourceFile) -> tuple[str, dict | None]:
        if cancel is not None and cancel.is_set():
            return "cancelled", None
        try:
            return _extract_one(cfg, file, results, llm, first_page_only, force)
        except Exception as exc:  # e.g. an unreadable file: keep going with the other files
            log.exception("extract %s: %s", cfg.side, file.name)
            return "error", {"error_message": f"{type(exc).__name__}: {exc}"}

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(work, f): f for f in files}
        for fut in as_completed(futures):
            status, row = fut.result()
            counts[status] += 1
            row = row or {}
            if status in ("SUCCESS", "skipped"):
                detail = (f"{row.get('document_type') or '-':17} {row.get('execution_status') or '-':15} "
                          f"cites={len(row.get('cited_references') or [])}")
            else:
                detail = (row.get("error_message") or "")[:160]
            log.info("%-11s $%8.4f  %s  %s", status, llm.ledger.spent, detail, futures[fut].name)
            if on_file is not None:
                on_file(futures[fut], status, row)
    log.info("extract %s done: %s; spent $%.4f in total", cfg.side, dict(counts), llm.ledger.spent)
    return counts


def link_side(cfg: SideConfig, results: LocalResultStore, table: BigQueryTableStore, *, registry: ClientRegistry,
              reload: bool = False) -> dict:
    """Load the side's pending results into BigQuery. reload: first move every loaded result back to pending, e.g. to
    rebuild the tables after they were reset; this also happens when the client registry changed since the last run."""
    digest = registry.digest()
    with results.lock(cfg.side) as ok:
        if not ok:
            raise RuntimeError(f"another link run holds {results.root / cfg.side / 'linker.lock'} "
                               "(delete the file if no run is active)")
        if reload:
            log.info("link %s: %d loaded results queued for reload", cfg.side, results.requeue_loaded(cfg.side))
        elif results.get_state(cfg.side).get("client_registry") != digest:
            log.info("link %s: client registry changed (config/clients.json); %d loaded results queued for relinking",
                     cfg.side, results.requeue_loaded(cfg.side))
        # the linker writes only the columns of cfg's field set, so it must match the set the results were made with
        other = {field_set_of(r.get("prompt_version")) for _, r in results.list_pending(cfg.side, limit=None)}
        other.discard(cfg.field_set)
        if other:
            raise RuntimeError(f"{cfg.side}: pending results were extracted with field set(s) "
                               f"{sorted(map(str, other))}; link them with the same --fields, not {cfg.field_set!r}")
        stats = run_linker(cfg, results, table, registry=registry)
        results.set_state(cfg.side, client_registry=digest)
    log.info("link %s: %s", cfg.side, stats)
    return stats


def sync_clients(registry: ClientRegistry, table: BigQueryTableStore, cfgs: list[SideConfig]) -> dict:
    """Rewrite the changed rows of the clients table: every registered client, plus every unregistered client the
    documents of both sides refer to; clients nothing refers to any more are deleted."""
    current = table.fetch_clients()
    rows, warnings = client_rows(registry, table.client_references(cfgs), current)
    for w in warnings:
        log.warning("clients: %s", w)
    changed = [r for r in rows if fingerprint(r, ("updated_at",)) != fingerprint(current.get(r["client_id"]), ("updated_at",))]
    now = utcnow()
    for r in changed:
        r["updated_at"] = now
    removed = sorted(set(current) - {r["client_id"] for r in rows})
    table.write_clients(changed, removed)
    stats = {"clients": len(rows), "registered": sum(r["registered"] for r in rows), "written": len(changed),
             "deleted": len(removed), "warnings": len(warnings)}
    log.info("clients: %s", stats)
    return stats
