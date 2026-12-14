"""Clients: the companies Cotality contracts with (the customer on the sell side, the supplier on the vendor side).

Stage 1 extracts each document's client_name from the parties clause of its introduction (its first paragraph, on page
1 or after a cover page), or else from the opening block of page 1. The linker turns it into client_id (client_match
says how):
  REGISTRY  the name matches a client registered in config/clients.json (fixed client_id and client_code)
  AUTO      an unregistered name: the client is created automatically with client_id = UUIDv5 of 'client/<normalised
            name>', so the same name always gets the same id (registering it later keeps that id)
  FAMILY    the document's own name gave no client, or another one: it takes the client of its contract family
  MANUAL    set by a reviewer; the pipeline never changes it (client_id NULL = the document has no client)
A contract family has one client, and documents of two different clients are never linked.
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

from .normalize import counterparty_aliases, counterparty_base, is_own_entity, legal_name_key
from .settings import CONFIG_DIR

CLIENTS_FILE = CONFIG_DIR / "clients.json"
CLIENT_NAME_SOURCES = ["PARTIES_CLAUSE", "OPENING_BLOCK"]
CLIENT_MATCHES = ("REGISTRY", "AUTO", "FAMILY", "MANUAL")
AUTHORITATIVE = ("REGISTRY", "MANUAL")  # never replaced by the family's client
_CODE = re.compile(r"[A-Z0-9]+(?:_[A-Z0-9]+)*")


@dataclass(frozen=True)
class Client:
    client_id: str
    client_code: str
    client_name: str
    registered: bool
    aliases: tuple[str, ...]  # normalised names; 'x*' also matches every name that starts with 'x '

    def bases(self) -> set[str]:
        """counterparty_base of every alias (for fetching stored documents of the client by counterparty)."""
        return {b for a in self.aliases if (b := counterparty_base(a.rstrip("*")))}


def auto_client_id(key: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"client/{key}"))


class ClientRegistry:
    """The registered clients of config/clients.json and the names they appear under."""

    def __init__(self, clients=()):
        self.clients: tuple[Client, ...] = tuple(clients)
        self._by_id = {c.client_id: c for c in self.clients}
        self._codes = {c.client_code for c in self.clients}
        self._exact: dict[str, Client] = {}
        self._prefix: list[tuple[str, Client]] = []
        for c in self.clients:
            for a in c.aliases:
                if a.endswith("*"):
                    self._prefix.append((a[:-1], c))
                else:
                    self._exact[a] = c
        self._prefix.sort(key=lambda x: (-len(x[0]), x[0]))  # the longest prefix wins

    @classmethod
    def load(cls, path: str | Path | None = None) -> ClientRegistry:
        """Load and validate config/clients.json; every problem is reported in one ValueError."""
        path = Path(path or CLIENTS_FILE)
        raw = json.loads(path.read_text(encoding="utf-8"))
        clients, errors = [], []
        ids, codes, names = {}, {}, {}
        for i, e in enumerate(raw.get("clients") or []):
            where = f"{path.name} clients[{i}]"
            try:
                cid = str(uuid.UUID(str(e.get("client_id"))))
            except ValueError:
                errors.append(f"{where}: client_id {e.get('client_id')!r} is not a UUID")
                continue
            code, name = e.get("client_code") or "", (e.get("client_name") or "").strip()
            if not _CODE.fullmatch(code):
                errors.append(f"{where}: client_code {code!r} must be upper-case letters and digits joined by _")
            if not name:
                errors.append(f"{where}: client_name is empty")
            for value, seen, what in ((cid, ids, "client_id"), (code, codes, "client_code")):
                if value in seen:
                    errors.append(f"{where}: {what} {value!r} is also used by {seen[value]}")
                seen.setdefault(value, code)
            aliases = []
            for a in [name, code, *(e.get("aliases") or [])]:
                prefix = str(a).strip().endswith("*")
                key = legal_name_key(str(a).strip().rstrip("*"))
                if not key:
                    errors.append(f"{where}: alias {a!r} is empty after normalisation")
                    continue
                alias = key + ("*" if prefix else "")
                if alias in aliases:
                    continue
                if names.get(alias, code) != code:
                    errors.append(f"{where}: alias {a!r} ({alias}) is also an alias of {names[alias]}")
                names[alias] = code
                aliases.append(alias)
            clients.append(Client(cid, code, name, True, tuple(aliases)))
        if errors:
            raise ValueError(f"invalid {path}: " + "; ".join(errors))
        return cls(clients)

    def get(self, client_id: str | None) -> Client | None:
        return self._by_id.get(client_id)

    def match_key(self, key: str | None) -> Client | None:
        """The registered client of a normalised name: an exact alias, else the longest matching prefix alias."""
        if not key:
            return None
        if key in self._exact:
            return self._exact[key]
        return next((c for p, c in self._prefix if key == p or key.startswith(p + " ")), None)

    def auto_client(self, key: str) -> Client:
        """The client created for an unregistered normalised name."""
        cid = auto_client_id(key)
        code = re.sub(r"[^A-Z0-9]+", "_", key.upper()).strip("_")
        if code in self._codes:  # a registered client already has this code
            code = f"{code}_{cid[:8].upper()}"
        return Client(cid, code, key, False, (key,))

    def resolve(self, name: str | None, own_entities=()) -> tuple[Client | None, str | None, list[str]]:
        """(client, client_match, review reasons) for a client name as written in a document. The name matches a
        registered client by itself or by a former or d/b/a name it states ('X f/k/a Y'); otherwise it is an AUTO
        client. No client for an empty name or one of our own entities."""
        key = legal_name_key(name)
        if not key or is_own_entity(key, own_entities):
            return None, None, []
        if hit := self.match_key(key):
            return hit, "REGISTRY", []
        hits = {c.client_id: c for a in counterparty_aliases(None, name, key, own_entities) if (c := self.match_key(a))}
        if len(hits) == 1:
            return next(iter(hits.values())), "REGISTRY", []
        reasons = [f"client: name matches more than one registered client "
                   f"({', '.join(sorted(c.client_code for c in hits.values()))})"] if hits else []
        return self.auto_client(key), "AUTO", reasons

    def digest(self) -> str:
        """Fingerprint of the registry: a change relinks the stored results."""
        data = [[c.client_id, c.client_code, c.client_name, list(c.aliases)] for c in self.clients]
        return hashlib.sha256(json.dumps(data, sort_keys=True).encode("utf-8")).hexdigest()


def client_rows(registry: ClientRegistry, references, current: dict[str, dict]) -> tuple[list[dict], list[str]]:
    """The clients table (without updated_at): every registered client, plus every unregistered client a document
    refers to, named after the name most of its AUTO documents use.
    references: (client_id, client_match, client_name, number of documents) over both document tables.
    current: the table's rows by client_id; an unregistered client no AUTO document names any more (only FAMILY or
    MANUAL references are left) keeps its row. Returns (rows, warnings)."""
    out = {c.client_id: {"client_id": c.client_id, "client_code": c.client_code, "client_name": c.client_name,
                         "registered": True, "name_aliases": list(c.aliases)} for c in registry.clients}
    names: dict[str, Counter] = defaultdict(Counter)
    referenced = set()
    for cid, match, name, n in references:
        if not cid or cid in out:
            continue
        referenced.add(cid)
        key = legal_name_key(name)
        if match == "AUTO" and key and auto_client_id(key) == cid:
            names[cid][name] += n
    warnings = []
    for cid in sorted(referenced):
        if names[cid]:
            name = min(names[cid].items(), key=lambda x: (-x[1], len(x[0]), x[0]))[0]
            c = registry.auto_client(legal_name_key(name))
            out[cid] = {"client_id": cid, "client_code": c.client_code, "client_name": name, "registered": False,
                        "name_aliases": list(c.aliases)}
        elif cid in current:  # not registered any more (registered clients are already in out)
            out[cid] = {**{k: current[cid].get(k) for k in ("client_id", "client_code", "client_name", "name_aliases")},
                        "registered": False}
        else:
            warnings.append(f"client_id {cid} is used by documents but is neither in config/clients.json nor the "
                            "client of an AUTO document; add it to config/clients.json")
    return sorted(out.values(), key=lambda r: (r["client_code"] or "", r["client_id"])), warnings
