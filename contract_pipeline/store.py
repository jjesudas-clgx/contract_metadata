"""Storage adapters.

LocalResultStore:   stage-1 results, one JSON per document in <root>/<side>/{pending,loaded}/<document_id>.json. The
                    linker loads the pending results into BigQuery and moves them to loaded. <root>/<side>/state.json
                    records what the loaded results were linked with (the client registry digest).
BigQueryTableStore: the per-side document table and the shared document_relationships, document_hierarchy, clients and
                    review_decisions tables. Writes are one load into a _staging_* table + one MERGE per table per
                    batch; the staging table is dropped right after, so only the real tables stay in the dataset.
                    review_decisions is append-only (one load job per write).
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import time
from contextlib import contextmanager
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from .config import SideConfig
from .schema import (CLIENT_TABLE, HIERARCHY_TABLE, RELATIONSHIP_TABLE, REVIEW_TABLE, bq_json_schema, client_columns,
                     client_json_schema, hierarchy_columns, hierarchy_json_schema, relationship_columns,
                     relationship_json_schema, review_decision_json_schema, table_columns)

log = logging.getLogger(__name__)

_BASE_SQL = ("EXISTS (SELECT 1 FROM UNNEST(@bases) AS b "
             "WHERE t.counterparty_key = b OR STARTS_WITH(t.counterparty_key, CONCAT(b, ' ')) "
             "OR EXISTS (SELECT 1 FROM UNNEST(t.counterparty_aliases) AS a WHERE a = b OR STARTS_WITH(a, CONCAT(b, ' '))))")
_IDS_SQL = ("EXISTS (SELECT 1 FROM UNNEST(ARRAY_CONCAT(t.identifiers.agreement_numbers, "
            "t.identifiers.docusign_envelope_ids, t.identifiers.other_ids)) AS x WHERE x IN UNNEST(@ids))")


def plain(v):
    """BigQuery row values -> JSON-safe values in the same shape the pipeline writes."""
    if isinstance(v, dict):
        return {k: plain(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [plain(x) for x in v]
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    if isinstance(v, Decimal):
        return format(v.normalize(), "f")
    return v


# ------------------------------------------------------------------ result stores
class LocalResultStore:
    def __init__(self, root: str | Path):
        self.root = Path(root)

    def _path(self, side, state, name) -> Path:
        p = self.root / side / state / name
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    def get(self, side, doc_id):
        """The stored stage-1 result of a document (pending or loaded), or None."""
        for state in ("pending", "loaded"):
            p = self.root / side / state / f"{doc_id}.json"
            if p.exists():
                return json.loads(p.read_text(encoding="utf-8"))
        return None

    def put_pending(self, side, row):
        self._path(side, "pending", f"{row['document_id']}.json").write_text(json.dumps(row, default=str), encoding="utf-8")

    def list_pending(self, side, limit=1000):
        d = self.root / side / "pending"
        files = sorted(d.glob("*.json"))[:limit] if d.exists() else []
        return [((f, f.stat().st_mtime_ns), json.loads(f.read_text(encoding="utf-8"))) for f in files]

    def mark_loaded(self, side, handles):
        for f, mtime in handles:
            if f.exists() and f.stat().st_mtime_ns == mtime:  # rewritten meanwhile -> keep for the next run
                os.replace(f, self._path(side, "loaded", f.name))

    def requeue_loaded(self, side) -> int:
        """Move loaded results back to pending (a newer pending result of the same document wins)."""
        d = self.root / side / "loaded"
        moved = 0
        for f in sorted(d.glob("*.json")) if d.exists() else []:
            target = self._path(side, "pending", f.name)
            if not target.exists():
                os.replace(f, target)
                moved += 1
        return moved

    def get_state(self, side) -> dict:
        p = self.root / side / "state.json"
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}

    def set_state(self, side, **values) -> None:
        p = self._path(side, "", "state.json")
        tmp = p.with_name("state.json.tmp")
        tmp.write_text(json.dumps({**self.get_state(side), **values}, indent=1), encoding="utf-8")
        os.replace(tmp, p)

    @contextmanager
    def lock(self, side, ttl_seconds=3600):
        p = self._path(side, "", "linker.lock")
        if p.exists() and time.time() - p.stat().st_mtime > ttl_seconds:
            p.unlink(missing_ok=True)
        try:
            fd = os.open(p, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            yield False
            return
        os.close(fd)
        try:
            yield True
        finally:
            p.unlink(missing_ok=True)


# ------------------------------------------------------------------ table stores
def google_credentials():
    """The first Google credentials that work: GOOGLE_OAUTH_ACCESS_TOKEN, Application Default Credentials
    (gcloud auth application-default login), then the gcloud CLI user (gcloud auth print-access-token)."""
    import google.auth
    from google.auth.exceptions import GoogleAuthError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    token = os.environ.get("GOOGLE_OAUTH_ACCESS_TOKEN")
    if token:
        return Credentials(token)
    try:
        creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        creds.refresh(Request())
        return creds
    except GoogleAuthError as exc:
        log.info("Application Default Credentials not usable (%s); using the gcloud CLI login",
                 str(exc).splitlines()[0][:200])
        return Credentials(_gcloud_token())


def bigquery_client(project: str, location: str | None = None, credentials=None):
    """BigQuery client with the given credentials, or google_credentials()."""
    from google.cloud import bigquery

    return bigquery.Client(project=project, credentials=credentials or google_credentials(), location=location)


def _gcloud_token() -> str:
    gcloud = shutil.which("gcloud") or shutil.which("gcloud.cmd")
    if not gcloud:
        raise RuntimeError("No Google credentials: run `gcloud auth application-default login`, or set "
                           "GOOGLE_OAUTH_ACCESS_TOKEN.")
    out = subprocess.run([gcloud, "auth", "print-access-token"], capture_output=True, text=True)
    if out.returncode != 0 or not out.stdout.strip():
        raise RuntimeError(f"`gcloud auth print-access-token` failed (run `gcloud auth login`): {out.stderr.strip()[:500]}")
    return out.stdout.strip()


class BigQueryTableStore:
    def __init__(self, client, dataset: str):
        from google.cloud import bigquery

        self.bigquery = bigquery
        self.client = client
        self.dataset = dataset

    def _ref(self, name):
        return f"{self.client.project}.{self.dataset}.{name}"

    def document_status(self, cfg: SideConfig) -> dict[str, str]:
        """document_id -> processing_status of every document of the side."""
        sql = f"SELECT document_id, processing_status FROM `{self._ref(cfg.table)}`"
        return {r["document_id"]: r["processing_status"] for r in self.client.query(sql).result()}

    def fetch_related(self, cfg: SideConfig, bases, ids, document_ids=(), client_ids=()):
        """Documents matching the group (ids, clients, counterparty bases, identifiers) plus every document in their
        families (same root_document_id in document_hierarchy), in one query."""
        bq = self.bigquery
        sql = (f"WITH matched AS (\n"
               f"  SELECT t.document_id FROM `{self._ref(cfg.table)}` AS t\n"
               f"  WHERE t.document_id IN UNNEST(@document_ids)\n     OR t.client_id IN UNNEST(@client_ids)\n"
               f"     OR {_BASE_SQL}\n     OR {_IDS_SQL}\n"
               f"), family AS (\n"
               f"  SELECT f.document_id\n"
               f"  FROM `{self._ref(HIERARCHY_TABLE)}` AS h\n"
               f"  JOIN `{self._ref(HIERARCHY_TABLE)}` AS f ON f.side = h.side AND f.root_document_id = h.root_document_id\n"
               f"  WHERE h.side = @side AND h.document_id IN (SELECT document_id FROM matched)\n"
               f")\n"
               f"SELECT t.* FROM `{self._ref(cfg.table)}` AS t\n"
               f"WHERE t.document_id IN (SELECT document_id FROM matched)\n"
               f"   OR t.document_id IN (SELECT document_id FROM family)")
        params = [bq.ArrayQueryParameter("document_ids", "STRING", list(document_ids)),
                  bq.ArrayQueryParameter("client_ids", "STRING", list(client_ids)),
                  bq.ArrayQueryParameter("bases", "STRING", list(bases)),
                  bq.ArrayQueryParameter("ids", "STRING", list(ids)),
                  bq.ScalarQueryParameter("side", "STRING", cfg.side)]
        job = self.client.query(sql, job_config=bq.QueryJobConfig(query_parameters=params))
        return [plain(dict(r.items())) for r in job.result()]

    def _load_and_merge(self, target, staging, api_schema, cols, key, rows, when_not_matched_by_source="", params=()):
        """One load job into a staging table (WRITE_TRUNCATE) + one MERGE: idempotent and inside BigQuery's DML limits.
        The staging table is dropped afterwards, also when the MERGE fails (the pending results are the source of truth)."""
        bq = self.bigquery
        payload = [{c: r.get(c) for c in cols} for r in rows]
        try:
            self.client.load_table_from_json(payload, staging, job_config=bq.LoadJobConfig(
                schema=[bq.SchemaField.from_api_repr(c) for c in api_schema], write_disposition="WRITE_TRUNCATE")).result()
            merge = (f"MERGE `{target}` T USING `{staging}` S ON T.{key} = S.{key}\n"
                     f"WHEN MATCHED THEN UPDATE SET {', '.join(f'`{c}` = S.`{c}`' for c in cols if c != key)}\n"
                     f"WHEN NOT MATCHED THEN INSERT ({', '.join(f'`{c}`' for c in cols)}) "
                     f"VALUES ({', '.join(f'S.`{c}`' for c in cols)})" + when_not_matched_by_source)
            self.client.query(merge, job_config=bq.QueryJobConfig(query_parameters=list(params))).result()
        finally:
            try:
                self.client.delete_table(staging, not_found_ok=True)
            except Exception as exc:  # cleanup only: a failed drop must not fail (or mask) the write itself
                log.warning("could not drop staging table %s: %s", staging, exc)

    def upsert(self, cfg: SideConfig, rows):
        if rows:
            self._load_and_merge(self._ref(cfg.table), self._ref(f"_staging_{cfg.table}"), bq_json_schema(cfg),
                                 [c["name"] for c in table_columns(cfg)], "document_id", rows)

    def fetch_relationships(self, cfg: SideConfig, document_ids):
        bq = self.bigquery
        sql = (f"SELECT * FROM `{self._ref(RELATIONSHIP_TABLE)}`\n"
               "WHERE side = @side AND from_document_id IN UNNEST(@document_ids)")
        params = [bq.ScalarQueryParameter("side", "STRING", cfg.side),
                  bq.ArrayQueryParameter("document_ids", "STRING", list(document_ids))]
        job = self.client.query(sql, job_config=bq.QueryJobConfig(query_parameters=params))
        return [plain(dict(r.items())) for r in job.result()]

    def write_relationships(self, cfg: SideConfig, links, removed_ids=()):
        """Upsert changed links and delete removed ones in one MERGE. The staging table is per side, so the seller and
        vendor linkers never overwrite each other's staged rows."""
        if not links and not removed_ids:
            return
        bq = self.bigquery
        target = self._ref(RELATIONSHIP_TABLE)
        removed = bq.ArrayQueryParameter("removed_ids", "STRING", sorted(removed_ids))
        if not links:
            self.client.query(f"DELETE FROM `{target}` WHERE relationship_id IN UNNEST(@removed_ids)",
                              job_config=bq.QueryJobConfig(query_parameters=[removed])).result()
            return
        self._load_and_merge(target, self._ref(f"_staging_{RELATIONSHIP_TABLE}_{cfg.side}"), relationship_json_schema(),
                             [c["name"] for c in relationship_columns()], "relationship_id", links,
                             "\nWHEN NOT MATCHED BY SOURCE AND T.relationship_id IN UNNEST(@removed_ids) THEN DELETE",
                             [removed])

    def fetch_hierarchy(self, cfg: SideConfig, document_ids):
        bq = self.bigquery
        sql = (f"SELECT * FROM `{self._ref(HIERARCHY_TABLE)}`\n"
               "WHERE side = @side AND document_id IN UNNEST(@document_ids)")
        params = [bq.ScalarQueryParameter("side", "STRING", cfg.side),
                  bq.ArrayQueryParameter("document_ids", "STRING", list(document_ids))]
        job = self.client.query(sql, job_config=bq.QueryJobConfig(query_parameters=params))
        return [plain(dict(r.items())) for r in job.result()]

    def write_hierarchy(self, cfg: SideConfig, rows):
        """Upsert changed hierarchy rows in one MERGE (per-side staging table). Rows are never deleted: every document
        keeps exactly one."""
        if rows:
            self._load_and_merge(self._ref(HIERARCHY_TABLE), self._ref(f"_staging_{HIERARCHY_TABLE}_{cfg.side}"),
                                 hierarchy_json_schema(), [c["name"] for c in hierarchy_columns()], "document_id", rows)

    def client_references(self, cfgs) -> list[tuple]:
        """(client_id, client_match, client_name, number of documents) over the document tables of cfgs."""
        union = "\n  UNION ALL\n  ".join(f"SELECT client_id, client_match, client_name FROM `{self._ref(c.table)}`"
                                         for c in cfgs)
        sql = (f"SELECT client_id, client_match, client_name, COUNT(*) AS documents\nFROM (\n  {union}\n)\n"
               "WHERE client_id IS NOT NULL\nGROUP BY client_id, client_match, client_name")
        return [(r["client_id"], r["client_match"], r["client_name"], r["documents"]) for r in self.client.query(sql).result()]

    def fetch_clients(self) -> dict[str, dict]:
        return {r["client_id"]: plain(dict(r.items()))
                for r in self.client.query(f"SELECT * FROM `{self._ref(CLIENT_TABLE)}`").result()}

    def write_clients(self, rows, removed_ids=()):
        """Upsert changed clients and delete removed ones in one MERGE."""
        if not rows and not removed_ids:
            return
        bq = self.bigquery
        target = self._ref(CLIENT_TABLE)
        removed = bq.ArrayQueryParameter("removed_ids", "STRING", sorted(removed_ids))
        if not rows:
            self.client.query(f"DELETE FROM `{target}` WHERE client_id IN UNNEST(@removed_ids)",
                              job_config=bq.QueryJobConfig(query_parameters=[removed])).result()
            return
        self._load_and_merge(target, self._ref(f"_staging_{CLIENT_TABLE}"), client_json_schema(),
                             [c["name"] for c in client_columns()], "client_id", rows,
                             "\nWHEN NOT MATCHED BY SOURCE AND T.client_id IN UNNEST(@removed_ids) THEN DELETE",
                             [removed])

    def _review_schema(self):
        return [self.bigquery.SchemaField.from_api_repr(c) for c in review_decision_json_schema()]

    def ensure_review_table(self) -> None:
        """Create review_decisions when it does not exist (same definition as sql/tables.sql)."""
        bq = self.bigquery
        from google.cloud.bigquery.table import PrimaryKey, TableConstraints

        table = bq.Table(self._ref(REVIEW_TABLE), schema=self._review_schema())
        table.clustering_fields = ["side", "document_id"]
        table.table_constraints = TableConstraints(primary_key=PrimaryKey(columns=["decision_id"]), foreign_keys=[])
        table.description = ("Audit trail of the reviewers' decisions (approve, reject, correct, re-extract, reopen) for "
                             "both sides. The latest decision per document sets its review status in the UI until the "
                             "file is extracted again.")
        self.client.create_table(table, exists_ok=True)

    def append_decisions(self, rows) -> None:
        """Append review decisions with one load job (no streaming buffer, so they can be read back at once)."""
        if rows:
            self.client.load_table_from_json(
                [plain(r) for r in rows], self._ref(REVIEW_TABLE),
                job_config=self.bigquery.LoadJobConfig(schema=self._review_schema(),
                                                       write_disposition="WRITE_APPEND")).result()
