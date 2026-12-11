"""Reports from BigQuery: one CSV per table, readable family trees per client and a summary, for both sides."""
from __future__ import annotations

import csv
import json
from collections import Counter, defaultdict
from pathlib import Path

from .config import SideConfig
from .schema import CLIENT_TABLE, HIERARCHY_TABLE, RELATIONSHIP_TABLE
from .store import plain


def _rows(client, sql: str) -> list[dict]:
    return [plain(dict(r.items())) for r in client.query(sql).result()]


def _csv(path: Path, columns: list[str], rows: list[dict]) -> None:
    with open(path, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.writer(fh)
        w.writerow(columns)
        for r in rows:
            w.writerow([json.dumps(r.get(c)) if isinstance(r.get(c), (list, dict)) else r.get(c) for c in columns])


def export_reports(client, dataset: str, cfgs: dict[str, SideConfig], out_dir: Path) -> dict:
    """Write <table>.csv for every table, family_trees.txt and summary.json to out_dir; returns the summary."""
    out_dir.mkdir(parents=True, exist_ok=True)
    ds = f"{client.project}.{dataset}"
    clients = {c["client_id"]: c for c in _rows(client, f"SELECT * FROM `{ds}.{CLIENT_TABLE}`")}
    tree = {h["document_id"]: h for h in _rows(client, f"SELECT * FROM `{ds}.{HIERARCHY_TABLE}`")}
    links = _rows(client, f"SELECT * FROM `{ds}.{RELATIONSHIP_TABLE}` ORDER BY side, from_file_name, relationship_id")
    docs, csv_cols = {}, {}
    for side, cfg in cfgs.items():
        cols = ["document_id", "client_id", "client_name", "client_name_source", "client_match", "file_name",
                "document_type", "document_subtype", "classification_confidence", "execution_status",
                "counterparty_key", "counterparty_aliases"] + \
               [f.name for f in cfg.fields if not f.from_classification] + \
               ["identifiers", "page_count", "ocr_used", "processing_status", "error_message", "needs_review",
                "review_reasons", "prompt_version", "model_name"]
        docs[side] = [{**d, "side": side, "client_code": (clients.get(d["client_id"]) or {}).get("client_code")}
                      for d in _rows(client, f"SELECT {', '.join(cols)} FROM `{ds}.{cfg.table}`")]
        csv_cols[side] = ["tree_path", "document_id", "client_id", "client_code", *cols[2:]]
    by_id = {d["document_id"]: d for side_docs in docs.values() for d in side_docs}
    for h in tree.values():
        h["path"] = " > ".join((tree.get(x) or {}).get("file_name") or x for x in h["ancestor_document_ids"] + [h["document_id"]])
    for side, side_docs in docs.items():
        for d in side_docs:
            d["tree_path"] = tree.get(d["document_id"], {}).get("path")
        side_docs.sort(key=lambda d: (d["client_code"] or "~", d["tree_path"] or d["file_name"] or ""))
        _csv(out_dir / f"{cfgs[side].table}.csv", csv_cols[side], side_docs)
    _csv(out_dir / f"{RELATIONSHIP_TABLE}.csv", list(links[0].keys()) if links else [], links)
    hier = sorted(tree.values(), key=lambda h: (h["side"], h["path"]))
    _csv(out_dir / f"{HIERARCHY_TABLE}.csv", ["path"] + [k for k in (hier[0].keys() if hier else []) if k != "path"], hier)
    _csv(out_dir / f"{CLIENT_TABLE}.csv", *client_report(clients, docs, tree, list(cfgs)))
    (out_dir / "family_trees.txt").write_text(family_trees(tree, links, by_id, list(cfgs), clients), encoding="utf-8")
    ok = {s: [d for d in v if d["processing_status"] == "SUCCESS"] for s, v in docs.items()}
    summary = {
        "documents": {s: len(v) for s, v in docs.items()},
        "failed": {s: len(v) - len(ok[s]) for s, v in docs.items()},
        "clients": {s: len({d["client_id"] for d in v if d["client_id"]}) for s, v in docs.items()},
        "client_match": {s: dict(Counter(d["client_match"] or "NONE" for d in v)) for s, v in ok.items()},
        "documents_without_client": {s: sum(not d["client_id"] for d in v) for s, v in ok.items()},
        "document_types": {s: dict(Counter(d["document_type"] for d in v)) for s, v in docs.items()},
        "execution_status": {s: dict(Counter(d["execution_status"] for d in v)) for s, v in docs.items()},
        "relationships": dict(Counter(f"{e['side']}:{e['relationship']}:{e['match_status'] or e['link_method']}" for e in links)),
        "parent_links": dict(Counter(f"{e['side']}:{e['relationship']}:{e['link_method']}" for e in links if e["is_parent_link"])),
        "family_roles": dict(Counter(f"{h['side']}:{h['family_role']}" for h in tree.values())),
        "families_with_children": {s: sum(1 for h in tree.values() if h["side"] == s and h["family_role"] == "ROOT")
                                   for s in cfgs},
        "max_depth": {s: max([h["depth"] for h in tree.values() if h["side"] == s] or [0]) for s in cfgs},
        "largest_families": sorted(({"side": h["side"], "client": (clients.get(h["client_id"]) or {}).get("client_code"),
                                     "root": h["file_name"], "size": h["family_size"]}
                                    for h in tree.values() if h["family_role"] == "ROOT"),
                                   key=lambda x: -x["size"])[:10],
    }
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=1), encoding="utf-8")
    return summary


def client_report(clients: dict[str, dict], docs: dict[str, list[dict]], tree: dict, sides: list[str]
                  ) -> tuple[list[str], list[dict]]:
    """(columns, rows) of clients.csv: every client with its documents and families with children per side, plus
    any client_id documents use that is missing from the clients table (client_code empty)."""
    counts = Counter((d["side"], d["client_id"]) for s in sides for d in docs[s] if d["client_id"])
    families = Counter((h["side"], h["client_id"]) for h in tree.values() if h["family_role"] == "ROOT" and h["client_id"])
    rows = [dict(c) for c in clients.values()] + [{"client_id": cid} for cid in sorted({c for _, c in counts} - set(clients))]
    for r in rows:
        for s in sides:
            r[f"{s}_documents"] = counts[(s, r["client_id"])]
            r[f"{s}_families_with_children"] = families[(s, r["client_id"])]
    rows.sort(key=lambda r: (-sum(r[f"{s}_documents"] for s in sides), r.get("client_code") or "~", r["client_id"]))
    cols = ["client_code", "client_name", "client_id", "registered",
            *[f"{s}_{k}" for s in sides for k in ("documents", "families_with_children")], "name_aliases", "updated_at"]
    return cols, rows


def family_trees(tree: dict, links: list[dict], docs: dict, sides: list[str], clients: dict | None = None) -> str:
    """Readable contract trees per side and client: one block per family (parent -> children, any depth), then the
    client's standalone documents; documents without a client come last."""
    clients = clients or {}
    kids = defaultdict(list)
    for h in tree.values():
        if h["parent_document_id"] in tree:
            kids[h["parent_document_id"]].append(h)
    unmatched = defaultdict(list)
    for e in links:
        if e.get("match_status") == "UNMATCHED" and e["relationship"] != "RELATED_TO":
            unmatched[e["from_document_id"]].append(e)

    def label(h: dict) -> str:
        d = docs.get(h["document_id"], {})
        eff = d.get("agreement_effective_date") or "no date"
        extra = "".join(f"\n{'':8}! cites {e['relationship']} {e.get('referenced_title') or e.get('referenced_document_type') or ''}"
                        f"{' dated ' + e['referenced_date'] if e.get('referenced_date') else ''} - not found"
                        for e in unmatched.get(h["document_id"], []))
        return (f"{h.get('document_type') or '-'} | {eff} | {d.get('execution_status') or '-'}"
                f"{' | superseded copy' if not h.get('is_latest_version') else ''} | {h['file_name']}{extra}")

    def walk(h: dict, depth: int, out: list[str]) -> None:
        rel = f"--{h['parent_relationship']}--> " if depth else ""
        out.append(f"{'    ' * depth}{rel}{label(h)}")
        for c in sorted(kids[h["document_id"]], key=lambda x: (docs.get(x["document_id"], {}).get("agreement_effective_date") or "", x["file_name"] or "")):
            walk(c, depth + 1, out)

    def code(cid: str | None) -> str:
        return (clients.get(cid) or {}).get("client_code") or cid or "~"

    out: list[str] = []
    for side in sides:
        roots = sorted((h for h in tree.values() if h["side"] == side and h["depth"] == 0),
                       key=lambda h: (-h["family_size"], docs.get(h["document_id"], {}).get("counterparty_key") or "", h["file_name"] or ""))
        fams = [h for h in roots if h["family_size"] > 1]
        by_client = defaultdict(list)
        for h in roots:
            by_client[h.get("client_id")].append(h)
        out.append(f"{'=' * 100}\n{side.upper()} SIDE: {len(set(by_client) - {None})} clients, {len(fams)} families "
                   f"with children, {len(roots) - len(fams)} standalone documents\n{'=' * 100}")
        for cid in sorted(by_client, key=lambda c: (c is None, code(c))):
            croots = by_client[cid]
            cfams = [h for h in croots if h["family_size"] > 1]
            c = clients.get(cid) or {}
            title = f"{c.get('client_code')}  {c.get('client_name')}" if c else (f"client {cid}" if cid else "(no client)")
            out.append(f"\n{'#' * 4} {title}: {sum(h['family_size'] for h in croots)} documents, {len(cfams)} families "
                       f"with children, {len(croots) - len(cfams)} standalone")
            for h in cfams:
                depth = max(x["depth"] for x in tree.values() if x["root_document_id"] == h["document_id"])
                out.append(f"\n[{docs.get(h['document_id'], {}).get('counterparty_key') or '?'}] family of {h['family_size']}, depth {depth}")
                walk(h, 0, out)
            if len(cfams) < len(croots):
                out.append("\n-- standalone")
                for h in croots:
                    if h["family_size"] == 1:
                        out.append(f"  [{docs.get(h['document_id'], {}).get('counterparty_key') or '?'}] {label(h)}")
        out.append("")
    return "\n".join(out)
