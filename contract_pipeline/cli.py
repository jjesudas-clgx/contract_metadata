"""Contract metadata pipeline: contracts -> LiteLLM (classify + extract) -> BigQuery -> reports.

Steps (default: all three, in this order):
  extract  read each file, classify it and extract its metadata with the LLM: by default every Job Aid field
           (seller 42, vendor 19) from the whole document (the Job Aid metadata prompts), plus the client name,
           identifiers and citations for linking from page 1, or up to the introduction when it starts on a later
           page (--pages). The files are read from the contracts bucket (CONTRACTS_BUCKET: <location>/<side>_data/),
           or from the local input folders with --source local. The results are kept in output/results/, so a rerun
           only processes new or changed files. LiteLLM spend is recorded in output/litellm_spend.json.
  link     load the new results into BigQuery: the document table of each side, document_relationships,
           document_hierarchy (contract families, one client each) and clients (config/clients.json plus the
           unregistered clients the documents name). Editing config/clients.json relinks every stored result.
  export   CSVs of the tables, family_trees.txt (per client) and summary.json in output/reports/.

Examples:
  python run_pipeline.py                                   # both sides: all fields, relationships from the introduction
  python run_pipeline.py --side vendor --only "Ntt Data" --limit 2
  python run_pipeline.py --fields relationship             # only the fields used for linking (cheaper)
  python run_pipeline.py --steps link,export               # load new results, refresh reports; no LLM calls
  python run_pipeline.py --steps link --reload             # reload every stored result (e.g. after a table reset)
Settings (LiteLLM key, BigQuery dataset, contracts bucket, input folders) come from .env; see .env.example.
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path

from . import PIPELINE_VERSION
from .clients import ClientRegistry
from .config import ALL_FIELDS, load_side
from .export import export_reports
from .ingest import Bucket, BucketReader, bucket_files
from .llm import LiteLLMClient, SpendLedger
from .pipeline import extract_files, link_side, local_files, sync_clients
from .settings import DEFAULT_ENV_FILE, Settings
from .store import BigQueryTableStore, LocalResultStore, bigquery_client, google_credentials

log = logging.getLogger("contract_pipeline")

SIDES = ("seller", "vendor")
STEPS = ("extract", "link", "export")
SOURCES = ("bucket", "local")


def _parse_args(argv) -> argparse.Namespace:
    ap = argparse.ArgumentParser(prog="run_pipeline.py", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--side", choices=[*SIDES, "both"], default="both")
    ap.add_argument("--steps", default=",".join(STEPS), help="comma-separated subset of: %(default)s")
    ap.add_argument("--pages", choices=["first", "all"], default="first",
                    help="pages the classification and linking extraction read: page 1 of each file, or up to its "
                         "introduction when that starts on a later page (default), or every page; the Job Aid metadata "
                         "call always reads every page")
    ap.add_argument("--fields", default=ALL_FIELDS,
                    help=f"field set from config/<side>.json 'field_sets' (e.g. relationship), or '{ALL_FIELDS}': every "
                         "Job Aid field, with the metadata call (default: %(default)s)")
    ap.add_argument("--source", choices=SOURCES,
                    help="extract: where the contract files are: the contracts bucket (CONTRACTS_BUCKET, "
                         "<location>/<side>_data/) or the local input folders (SELLER_INPUT_DIR, VENDOR_INPUT_DIR); "
                         "default: bucket when CONTRACTS_BUCKET is set, else local")
    ap.add_argument("--only", help="only files whose path (relative to the side's folder) contains this text")
    ap.add_argument("--limit", type=int, help="at most this many files per side")
    ap.add_argument("--workers", type=int, default=4, help="parallel LLM requests (default: %(default)s)")
    ap.add_argument("--reasoning-effort", help="LiteLLM reasoning_effort (default: LITELLM_REASONING_EFFORT or medium)")
    ap.add_argument("--force", action="store_true", help="re-extract files that already have an up-to-date result")
    ap.add_argument("--reload", action="store_true",
                    help="link: reload every stored result into BigQuery, not only new ones (e.g. after a table reset)")
    ap.add_argument("--env-file", type=Path, default=DEFAULT_ENV_FILE, help="default: %(default)s")
    args = ap.parse_args(argv)
    args.steps = [s.strip() for s in args.steps.split(",") if s.strip()]
    unknown = set(args.steps) - set(STEPS)
    if unknown or not args.steps:
        ap.error(f"--steps: unknown {sorted(unknown)}; choose from {', '.join(STEPS)}")
    if args.workers < 1 or (args.limit is not None and args.limit < 1):
        ap.error("--workers and --limit must be positive")
    return args


def _setup_logging(logs_dir: Path) -> Path:
    logs_dir.mkdir(parents=True, exist_ok=True)
    path = logs_dir / f"run_{datetime.now():%Y%m%d_%H%M%S}.log"
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%H:%M:%S"))
    logfile = logging.FileHandler(path, encoding="utf-8")
    logfile.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[console, logfile], force=True)
    for noisy in ("urllib3", "google", "requests"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    return path


def _extract(args, settings: Settings, cfgs: dict, sides: list[str], results: LocalResultStore,
             bucket: Bucket | None) -> bool:
    """Extract the sides' files from the contracts bucket, or from the local input folders when bucket is None.
    Returns False when files could not be processed."""
    ledger = SpendLedger(settings.ledger_path)
    llm = LiteLLMClient(settings.litellm_api_base, settings.litellm_api_key, ledger, model=settings.litellm_model,
                        reasoning_effort=args.reasoning_effort or settings.reasoning_effort,
                        transcript_dir=settings.transcripts_dir)
    reader = BucketReader(settings.bq_project, google_credentials(), bucket.name) if bucket else None
    before = ledger.total
    key_before = llm.key_info()
    ok = True
    for side in sides:
        if bucket and reader:
            folder = bucket.folder(side)
            files = bucket_files(reader, folder, args.only, args.limit)
            source = f"gs://{bucket.name}/{folder}"
        else:
            files = local_files(settings.input_dirs[side], args.only, args.limit)
            source = str(settings.input_dirs[side])
        counts = extract_files(cfgs[side], files, results, llm, source=source, first_page_only=args.pages == "first",
                               workers=args.workers, force=args.force)
        ok = ok and not counts["error"]
    key_after = llm.key_info()
    run = ledger.total - before
    snapshot = {"at": datetime.now(timezone.utc).isoformat(), "run_spent_usd": round(run.cost_usd, 6),
                "run_prompt_tokens": run.prompt_tokens, "run_completion_tokens": run.completion_tokens,
                "total_spent_usd": round(ledger.spent, 6), "calls": ledger.calls,
                "key_before": key_before, "key_after": key_after}
    with open(settings.output_dir / "key_spend_snapshots.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps(snapshot) + "\n")
    log.info("LiteLLM this run: %s; $%.4f and %d calls in total; shared key spend %s -> %s "
             "(includes other users of the key)", run, ledger.spent, ledger.calls,
             key_before.get("spend"), key_after.get("spend"))
    return ok


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    args = _parse_args(argv)
    settings = Settings.load(args.env_file)
    log_path = _setup_logging(settings.logs_dir)
    sides = list(SIDES) if args.side == "both" else [args.side]
    source = args.source or ("bucket" if settings.contracts_bucket else "local")
    log.info("contract pipeline %s: steps %s, sides %s, pages %s, fields %s%s; log %s", PIPELINE_VERSION,
             ",".join(args.steps), ",".join(sides), args.pages, args.fields,
             f", files from {source}" if "extract" in args.steps else "", log_path)
    try:
        cfgs = {side: load_side(side, args.fields) for side in SIDES}
        registry = ClientRegistry.load()
    except (ValueError, OSError) as exc:
        log.error("%s", exc)
        return 2
    bucket = None
    if "extract" in args.steps:
        if not (settings.litellm_api_base and settings.litellm_api_key):
            log.error("LITELLM_API_BASE and LITELLM_API_KEY must be set in %s or the environment (see .env.example)",
                      args.env_file)
            return 2
        if source == "bucket":
            bucket = Bucket.parse(settings.contracts_bucket)
            if bucket is None:
                log.error("--source bucket needs CONTRACTS_BUCKET set to gs://bucket or gs://bucket/folder (now %r)",
                          settings.contracts_bucket)
                return 2
        else:
            missing = [str(settings.input_dirs[s]) for s in sides if not settings.input_dirs[s].is_dir()]
            if missing:
                log.error("input folder not found: %s (set SELLER_INPUT_DIR / VENDOR_INPUT_DIR)", ", ".join(missing))
                return 2
    results = LocalResultStore(settings.results_dir)
    ok = True
    try:
        if "extract" in args.steps:
            ok = _extract(args, settings, cfgs, sides, results, bucket)
        if "link" in args.steps or "export" in args.steps:
            client = bigquery_client(settings.bq_project, settings.bq_location)
            if "link" in args.steps:
                table = BigQueryTableStore(client, settings.bq_dataset)
                for side in sides:
                    link_side(cfgs[side], results, table, registry=registry, reload=args.reload)
                sync_clients(registry, table, list(cfgs.values()))
            if "export" in args.steps:
                summary = export_reports(client, settings.bq_dataset, cfgs, settings.reports_dir)
                log.info("reports in %s: documents %s, failed %s, without a client %s, relationships %d, "
                         "families with children %s", settings.reports_dir, summary["documents"], summary["failed"],
                         summary["documents_without_client"], sum(summary["relationships"].values()),
                         summary["families_with_children"])
    except KeyboardInterrupt:
        log.error("interrupted")
        return 130
    except Exception:
        log.exception("pipeline failed")
        return 1
    return 0 if ok else 1
