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
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

from .clients import ClientRegistry, client_rows
from .config import ALL_FIELDS, SideConfig
from .extractor import document_uuid, process_document, utcnow
from .linker import fingerprint, run_linker
from .llm import BudgetExceeded, LiteLLMClient
from .prompts import field_set_of, prompt_version
from .store import BigQueryTableStore, LocalResultStore

log = logging.getLogger(__name__)

SUFFIXES = {".pdf", ".docx", ".doc"}


def input_files(root: Path, only: str | None = None, limit: int | None = None) -> list[Path]:
    """Contract files under root (recursive, sorted). only: case-insensitive part of the path relative to root."""
    if not root.is_dir():
        raise FileNotFoundError(f"input folder not found: {root}")
    paths = sorted(p for p in root.rglob("*") if p.is_file() and p.suffix.lower() in SUFFIXES)
    if only:
        paths = [p for p in paths if only.lower() in p.relative_to(root).as_posix().lower()]
    return paths[:limit] if limit else paths


def is_up_to_date(prev: dict | None, field_set: str, first_page_only: bool) -> bool:
    """A stored successful result made with the current prompts and pages, for this or the full field set."""
    if not prev or prev.get("processing_status") != "SUCCESS":
        return False
    return prev.get("prompt_version") in {prompt_version(field_set, first_page_only),
                                          prompt_version(ALL_FIELDS, first_page_only)}


def _extract_one(cfg: SideConfig, input_dir: Path, path: Path, results: LocalResultStore, llm: LiteLLMClient,
                 first_page_only: bool, force: bool) -> tuple[str, dict]:
    rel = path.relative_to(input_dir).as_posix()
    prev = results.get(cfg.side, document_uuid(cfg.side, rel))
    if not force and is_up_to_date(prev, cfg.field_set, first_page_only):
        return "skipped", prev
    data = path.read_bytes()
    uploaded = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat()
    row, _ = process_document(cfg, data, rel, llm=llm, source_uri=path.resolve().as_uri(), uploaded_at=uploaded,
                              first_page_only=first_page_only)
    results.put_pending(cfg.side, row)
    return row["processing_status"], row


def extract_side(cfg: SideConfig, input_dir: Path, results: LocalResultStore, llm: LiteLLMClient, *,
                 first_page_only: bool = True, only: str | None = None, limit: int | None = None, workers: int = 4,
                 force: bool = False) -> Counter:
    """Extract every input file of the side. Returns counts per status: SUCCESS, FAILED (stored as a FAILED row),
    skipped, error (not stored, see the log), budget_stop and not_started (the budget cap stopped the run)."""
    paths = input_files(input_dir, only, limit)
    stop = threading.Event()
    counts: Counter = Counter()
    log.info("extract %s: %d files in %s (%s, field set %r), %d workers; budget $%.2f, spent so far $%.4f",
             cfg.side, len(paths), input_dir, "first page" if first_page_only else "all pages", cfg.field_set, workers,
             llm.ledger.cap, llm.ledger.spent)

    def work(path: Path) -> tuple[str, dict | None]:
        if stop.is_set():
            return "not_started", None
        try:
            return _extract_one(cfg, input_dir, path, results, llm, first_page_only, force)
        except BudgetExceeded as exc:
            stop.set()
            return "budget_stop", {"error_message": str(exc)}
        except Exception as exc:  # e.g. an unreadable file: keep going with the other files
            log.exception("extract %s: %s", cfg.side, path)
            return "error", {"error_message": f"{type(exc).__name__}: {exc}"}

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(work, p): p for p in paths}
        for fut in as_completed(futures):
            status, row = fut.result()
            counts[status] += 1
            row = row or {}
            if status in ("SUCCESS", "skipped"):
                detail = (f"{row.get('document_type') or '-':17} {row.get('execution_status') or '-':15} "
                          f"cites={len(row.get('cited_references') or [])}")
            else:
                detail = (row.get("error_message") or "")[:160]
            log.info("%-11s $%8.4f  %s  %s", status, llm.ledger.spent, detail,
                     futures[fut].relative_to(input_dir).as_posix())
    log.info("extract %s done: %s; spent $%.4f of $%.2f", cfg.side, dict(counts), llm.ledger.spent, llm.ledger.cap)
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
