"""Stage 2: clients, document relationships, versions, contract trees, inherited values and defaults.

link_group() is a pure function of the rows in a counterparty group and their stored links. The linker recomputes
the whole group whenever any document in it changes, so arrival order does not matter: a parent uploaded after
its amendments is linked on the next run and the "parent not found" review flag clears itself.
It updates the document rows in place (client, inherited values, defaults, review flags) and returns the group's
document_relationships rows (the edges) and document_hierarchy rows (each document's parent, root, depth, ancestors).

Contract trees are per client (clients.py): a document's client comes from its client_name, a family has one client
(documents without one take the family's), and documents of two different clients are never linked.
"""
from __future__ import annotations

import copy
import json
import logging
import re
from collections import Counter, defaultdict
from collections.abc import Callable
from datetime import date

from .clients import AUTHORITATIVE, ClientRegistry
from .config import PARENT_RELATIONSHIPS, SideConfig
from .extractor import add_own_identifiers, aliases_of, counterparty_name, empty_value, utcnow
from .normalize import (coerce, counterparty_base, counterparty_key, is_empty, jaccard, shingles, title_ordinals,
                        title_tokens)
from .schema import table_columns

log = logging.getLogger(__name__)

MATCH_THRESHOLD = 0.5
AMBIGUITY_MARGIN = 0.1
VERSION_SIMILARITY = 0.85
DATE_CONFLICT_DAYS = 366
MASTER_TYPES = {"MSA", "MLA", "MASTER_PLATFORM", "SERVICE_AGREEMENT", "AGREEMENT_FOR_SERVICE", "LICENSE", "MSA_SOW",
                "AFS_SOW", "STRATEGIC_ALLIANCE", "SOFTWARE_LICENSE", "SAAS_SUBSCRIPTION"}
ORDER_TYPES = {"SOW", "WORK_ORDER", "SCHEDULE", "ORDER_FORM", "GOVERNMENT_PO"}
ADDENDUM_TYPES = {"ADDENDUM", "EXHIBIT", "APPENDIX"}
# types a citation may name for one another (e.g. 'the Master Agreement' cited as MSA is an MLA or MSA+SOW)
_COMPATIBLE = (MASTER_TYPES, ORDER_TYPES | {"MSA_SOW", "AFS_SOW"}, ADDENDUM_TYPES, {"NDA", "MNDA", "MNDA_EVAL"},
               {"EVALUATION", "MNDA_EVAL"}, {"AMENDMENT", "CHANGE_REQUEST"})
# never the agreement an addendum, exhibit or appendix signed in the same envelope belongs to
_NOT_ADDENDUM_PARENT = ADDENDUM_TYPES | {"AMENDMENT", "CHANGE_REQUEST", "TERMINATION_LETTER", "NON_CONTRACT"}
# types flagged for review when they link to no parent: they change or end an agreement, which should be uploaded
_NEEDS_PARENT = {"AMENDMENT": "amendment", "CHANGE_REQUEST": "change request",
                 "TERMINATION_LETTER": "termination letter"}
_EXEC_RANK = {"FULLY_EXECUTED": 3, "PARTIALLY_SIGNED": 2, "UNSIGNED": 1}
_LINK_IDS = ("agreement_numbers", "docusign_envelope_ids", "other_ids")  # template ids are shared across customers
_DERIVED_REASONS = ("link:", "missing:", "client:")
_VOLATILE = ("row_updated_at",)
_LINK_VOLATILE = ("linked_at",)
_TREE_VOLATILE = ("updated_at",)
_NO_MATCH = ("UNMATCHED", None, None, 0, [])
_INHERITABLE = ("DOCUMENT", "INHERITED", "MANUAL")
_CITATION_KEYS = ("relationship", "referenced_document_type", "referenced_title", "referenced_date",
                  "referenced_identifier", "evidence_quote")


# ------------------------------------------------------------------ helpers
def party_groups(rows, registry: ClientRegistry | None = None) -> dict[str, str]:
    """{counterparty key or alias: canonical name}. Names joined by any document's counterparty_aliases are one party
    (e.g. 'ntt data services' and 'dell marketing l p'), and so are the names of one registered client (e.g. 'uwm'
    and 'united shore financial services') and a name and a longer form of it (e.g. 'convergint' and 'convergint
    technologies'); names of two different registered clients are never joined. The canonical name is the smallest
    of the group."""
    rows = list(rows)
    parent: dict[str, str] = {}
    client: dict[str, str] = {}  # root -> the registered client of its names

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb and not (client.get(ra) and client.get(rb) and client[ra] != client[rb]):
            parent[ra] = rb
            client[rb] = client.get(rb) or client.get(ra)

    names = sorted({k for r in rows for k in [r.get("counterparty_key"), *(r.get("counterparty_aliases") or [])] if k})
    for k in names if registry else []:
        if c := registry.match_key(k):
            node = f"client:{c.client_id}"  # not a name (names have no ':'); dropped from the result
            client.setdefault(find(node), c.client_id)
            union(k, node)
    for key, alias in sorted({(r["counterparty_key"], a) for r in rows if r.get("counterparty_key")
                              for a in r.get("counterparty_aliases") or []}):
        union(alias, key)
    for a in names:  # the shorter name must keep the whole base: 'first' never joins 'first american title'
        for b in names:
            if b.startswith(a + " ") and f"{a} ".startswith(counterparty_base(b) + " "):
                union(a, b)
    groups = defaultdict(list)
    for k in list(parent):
        if not k.startswith("client:"):
            groups[find(k)].append(k)
    return {k: min(g) for g in groups.values() for k in g}


def same_party(a: dict, b: dict, canon: dict[str, str] | None = None) -> bool:
    """Same counterparty key, or keys joined by aliases (canon: party_groups of the whole group)."""
    ka, kb = a.get("counterparty_key"), b.get("counterparty_key")
    if not ka or not kb:
        return False
    if canon is None:
        canon = party_groups([a, b])
    return ka == kb or canon.get(ka, ka) == canon.get(kb, kb)


def party_bases(r: dict) -> set[str]:
    """counterparty_base of the key and of every alias."""
    return {counterparty_base(k) for k in [r.get("counterparty_key"), *(r.get("counterparty_aliases") or [])] if k}


def link_ids(row: dict) -> set[str]:
    ids = row.get("identifiers") or {}
    return {x for k in _LINK_IDS for x in (ids.get(k) or [])}


def envelopes(row: dict) -> set[str]:
    return set((row.get("identifiers") or {}).get("docusign_envelope_ids") or [])


def fingerprint(row: dict | None, volatile: tuple[str, ...] = _VOLATILE, columns=None) -> str | None:
    """Comparable form of a row: only `columns` (default: all keys), without the volatile ones."""
    if row is None:
        return None
    keys = row.keys() if columns is None else columns
    return json.dumps({k: row.get(k) for k in keys if k not in volatile}, sort_keys=True, default=str)


def _ok(row: dict) -> bool:
    return row.get("processing_status") == "SUCCESS"


def _auth(row: dict) -> str | None:
    """The document's client when it is authoritative (REGISTRY or MANUAL): never replaced by its family's client."""
    return row.get("client_id") if row.get("client_match") in AUTHORITATIVE else None


def _other_client(a: dict, b: dict) -> bool:
    """True when both documents have an authoritative client and the clients differ: never linked."""
    ca, cb = _auth(a), _auth(b)
    return bool(ca and cb and ca != cb)


def _norm_id(s: str | None) -> str:
    return re.sub(r"[^A-Z0-9]", "", (s or "").upper())


def _id_hit(ref_id: str, cand: dict) -> bool:
    if len(ref_id) < 5:
        return False
    for x in link_ids(cand) | {cand.get("agreement_id") or ""}:
        n = _norm_id(x)
        if len(n) >= 5 and (n == ref_id or (min(len(n), len(ref_id)) >= 6 and (n in ref_id or ref_id in n))):
            return True
    return False


def _compatible(a: str, b: str | None) -> bool:
    return any(a in g and b in g for g in _COMPATIBLE)


def _days_apart(a: str, b: str) -> int | None:
    try:
        return abs((date.fromisoformat(a[:10]) - date.fromisoformat(b[:10])).days)
    except (TypeError, ValueError):
        return None


def _describe(ref: dict) -> str:
    what = ref.get("referenced_title") or ref.get("referenced_document_type") or ref.get("referenced_identifier") or "agreement"
    return f"{what}{' dated ' + ref['referenced_date'] if ref.get('referenced_date') else ''}"


def _prov_map(row: dict) -> dict[str, dict]:
    return {p["field_name"]: p for p in row.get("field_provenance") or []}


# ------------------------------------------------------------------ reference scoring
def score_reference(ref: dict, src: dict, cand: dict, unique: bool,
                    canon: dict[str, str] | None = None) -> tuple[float, list[str]]:
    s, why = 0.0, []
    rid = _norm_id(ref.get("referenced_identifier"))
    if rid and _id_hit(rid, cand):
        s += 0.6; why.append("identifier")
    rtype, ctype = ref.get("referenced_document_type"), cand.get("document_type")
    if rtype and rtype == ctype:
        s += 0.2; why.append("type")
    elif rtype and _compatible(rtype, ctype):
        s += 0.15; why.append("compatible type")
    rdate = ref.get("referenced_date")
    cdates = {d for d in (cand.get("agreement_effective_date"), cand.get("fully_executed_date")) if d}
    gaps = [_days_apart(rdate, d) for d in cdates] if rdate else []
    if rdate and rdate in cdates:
        s += 0.3; why.append("date")
    elif rdate and any(d[:4] == rdate[:4] for d in cdates):
        s += 0.1; why.append("year")
    elif gaps and None not in gaps and min(gaps) > DATE_CONFLICT_DAYS:  # the citation names a different agreement
        s -= 0.3; why.append("cited date more than a year off")
    tj = jaccard(title_tokens(ref.get("referenced_title")), title_tokens(cand.get("agreement_name")))
    if tj >= 0.5:
        s += 0.15 * tj; why.append("title")
    rnum, cnum = title_ordinals(ref.get("referenced_title")), title_ordinals(cand.get("agreement_name"))
    if rnum & cnum:  # 'Amendment 22' vs 'Amendment No. 22 to the Master Services Agreement'
        s += 0.3; why.append("same number")
    elif {k for k, _ in rnum} & {k for k, _ in cnum}:
        s -= 0.3; why.append("different number")
    if envelopes(src) & envelopes(cand):
        s += 0.3; why.append("same DocuSign envelope")
    if src.get("counterparty_key") and src.get("counterparty_key") == cand.get("counterparty_key"):
        s += 0.15; why.append("same counterparty")
    elif same_party(src, cand, canon):
        s += 0.15; why.append("same counterparty (former or d/b/a name)")
    elif party_bases(src) & party_bases(cand):
        s += 0.05
    if unique:
        s += 0.2; why.append("only such agreement for the counterparty")
    se, ce = src.get("agreement_effective_date"), cand.get("agreement_effective_date")
    if se and ce and ce > se:
        s -= 0.3; why.append("dated after the citing document")
    return round(max(0.0, min(s, 0.99)), 3), why


def _candidates(src: dict, ref: dict, latest: list[dict], canon: dict[str, str] | None = None) -> list[dict]:
    rid, bases = _norm_id(ref.get("referenced_identifier")), party_bases(src)
    out = []
    for c in latest:
        if c["document_id"] == src["document_id"] or _other_client(src, c):
            continue
        if (bases & party_bases(c)) or same_party(src, c, canon) or (link_ids(src) & link_ids(c)) \
                or (rid and _id_hit(rid, c)):
            out.append(c)
    return out


def match_reference(ref: dict, src: dict, latest: list[dict],
                    canon: dict[str, str] | None = None) -> tuple[str, str | None, float | None, int, list[str]]:
    cands = _candidates(src, ref, latest, canon)
    rtype = ref.get("referenced_document_type")
    same_key_typed = [c for c in cands if rtype and same_party(src, c, canon)
                      and (c.get("document_type") == rtype or _compatible(rtype, c.get("document_type")))]
    scored = []
    for c in cands:
        unique = len(same_key_typed) == 1 and same_key_typed[0] is c
        sc, why = score_reference(ref, src, c, unique, canon)
        scored.append((sc, c.get("agreement_effective_date") or "9999", c["document_id"], why))
    scored.sort(key=lambda x: (-x[0], x[1], x[2]))
    if not scored or scored[0][0] < MATCH_THRESHOLD:
        return "UNMATCHED", None, None, 0, []
    best = scored[0]
    close = [x for x in scored[1:] if x[0] >= MATCH_THRESHOLD and best[0] - x[0] < AMBIGUITY_MARGIN]
    return ("AMBIGUOUS" if close else "MATCHED"), best[2], best[0], len(close) + 1, best[3]


# ------------------------------------------------------------------ versions (draft vs executed copies)
def _version_rank(r: dict) -> tuple:
    return (_EXEC_RANK.get(r.get("execution_status"), 0), r.get("fully_executed_date") or "",
            r.get("agreement_effective_date") or "", r.get("uploaded_at") or "", r["document_id"])


def _same_document(a: dict, b: dict, sa: set, sb: set) -> float | None:
    for k in ("agreement_effective_date", "agreement_id"):
        if a.get(k) and b.get(k) and a[k] != b[k]:
            return None
    if a.get("execution_status") == b.get("execution_status") == "FULLY_EXECUTED" and \
            a.get("fully_executed_date") and b.get("fully_executed_date") and a["fully_executed_date"] != b["fully_executed_date"]:
        return None
    if len(sa) >= 20 and len(sb) >= 20:
        j = jaccard(sa, sb)
        return round(j, 3) if j >= VERSION_SIMILARITY else None
    if len(sa) < 20 and len(sb) < 20:  # scanned first pages (often only an e-signature stamp): title + effective date
        ta = title_tokens(a.get("agreement_name"))
        if ta and ta == title_tokens(b.get("agreement_name")) and a.get("agreement_effective_date") \
                and a.get("agreement_effective_date") == b.get("agreement_effective_date"):
            return 0.9
    return None


def detect_versions(rows: dict[str, dict], canon: dict[str, str] | None = None) -> dict[str, tuple[str, float]]:
    """{older_copy_id: (latest_copy_id, similarity)} for copies of the same document (same party and type)."""
    canon = canon or {}
    groups = defaultdict(list)
    for r in rows.values():
        if _ok(r) and r.get("counterparty_key") and r.get("document_type"):
            groups[(canon.get(r["counterparty_key"], r["counterparty_key"]), r["document_type"])].append(r)
    result = {}
    for members in groups.values():
        if len(members) < 2:
            continue
        sh = {m["document_id"]: shingles(m.get("first_page_text")) for m in members}
        parent = {m["document_id"]: m["document_id"] for m in members}
        sims = {}

        def find(x):
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        for i, a in enumerate(members):
            for b in members[i + 1:]:
                if _other_client(a, b):
                    continue
                sim = _same_document(a, b, sh[a["document_id"]], sh[b["document_id"]])
                if sim is not None:
                    sims[frozenset((a["document_id"], b["document_id"]))] = sim
                    parent[find(a["document_id"])] = find(b["document_id"])
        clusters = defaultdict(list)
        for m in members:
            clusters[find(m["document_id"])].append(m)
        for cluster in clusters.values():
            if len(cluster) < 2:
                continue
            latest = max(cluster, key=_version_rank)
            for m in cluster:
                if m is not latest:
                    sim = sims.get(frozenset((m["document_id"], latest["document_id"]))) or \
                          max(v for k, v in sims.items() if m["document_id"] in k)
                    result[m["document_id"]] = (latest["document_id"], sim)
    return result


# ------------------------------------------------------------------ main algorithm
def _reset(cfg: SideConfig, r: dict) -> None:
    """Inherited and default values are recomputed from scratch every run."""
    prov = _prov_map(r)
    for f in cfg.fields:
        p = prov.get(f.name)
        if p and p["source"] in ("INHERITED", "DEFAULT"):
            r[f.name] = empty_value(f)
            p.update(source="NOT_FOUND", source_document_id=None, page=None, evidence_quote=None, confidence=None,
                     quote_verified=None)


def _citations(cfg: SideConfig, rows: dict[str, dict], links) -> dict[str, list[dict]]:
    """Each document's citations: its stage-1 cited_references when the row is a new result, otherwise its stored
    citation rows (document_relationships keeps every citation, so the document tables do not)."""
    stored = defaultdict(list)
    for e in sorted((e for e in links if e.get("side") == cfg.side and e.get("citation_index") is not None),
                    key=lambda e: (e["from_document_id"], e["citation_index"])):
        stored[e["from_document_id"]].append({**{k: e.get(k) for k in _CITATION_KEYS}, "page": e.get("evidence_page")})
    return {rid: (r.get("cited_references") or []) if "cited_references" in r else stored.get(rid, [])
            for rid, r in rows.items()}


def _manual_parents(cfg: SideConfig, rows: dict[str, dict], links) -> dict[str, dict]:
    """Reviewers' parent links by document: stored MANUAL rows that are not citations (normally
    '<side>:<document_id>:parent'). to_document_id NULL means "this document has no parent"."""
    out = {}
    for e in sorted(links, key=lambda e: (not e["relationship_id"].endswith(":parent"), e["relationship_id"])):
        if e.get("side") == cfg.side and e.get("link_method") == "MANUAL" and e.get("citation_index") is None \
                and e.get("from_document_id") in rows:
            out.setdefault(e["from_document_id"], e)
    return out


def _proposals(r: dict, refs: list[dict], found: list[tuple], versions: dict, latest: list[dict],
               copies=()) -> list[dict]:
    """Candidate parents, best first: the document's own matched citations, its DocuSign envelope, then the matched
    citations of its earlier copies (copies: (row, citations, matches) of each; the latest copy may cite its parent
    less precisely than another copy, e.g. "the Agreement dated ..." without its title)."""
    rid = r["document_id"]
    if rid in versions:
        target, sim = versions[rid]
        return [dict(parent=target, relationship="VERSION_OF", confidence=sim, method="VERSION_MATCH", ambiguous=False,
                     reason=f"earlier copy of the same document (first-page similarity {sim}); latest/executed copy preferred")]
    props = []
    for i, (ref, (status, mid, conf, _, why)) in enumerate(zip(refs, found)):
        if status in ("MATCHED", "AMBIGUOUS") and ref["relationship"] in PARENT_RELATIONSHIPS:
            props.append(dict(parent=mid, relationship=ref["relationship"], confidence=conf, method="REFERENCE_MATCH",
                              ambiguous=status == "AMBIGUOUS", ref_index=i,
                              reason=f"cites {_describe(ref)} ({', '.join(why)})"))
    props.sort(key=lambda p: (PARENT_RELATIONSHIPS.index(p["relationship"]), -p["confidence"]))
    env = envelopes(r)
    if env and r.get("document_type") in ORDER_TYPES | ADDENDUM_TYPES:
        same = [c for c in latest if c["document_id"] != rid and envelopes(c) & env and not _other_client(r, c)]
        if r["document_type"] in ADDENDUM_TYPES:
            hits = [c for c in same if c.get("document_type") not in _NOT_ADDENDUM_PARENT]
            rel, conf = "ADDENDUM_TO", 0.8
        else:
            hits = [c for c in same if c.get("document_type") in MASTER_TYPES]
            rel, conf = "ISSUED_UNDER", 0.75
        if len(hits) == 1:
            props.append(dict(parent=hits[0]["document_id"], relationship=rel, confidence=conf, method="ENVELOPE",
                              ambiguous=False, reason="signed in the same DocuSign envelope as the parent agreement"))
    borrowed = [dict(parent=mid, relationship=ref["relationship"], confidence=conf, method="REFERENCE_MATCH",
                     ambiguous=status == "AMBIGUOUS",
                     reason=f"its copy {(c.get('file_name') or '').split('/')[-1]} cites {_describe(ref)} "
                            f"({', '.join(why)})")
                for c, crefs, cfound in copies for ref, (status, mid, conf, _, why) in zip(crefs, cfound)
                if status in ("MATCHED", "AMBIGUOUS") and ref["relationship"] in PARENT_RELATIONSHIPS and mid != rid]
    borrowed.sort(key=lambda p: (PARENT_RELATIONSHIPS.index(p["relationship"]), -p["confidence"]))
    return props + borrowed


def _creates_cycle(child: str, parent: str, parent_of: dict[str, str]) -> bool:
    x, steps = parent, 0
    while x is not None and steps < 10_000:
        if x == child:
            return True
        x, steps = parent_of.get(x), steps + 1
    return False


# ------------------------------------------------------------------ clients
def _resolve_clients(cfg: SideConfig, rows: dict[str, dict], registry: ClientRegistry
                     ) -> tuple[defaultdict[str, list[str]], dict[str, str]]:
    """Each document's own client, from its client_name (a reviewer's MANUAL client is kept; a FAILED row has none).
    Returns the review reasons by document and the client codes by client_id."""
    reasons: defaultdict[str, list[str]] = defaultdict(list)
    codes = {c.client_id: c.client_code for c in registry.clients}
    for rid, r in rows.items():
        if r.get("client_match") == "MANUAL":
            continue
        client, match, notes = registry.resolve(r.get("client_name"), cfg.own_entities) if _ok(r) else (None, None, [])
        r["client_id"], r["client_match"] = (client.client_id, match) if client else (None, None)
        if client:
            codes.setdefault(client.client_id, client.client_code)
        reasons[rid] += notes
    return reasons, codes


class _Families:
    """Contract families as parent links are accepted (union-find), with the authoritative clients of their documents,
    so that a link never puts two different clients in one family."""

    def __init__(self, rows: dict[str, dict]):
        self.parent = {rid: rid for rid in rows}
        self.clients = {rid: {c} if (c := _auth(r)) else set() for rid, r in rows.items()}

    def find(self, x: str) -> str:
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def conflict(self, child: str, parent: str) -> set[str]:
        """The clients of the parent's family when they share none with the child's family (else empty)."""
        a, b = self.clients[self.find(child)], self.clients[self.find(parent)]
        return set(b) if a and b and a.isdisjoint(b) else set()

    def union(self, child: str, parent: str) -> None:
        a, b = self.find(child), self.find(parent)
        if a != b:
            self.parent[a] = b
            self.clients[b] |= self.clients.pop(a)


def _family_clients(rows: dict[str, dict], tree: dict[str, dict], codes: dict[str, str]) -> dict[str, list[str]]:
    """One client per contract family: every document without an authoritative client takes the client of the
    family's highest document with an authoritative one, else of its highest AUTO document (client_match FAMILY
    unless it is its own client already). Returns review reasons for documents whose own name gave another client."""
    reasons = defaultdict(list)
    families = defaultdict(list)
    for rid, h in tree.items():
        families[h["root_document_id"]].append(rid)
    for members in families.values():
        members.sort(key=lambda x: (tree[x]["depth"], x))
        chosen = next((x for x in members if _auth(rows[x])), None) or \
            next((x for x in members if rows[x].get("client_match") == "AUTO"), None)
        if chosen is None:
            continue
        cid = rows[chosen]["client_id"]
        for x in members:
            r = rows[x]
            if r.get("client_match") in AUTHORITATIVE or r.get("client_id") == cid:
                continue
            if r.get("client_id"):
                reasons[x].append(f"client: the document names {r.get('client_name')!r} ({codes.get(r['client_id'])}) "
                                  f"but its contract family belongs to {codes.get(cid, cid)}; if they are the same "
                                  "company, add the name to config/clients.json")
            r["client_id"], r["client_match"] = cid, "FAMILY"
    return reasons


def _separate_clients(rows: dict[str, dict], matches: dict, accepted: dict, codes: dict[str, str]
                      ) -> dict[tuple[str, int], str]:
    """Citation matches that are not the document's parent link and point at a document of another client become
    UNMATCHED (in place). Returns the link_reason of each, by (document_id, citation index)."""
    notes = {}
    for rid, found in matches.items():
        chosen, own = accepted.get(rid, {}).get("ref_index"), rows[rid].get("client_id")
        for i, (status, mid, *_) in enumerate(found):
            other = rows[mid].get("client_id") if status in ("MATCHED", "AMBIGUOUS") and i != chosen else None
            if own and other and other != own:
                found[i] = _NO_MATCH
                notes[(rid, i)] = (f"matched {rows[mid].get('file_name')} of another client ({codes.get(other, other)}); "
                                   "documents of different clients are never linked")
    return notes


def _hierarchy(cfg: SideConfig, rows: dict[str, dict], parent_of: dict[str, str], relationship: dict[str, str],
               versions: dict) -> dict[str, dict]:
    """One document_hierarchy row per document (without updated_at): parent, root, depth, root-first ancestors."""
    has_children = {pid for pid in parent_of.values() if pid in rows}
    tree = {}
    for rid in sorted(rows):
        anc, x, seen = [], rid, set()
        while parent_of.get(x) in rows and x not in seen:
            seen.add(x)
            x = parent_of[x]
            anc.append(x)
        anc.reverse()
        r = rows[rid]
        tree[rid] = {
            "document_id": rid, "side": cfg.side, "client_id": None, "file_name": r.get("file_name"),
            "document_type": r.get("document_type"),
            "root_document_id": anc[0] if anc else rid, "parent_document_id": parent_of.get(rid),
            "parent_relationship": relationship.get(rid), "depth": len(anc), "ancestor_document_ids": anc,
            "family_role": "CHILD" if anc else ("ROOT" if rid in has_children else "STANDALONE"), "family_size": None,
            "is_latest_version": rid not in versions,
            "superseded_by_document_id": versions[rid][0] if rid in versions else None,
        }
    sizes = Counter(h["root_document_id"] for h in tree.values())
    for h in tree.values():
        h["family_size"] = sizes[h["root_document_id"]]
    return tree


def link_group(cfg: SideConfig, rows: dict[str, dict], stored_links=(), registry: ClientRegistry | None = None
               ) -> tuple[list[dict], list[dict]]:
    """Recompute clients, relationships, contract trees, inheritance, defaults and derived review flags for a group.

    rows: the group's document rows (stored rows, plus new stage-1 results with their cited_references); updated in place.
    stored_links: the group's stored document_relationships rows (stored citations and reviewers' MANUAL parent links).
    registry: the registered clients (config/clients.json); without it every client is AUTO.
    Returns (document_relationships rows without linked_at, document_hierarchy rows without updated_at)."""
    registry = registry or ClientRegistry()
    for r in rows.values():
        _reset(cfg, r)
        r["counterparty_aliases"] = aliases_of(cfg, r)
    client_reasons, codes = _resolve_clients(cfg, rows, registry)
    canon = party_groups(rows.values(), registry)
    cites = _citations(cfg, rows, stored_links)
    manual = _manual_parents(cfg, rows, stored_links)
    versions = detect_versions(rows, canon)
    latest = [r for r in rows.values() if _ok(r) and r["document_id"] not in versions]

    # 1. match every citation against the latest copies in the group (never documents of another client)
    matches = {rid: [match_reference(ref, r, latest, canon) for ref in cites[rid]] for rid, r in rows.items() if _ok(r)}

    # 2. choose one parent per document (reviewers' links first, then versions, then best evidence): no cycles, and
    #    no link that would put two clients in one family
    parent_of = {rid: e["to_document_id"] for rid, e in manual.items() if e.get("to_document_id")}
    families = _Families(rows)
    for rid, pid in parent_of.items():
        if pid in rows:
            families.union(rid, pid)
    copies = defaultdict(list)  # latest copy -> (row, citations, matches) of each earlier copy
    for rid, (target, _) in sorted(versions.items()):
        copies[target].append((rows[rid], cites[rid], matches.get(rid) or []))
    proposals = {rid: p for rid, r in rows.items() if _ok(r) and rid not in manual
                 and (p := _proposals(r, cites[rid], matches[rid], versions, latest, copies.get(rid, ())))}
    order = sorted(proposals, key=lambda k: (proposals[k][0]["relationship"] != "VERSION_OF", -proposals[k][0]["confidence"], k))
    accepted, rejected = {}, {}
    for rid in order:
        why = None
        for p in proposals[rid]:
            if p["parent"] not in rows:
                continue
            if _creates_cycle(rid, p["parent"], parent_of):
                why = why or "link: candidate parent rejected because it would create a cycle"
            elif other := families.conflict(rid, p["parent"]):
                why = why or ("link: candidate parent rejected because its family belongs to another client "
                              f"({', '.join(sorted(codes.get(c, c) for c in other))})")
            else:
                parent_of[rid], accepted[rid] = p["parent"], p
                families.union(rid, p["parent"])
                break
        else:
            rejected[rid] = why or "link: candidate parent rejected because it would create a cycle"
    relationship = {rid: p["relationship"] for rid, p in accepted.items()}
    relationship.update({rid: manual[rid].get("relationship") for rid in manual if rid in parent_of})

    # 3. contract trees (any depth): root, depth and root-first ancestors from the parent links; one client per tree
    tree = _hierarchy(cfg, rows, parent_of, relationship, versions)
    for rid, notes in _family_clients(rows, tree, codes).items():
        client_reasons[rid] += notes
    for rid, h in tree.items():
        h["client_id"] = rows[rid].get("client_id")
    link_notes = _separate_clients(rows, matches, accepted, codes)

    # 4. inherited values (parents first) and defaults
    for r in sorted(rows.values(), key=lambda x: tree[x["document_id"]]["depth"]):
        if not _ok(r):
            continue
        rid = r["document_id"]
        parent = rows.get(parent_of.get(rid)) if relationship.get(rid) != "VERSION_OF" else None
        pprov = _prov_map(parent) if parent else {}
        prov = _prov_map(r)
        na = cfg.not_applicable_for(r.get("document_type"))
        for f in cfg.fields:
            p = prov.get(f.name)
            if p is None or p["source"] != "NOT_FOUND" or f.name in na:
                continue
            pp = pprov.get(f.name)
            if f.inherit and pp and pp["source"] in _INHERITABLE and not is_empty(parent.get(f.name)):
                r[f.name] = copy.deepcopy(parent[f.name])
                p.update(source="INHERITED", source_document_id=pp.get("source_document_id") or parent["document_id"],
                         page=pp.get("page"), evidence_quote=pp.get("evidence_quote"), confidence=pp.get("confidence"),
                         quote_verified=pp.get("quote_verified"))
            elif f.default is not None:
                r[f.name] = coerce(f.default, f.type, f.struct_fields)
                p.update(source="DEFAULT")
        r["counterparty_key"] = counterparty_key(counterparty_name(cfg, r))
        r["counterparty_aliases"] = aliases_of(cfg, r)

    # 5. review flags that depend on the group (recomputed every run, so they clear themselves)
    required = cfg.review_rules.get("required_fields", [])
    for r in rows.values():
        reasons = [x for x in r.get("review_reasons") or [] if not x.startswith(_DERIVED_REASONS)]
        if _ok(r):
            rid, pid = r["document_id"], parent_of.get(r["document_id"])
            unmatched = [ref for ref, m in zip(cites[rid], matches[rid])
                         if m[0] == "UNMATCHED" and ref["relationship"] in PARENT_RELATIONSHIPS]
            if pid and pid not in rows:
                reasons.append("link: parent document not found in table")
            elif rid in manual:
                pass  # a reviewer decided this link; do not second-guess it
            elif not pid and rid in rejected:
                reasons.append(rejected[rid])
            elif not pid and unmatched:
                reasons.append(f"link: cites a parent agreement that was not found ({_describe(unmatched[0])})")
            elif not pid and r.get("document_type") in _NEEDS_PARENT:
                reasons.append(f"link: {_NEEDS_PARENT[r['document_type']]} without a parent agreement")
            if rid in accepted and accepted[rid]["ambiguous"]:
                reasons.append("link: ambiguous parent match - more than one agreement fits the citation")
            na = cfg.not_applicable_for(r.get("document_type"))
            reasons += [f"missing: {n}" for n in required if n not in na and is_empty(r.get(n))]
            reasons += client_reasons.get(rid, [])
            other = rows[pid].get("client_id") if rid in manual and pid in rows else None
            if other and r.get("client_id") and other != r["client_id"]:
                reasons.append(f"client: the parent set by a reviewer belongs to another client ({codes.get(other, other)})")
            if not r.get("client_id") and r.get("client_match") != "MANUAL":
                reasons.append("client: no client named in the introduction or the opening block of page 1, nor by "
                               "its contract family")
        r["review_reasons"] = reasons
        r["needs_review"] = bool(reasons) or not _ok(r)

    return _relationship_rows(cfg, rows, cites, matches, accepted, manual, link_notes), list(tree.values())


def _link(cfg: SideConfig, r: dict, rows: dict[str, dict], slot: str, relationship: str | None, to: str | None,
          method: str | None, confidence: float | None, reason: str | None, is_parent: bool,
          status: str | None = None, ref: dict | None = None, index: int | None = None) -> dict:
    target, ref = rows.get(to) if to else None, ref or {}
    return {
        "relationship_id": f"{cfg.side}:{r['document_id']}:{slot}", "side": cfg.side,
        "client_id": r.get("client_id") or (target.get("client_id") if target else None),
        "from_document_id": r["document_id"], "from_file_name": r.get("file_name"), "from_document_type": r.get("document_type"),
        "relationship": relationship, "to_document_id": to,
        "to_file_name": target.get("file_name") if target else None,
        "to_document_type": target.get("document_type") if target else None,
        "is_parent_link": is_parent, "link_method": method, "match_status": status,
        "link_confidence": confidence, "link_reason": reason, "citation_index": index,
        "referenced_document_type": ref.get("referenced_document_type"), "referenced_title": ref.get("referenced_title"),
        "referenced_date": ref.get("referenced_date"), "referenced_identifier": ref.get("referenced_identifier"),
        "evidence_quote": ref.get("evidence_quote"), "evidence_page": ref.get("page"),
    }


def _relationship_rows(cfg: SideConfig, rows: dict[str, dict], cites: dict, matches: dict, accepted: dict,
                       manual: dict, notes: dict | None = None) -> list[dict]:
    """One row per citation (matched or not), plus a ':parent' row for a reviewer's link (kept as MANUAL) or for a
    parent that was not chosen from a citation (envelope, version). notes: link_reason of citations that matched a
    document of another client."""
    notes = notes or {}
    out = []
    for rid in sorted(rows):
        r = rows[rid]
        chosen = accepted.get(rid, {}).get("ref_index")
        refs = cites[rid]
        for i, (ref, (status, mid, conf, n, why)) in enumerate(zip(refs, matches.get(rid) or [_NO_MATCH] * len(refs))):
            if status == "UNMATCHED":
                reason = notes.get((rid, i)) or f"no uploaded document matches this citation (score >= {MATCH_THRESHOLD} needed)"
            elif status == "AMBIGUOUS":
                reason = f"{n} documents fit within {AMBIGUITY_MARGIN}; best matched on {', '.join(why)}"
            else:
                reason = f"matched on {', '.join(why)}"
            out.append(_link(cfg, r, rows, f"citation:{i}", ref["relationship"], mid, "REFERENCE_MATCH", conf, reason,
                             i == chosen, status, ref, i))
        if rid in manual:
            e = manual[rid]
            out.append(_link(cfg, r, rows, "parent", e.get("relationship"), e.get("to_document_id"), "MANUAL",
                             e.get("link_confidence"), e.get("link_reason"), e.get("to_document_id") is not None))
        elif rid in accepted and chosen is None:
            p = accepted[rid]
            out.append(_link(cfg, r, rows, "parent", p["relationship"], p["parent"], p["method"], p["confidence"],
                             p["reason"], True))
    return out


# ------------------------------------------------------------------ driver
def _keep_manual_values(cfg: SideConfig, old: dict, new: dict) -> None:
    """Reviewer corrections survive re-extraction of the same file, like MANUAL parent links: values whose provenance
    source is MANUAL (Job Aid fields, client_name and document_type) and a MANUAL client."""
    if old.get("client_match") == "MANUAL":
        new["client_id"], new["client_match"] = old.get("client_id"), "MANUAL"
    names = {f.name for f in cfg.fields} | {"client_name", "document_type"}
    manual = {n: p for n, p in _prov_map(old).items() if p.get("source") == "MANUAL" and n in names}
    if not manual:
        return
    for name in manual:
        new[name] = copy.deepcopy(old.get(name))
    if "client_name" in manual:
        new["client_name_source"] = old.get("client_name_source")
    if "document_type" in manual:
        new["document_subtype"] = old.get("document_subtype")
    if manual.keys() & {"agreement_id", "template_id"}:
        add_own_identifiers(new)
    prov = [copy.deepcopy(manual.get(p["field_name"], p)) for p in new.get("field_provenance") or []]
    prov += [copy.deepcopy(p) for n, p in manual.items() if n not in {x["field_name"] for x in prov}]
    new["field_provenance"] = prov
    new["review_reasons"] = [x for x in new.get("review_reasons") or []  # stage-1 doubts about a corrected value
                             if not (x.startswith("field:") and any(re.search(rf"\b{n}\b", x) for n in manual))
                             and not (x.startswith("classification:") and "document_type" in manual)]


def _scope(cfg: SideConfig, r: dict, registry: ClientRegistry) -> tuple[set[str], set[str]]:
    """(fetch bases, client ids) a row brings into its group: the bases of its counterparty key and aliases (recomputed
    from the text: rows stored before counterparty_aliases existed have none) and of every name of the registered
    clients they or its client_name match, plus its stored and resolved client."""
    names = [r.get("counterparty_key"), *aliases_of(cfg, r)]
    bases = party_bases({"counterparty_key": names[0], "counterparty_aliases": names[1:]})
    client, _, _ = registry.resolve(r.get("client_name"), cfg.own_entities)
    registered = {c for k in names if (c := registry.match_key(k))} | ({client} if client and client.registered else set())
    for c in registered:
        bases |= c.bases()
    return bases, {x for x in (r.get("client_id"), client and client.client_id) if x}


def load_group(cfg: SideConfig, table, seeds: list[dict], registry: ClientRegistry | None = None,
               max_rounds: int = 5) -> tuple[dict[str, dict], list[dict]]:
    """Fetch every stored row that could relate to the seeds: the seeds' own stored rows (a FAILED retry has no
    counterparty or identifiers), same counterparty (by key or alias, including former and d/b/a names, and every name
    of the same registered client), same client, shared identifiers, every document of their families
    (document_hierarchy) and reviewers' MANUAL parents. Returns (rows, their stored document_relationships rows)."""
    registry = registry or ClientRegistry()
    doc_ids = {r["document_id"] for r in seeds}
    bases, client_ids = set(), set()
    for r in seeds:
        b, c = _scope(cfg, r, registry)
        bases, client_ids = bases | b, client_ids | c
    ids = set().union(*(link_ids(r) for r in seeds)) if seeds else set()
    rows: dict[str, dict] = {}
    links: dict[str, dict] = {}
    linked: set[str] = set()
    for _ in range(max_rounds):
        new = [r for r in table.fetch_related(cfg, sorted(bases), sorted(ids), sorted(doc_ids), sorted(client_ids))
               if r["document_id"] not in rows]
        for r in new:
            rows[r["document_id"]] = r
        todo = sorted((set(rows) | doc_ids) - linked)
        if todo:
            linked |= set(todo)
            links.update((e["relationship_id"], e) for e in table.fetch_relationships(cfg, todo))
        manual_parents = {e["to_document_id"] for e in links.values()
                          if e.get("link_method") == "MANUAL" and e.get("to_document_id")}
        if not new and manual_parents <= doc_ids:
            break
        for r in new:
            b, c = _scope(cfg, r, registry)
            bases, client_ids = bases | b, client_ids | c
        ids |= set().union(*(link_ids(r) for r in new))
        doc_ids |= manual_parents
    return rows, list(links.values())


def _write_group(cfg: SideConfig, table, rows: dict[str, dict], links_in: list[dict], stored_links: list[dict],
                 before: dict[str, str | None], force=(), registry: ClientRegistry | None = None,
                 now: str | None = None) -> dict:
    """Link the group (rows, links_in: the links link_group starts from), then MERGE what changed: rows whose
    fingerprint differs from `before` or that are in `force`, links that differ from stored_links (stored links the
    group no longer has are deleted) and changed hierarchy rows. Returns counts and the ids of the written rows."""
    columns = [c["name"] for c in table_columns(cfg)]
    links, tree = link_group(cfg, rows, links_in, registry)
    ts = now or utcnow()
    changed = [r for k, r in rows.items() if k in force or fingerprint(r, columns=columns) != before.get(k)]
    for r in changed:
        r["row_updated_at"] = ts
    # links and trees change without their document changing (e.g. a cited agreement or a parent arrives), so
    # diff them separately and write only what changed
    stored = {e["relationship_id"]: e for e in stored_links}
    changed_links = [e for e in links if fingerprint(e, _LINK_VOLATILE) != fingerprint(stored.get(e["relationship_id"]), _LINK_VOLATILE)]
    for e in changed_links:
        e["linked_at"] = ts
    removed = sorted(set(stored) - {e["relationship_id"] for e in links})
    stored_tree = {h["document_id"]: h for h in table.fetch_hierarchy(cfg, sorted(rows))}
    changed_tree = [h for h in tree if fingerprint(h, _TREE_VOLATILE) != fingerprint(stored_tree.get(h["document_id"]), _TREE_VOLATILE)]
    for h in changed_tree:
        h["updated_at"] = ts
    table.upsert(cfg, changed)
    table.write_relationships(cfg, changed_links, removed)
    table.write_hierarchy(cfg, changed_tree)
    return {"written": len(changed), "relationships_written": len(changed_links), "relationships_deleted": len(removed),
            "hierarchy_written": len(changed_tree), "written_ids": sorted(r["document_id"] for r in changed)}


def _is_manual_parent(e: dict) -> bool:
    return e.get("link_method") == "MANUAL" and e.get("citation_index") is None


def relink(cfg: SideConfig, table, document_ids, *, registry: ClientRegistry | None = None,
           edit: Callable[[dict[str, dict]], None] | None = None, manual_links: dict[str, dict | None] | None = None,
           now: str | None = None) -> dict:
    """Apply a reviewer's correction to stored documents, relink their groups and MERGE what changed (the UI's Human
    review page). Hold the side's LocalResultStore lock: the link step writes through the same staging tables.

    edit(rows): changes the rows of document_ids in place (rows maps document_id -> stored row), e.g. MANUAL values.
        It runs on a copy first, so the group also covers a client or counterparty the correction introduces.
    manual_links: document_id -> the reviewer's parent link (relationship, to_document_id (None = "no parent"),
        link_confidence, link_reason), stored as '<side>:<document_id>:parent' with link_method MANUAL; or None to drop
        the reviewer's link so the linker chooses the parent again.
    Returns the counts of written rows, the ids of the written document rows and clients_changed (a client_id,
    client_match or client_name changed: run pipeline.sync_clients)."""
    registry = registry or ClientRegistry()
    manual_links = manual_links or {}
    targets = set(document_ids) | set(manual_links)
    parents = {e["to_document_id"] for e in manual_links.values() if e and e.get("to_document_id")}
    stored = {r["document_id"]: r for r in table.fetch_related(cfg, [], [], sorted(targets | parents))}
    missing = (targets | parents) - set(stored)
    if missing:
        raise ValueError(f"{cfg.side}: not in {cfg.table}: {', '.join(sorted(missing))}")
    seeds = list(stored.values())
    if edit:
        preview = copy.deepcopy({k: stored[k] for k in targets})
        edit(preview)
        seeds += list(preview.values())
    rows, stored_links = load_group(cfg, table, seeds, registry)
    columns = [c["name"] for c in table_columns(cfg)]
    before = {k: fingerprint(v, columns=columns) for k, v in rows.items()}
    clients_before = {k: (v.get("client_id"), v.get("client_match"), v.get("client_name")) for k, v in rows.items()}
    if edit:
        edit(rows)
    links_in = [e for e in stored_links if not (_is_manual_parent(e) and e.get("from_document_id") in manual_links)]
    links_in += [{**e, "relationship_id": f"{cfg.side}:{doc_id}:parent", "side": cfg.side, "from_document_id": doc_id,
                  "link_method": "MANUAL", "citation_index": None}
                 for doc_id, e in manual_links.items() if e]
    stats = _write_group(cfg, table, rows, links_in, stored_links, before, registry=registry, now=now)
    stats["clients_changed"] = any(clients_before[k] != (r.get("client_id"), r.get("client_match"), r.get("client_name"))
                                   for k, r in rows.items())
    log.info("relink %s %s: %s", cfg.side, ", ".join(sorted(targets)), stats)
    return stats


def run_linker(cfg: SideConfig, results, table, *, registry: ClientRegistry | None = None, now: str | None = None,
               batch_size: int = 1000) -> dict:
    """Load pending stage-1 results, relink their groups, MERGE changed document, relationship and hierarchy rows,
    then mark the results loaded. A crash before mark_loaded leaves the results pending, so the next run repairs
    all three tables."""
    stats = {"pending": 0, "written": 0, "skipped_failed_retries": 0, "relationships_written": 0,
             "relationships_deleted": 0, "hierarchy_written": 0}
    columns = [c["name"] for c in table_columns(cfg)]
    while True:
        pending = results.list_pending(cfg.side, limit=batch_size)
        if not pending:
            break
        new_rows = {row["document_id"]: row for _, row in pending}
        existing, stored_links = load_group(cfg, table, list(new_rows.values()), registry)
        before = {k: fingerprint(v, columns=columns) for k, v in existing.items()}
        for k, new in list(new_rows.items()):
            old = existing.get(k)
            if not old:
                continue
            if new.get("processing_status") != "SUCCESS" and old.get("processing_status") == "SUCCESS":
                del new_rows[k]  # a failed retry never overwrites a good row
                stats["skipped_failed_retries"] += 1
                continue
            _keep_manual_values(cfg, old, new)
        rows = {**existing, **new_rows}
        done = _write_group(cfg, table, rows, stored_links, stored_links, before, set(new_rows), registry, now)
        results.mark_loaded(cfg.side, [h for h, _ in pending])
        stats["pending"] += len(pending)
        for k in ("written", "relationships_written", "relationships_deleted", "hierarchy_written"):
            stats[k] += done[k]
        log.info("linker %s: %d pending, %d rows written, %d relationships written, %d deleted, %d hierarchy rows written",
                 cfg.side, len(pending), done["written"], done["relationships_written"], done["relationships_deleted"],
                 done["hierarchy_written"])
        if len(pending) < batch_size:
            break
    return stats
