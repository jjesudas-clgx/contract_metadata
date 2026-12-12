"""Deterministic clean-up of LLM output: type coercion, canonical forms, quote verification."""
from __future__ import annotations

import bisect
import re
import unicodedata
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

_DATE_FORMATS = ["%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%d-%b-%Y", "%d %B %Y", "%B %d, %Y", "%b %d, %Y", "%Y/%m/%d",
                 "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%d.%m.%Y"]
_ENTITY_SUFFIXES = {"inc", "incorporated", "llc", "l l c", "ltd", "limited", "lp", "llp", "plc", "corp", "corporation",
                    "co", "company", "na", "n a", "sa", "s a", "spa", "s p a", "ag", "gmbh", "bv", "nv", "pte", "pty", "the"}
_GENERIC_FIRST = {"first", "bank", "national", "american", "united", "citizens", "state", "new", "global", "general",
                  "international", "north", "south", "east", "west", "great", "home", "us", "the"}


def to_date(v) -> str | None:
    if v in (None, ""):
        return None
    if isinstance(v, datetime):
        return v.date().isoformat()
    if isinstance(v, date):
        return v.isoformat()
    s = re.sub(r"(\d)(st|nd|rd|th)\b", r"\1", str(v).strip())
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def to_number(v) -> str | None:
    """NUMERIC values are carried as strings to avoid float rounding (BigQuery accepts both)."""
    if v in (None, "") or isinstance(v, bool):
        return None
    s = str(v).strip()
    pct = s.endswith("%")
    s = re.sub(r"[^\d.\-]", "", s)
    try:
        d = Decimal(s)
    except InvalidOperation:
        return None
    if pct:
        d = d / 100
    return format(d.normalize(), "f")


def to_int(v) -> int | None:
    n = to_number(v)
    return int(Decimal(n)) if n is not None else None


def to_bool(v) -> bool | None:
    if isinstance(v, bool):
        return v
    if v is None:
        return None
    s = str(v).strip().lower()
    if s in ("true", "yes", "y", "1"):
        return True
    if s in ("false", "no", "n", "0"):
        return False
    return None


def to_str(v) -> str | None:
    if v is None:
        return None
    s = re.sub(r"\s+", " ", str(v)).strip()
    return s or None


_SCALAR = {"string": to_str, "date": to_date, "integer": to_int, "number": to_number, "boolean": to_bool}


def coerce(value, ftype: str, struct_fields=()):
    if ftype in _SCALAR:
        return _SCALAR[ftype](value)
    if ftype == "string_list":
        items = value if isinstance(value, list) else ([value] if value not in (None, "") else [])
        return [s for s in (to_str(x) for x in items) if s]
    if ftype == "struct":
        if not isinstance(value, dict):
            return None
        out = {n: _SCALAR[t](value.get(n)) for n, t in struct_fields}
        return out if any(x is not None for x in out.values()) else None
    if ftype == "struct_list":
        items = value if isinstance(value, list) else []
        out = [coerce(x, "struct", struct_fields) for x in items]
        return [x for x in out if x]
    raise ValueError(ftype)


def is_empty(v) -> bool:
    return v is None or v == [] or v == {}


def normalize_payment_terms(v: str | None) -> str | None:
    if not v:
        return v
    m = re.fullmatch(r"(?i)\s*(?:net\s*)?(\d{1,3})\s*(?:days?)?(?:\s*net)?\s*", v)
    return f"Net {int(m.group(1))}" if m else v


def normalize_currency(v: str | None) -> str | None:
    if not v:
        return v
    s = v.strip().upper()
    aliases = {"$": "USD", "US$": "USD", "US DOLLARS": "USD", "DOLLARS": "USD", "€": "EUR", "EURO": "EUR", "EUROS": "EUR",
               "£": "GBP", "POUNDS": "GBP", "POUNDS STERLING": "GBP"}
    return aliases.get(s, s)


def counterparty_key(name: str | None) -> str | None:
    """'Guy Carpenter & Company, LLC' and 'GUY CARPENTER & CO.' -> 'guy carpenter'."""
    if not name:
        return None
    s = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    s = re.split(r"\b(?:dba|d/b/a|f/k/a|fka|a/k/a)\b", s)[0]
    s = s.replace("&", " and ")
    s = re.sub(r"[^a-z0-9 ]", " ", s)
    tokens = s.split()
    while tokens and (tokens[-1] in _ENTITY_SUFFIXES or tokens[-1] == "and"):
        tokens.pop()
    # strip two-token suffixes like "l l c" / "s p a" that survive punctuation removal
    joined = " ".join(tokens)
    for suf in ("l l c", "s p a", "n a", "s a"):
        if joined.endswith(" " + suf):
            joined = joined[: -len(suf) - 1]
    return joined.strip() or None


def counterparty_base(key: str | None) -> str | None:
    """First word of the counterparty key (two words when the first is generic, e.g. 'first american')."""
    if not key:
        return None
    t = key.split()
    return " ".join(t[:2]) if t[0] in _GENERIC_FIRST and len(t) > 1 else t[0]


# ------------------------------------------------------------------ counterparty aliases (renames, d/b/a names)
_ALIAS_PHRASE = re.compile(
    r"\b(?:formerly known as|formerly|f/k/a|f\.k\.a\.?|fka|a/k/a|a\.k\.a\.?|also known as|(?:is |are )?now known as|"
    r"successor[\s-]+in[\s-]+interest to|successor to|predecessor[\s-]+in[\s-]+interest to|"
    r"d/b/a|d\.b\.a\.?|dba|doing business as)(?=\s)", re.I)
_NAME_DELIMS = r"[()\[\]{}\u201c\u201d\";:]"
_LEGAL_SUFFIX = re.compile(r"\b(?:L\.?\s?L\.?\s?C|L\.?\s?L\.?\s?P|L\.?\s?P|Inc|Incorporated|Corp|Corporation|Co|Company|"
                           r"Ltd|Limited|PLC|N\.\s?A|GmbH)\b\.?", re.I)
_ALIAS_JUNK = {"in", "is", "are", "all", "its", "their", "agreement", "agreements", "amendment", "amendments", "exhibit",
               "exhibits", "order", "orders", "sow", "sows", "reference", "references", "related", "deleted", "replaced",
               "party", "parties", "herein", "hereto", "hereby", "shall", "between", "dated", "effective", "division",
               "divisions", "subsidiary", "subsidiaries", "affiliate", "affiliates"}
# single words that are a role or a generic noun, not a name ("Supplier, formerly ...", "Oracle DBA Services")
_NOT_A_NAME = {"customer", "client", "supplier", "vendor", "provider", "licensee", "licensor", "seller", "buyer",
               "purchaser", "contractor", "consultant", "subscriber", "agent", "services", "service", "solutions",
               "systems", "support", "group", "holdings", "company", "technologies", "technology", "software", "data"}
_SENTENCE_END = r"(?:(?<=[a-z]{2})|(?<=[0-9]{2})|(?<=[A-Z]{3}))\.\s+(?=[A-Z0-9])"  # not after 'L.P.', 'Co.', 'No. 1'
_ENUMERATOR = r"^\s*\(?(?:\d{1,2}|[a-z]|[ivx]{1,4})[.)]\s+"                        # '1. ', '(b) ', 'iv. '


def _words(s: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", s.lower()).split())


def _is_own(key: str, own: list[str]) -> bool:
    return any(f" {o} " in f" {key} " for o in own if o)


def is_own_entity(key: str | None, own_entities=()) -> bool:
    """True when a normalised name contains one of our own company names (config own_entities: CoreLogic, Cotality, ...)."""
    return bool(key) and _is_own(key, [_words(o) for o in own_entities])


def legal_name_key(name: str | None) -> str | None:
    """counterparty_key of a party name as written in a parties clause, without what follows the name itself: a former,
    d/b/a, successor or 'now known as' name, a defined-term label or an entity description, and without partnership
    suffixes. 'NTT DATA Services, LLC (successor in interest to Dell Marketing L.P.)' -> 'ntt data services';
    'loanDepot.com, LLC, a Delaware limited liability company ("Client")' -> 'loandepot com'."""
    if not name:
        return None
    s = " ".join(name.replace("\u2019", "'").split())
    m = _ALIAS_PHRASE.search(s)
    if m:
        s = s[:m.start()]
    s = re.split(r"\(\s*[\u201c\u201d\"']|(?i:,\s+an?\s|\s(?:n/k/a|n\.k\.a\.?)\s)", s)[0]
    key = counterparty_key(s)
    return re.sub(r" (?:l l p|l p|p c|p l c)$", "", key) if key else None


def _plausible(key: str, own: list[str]) -> bool:
    t = key.split()
    return 1 <= len(t) <= 6 and len(key) >= 3 and not set(t) & _ALIAS_JUNK and key not in _NOT_A_NAME \
        and not _is_own(key, own)


def _name_key(s: str) -> str | None:
    """counterparty_key of a name candidate, None unless it starts like a name (capital letter or digit)."""
    s = re.sub(r"(?i)^\s*the\s+", "", s).strip(" ,.")
    return counterparty_key(s) if re.match(r"[A-Z0-9]", s) else None


def _name_before(window: str, own_key: str | None) -> str | None:
    """Key of the name just before an alias phrase: the document's own counterparty when the text ends with it
    ('... and NTT DATA Services, LLC (successor in interest to'), otherwise the name after the last delimiter,
    sentence end, list number or 'between' / 'and' / 'by' ..."""
    last = None
    for last in _ALIAS_PHRASE.finditer(window):
        pass
    if last:
        window = window[last.end():]
    prev = None
    while prev != window:  # drop trailing '(“Customer”)', ', a Michigan limited liability company' and punctuation
        prev = window
        window = window.rstrip(" ,([{\u201c\"")
        window = re.sub(r"\s*[(\[][^()\[\]]*[)\]]$", "", window)
        window = re.sub(r",\s+an?\s+[^,()\[\]]*$", "", window)
    seg = re.split(_SENTENCE_END, re.split(_NAME_DELIMS, window)[-1])[-1]
    seg = re.sub(_ENUMERATOR, "", seg)
    key = counterparty_key(seg)
    if own_key and key and (key == own_key or key.endswith(" " + own_key)):
        return own_key
    return _name_key(re.split(r"\b(?i:between|among|by|with|and|from)\s+(?=[A-Z0-9])", seg)[-1])


def _names_after(s: str) -> list[str | None]:
    """Keys of the name(s) right after an alias phrase; 'X d/b/a A and B' names two (each of at least two words)."""
    s = _ALIAS_PHRASE.split(s.lstrip(" \u201c\"'"))[0]
    s = re.split(_NAME_DELIMS, s)[0]
    s = re.split(r",\s+an?\s", s)[0]
    m = _LEGAL_SUFFIX.search(s)
    s = s[:m.end()] if m else re.split(_SENTENCE_END + r"|(?i:\s+(?:is|are|was|were|shall|will|has|have|who|which|that)"
                                       r"\s)", s)[0]
    keys = [_name_key(p) for p in re.split(r"(?i)\s+and\s+", s)]
    if len(keys) > 1 and all(k and len(k.split()) >= 2 for k in keys):
        return keys
    return [_name_key(s)]


def _alias_statements(text: str | None, own_key: str | None) -> list[list[str | None]]:
    t = re.sub(r"\s+", " ", (text or "").replace("\u2019", "'"))
    return [[_name_before(t[max(0, m.start() - 160):m.start()], own_key), *_names_after(t[m.end():m.end() + 160])]
            for m in _ALIAS_PHRASE.finditer(t)]


def counterparty_aliases(text: str | None, name: str | None, own_key: str | None = None, own_entities=()) -> list[str]:
    """Other names of the document's counterparty, as counterparty keys: former names, predecessors and d/b/a names
    stated in the counterparty name or the page text, e.g. 'United Wholesale Mortgage, LLC f/k/a United Shore Financial
    Services, LLC' or 'NTT DATA Services, LLC (successor in interest to Dell Marketing L.P.)'. Only statements that
    name the counterparty itself (or a shorter or longer form of its name) count, and own entities (e.g. CoreLogic's
    own renames) are never aliases."""
    own_key = own_key or counterparty_key(name)
    own = [_words(o) for o in own_entities]
    if not own_key or _is_own(own_key, own):
        return []
    parent: dict[str, str] = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for keys in _alias_statements(name, own_key) + _alias_statements(text, own_key):
        keys = [k for k in keys if k and (k == own_key or _plausible(k, own))]
        for k in keys[1:]:
            parent[find(k)] = find(keys[0])
    for k in list(parent):  # 'ntt data' or 'ntt data services inc' in a statement is the counterparty itself
        if f"{k} ".startswith(f"{own_key} ") or f"{own_key} ".startswith(f"{k} "):
            parent[find(k)] = find(own_key)
    if own_key not in parent:
        return []
    root = find(own_key)
    return sorted(k for k in parent if k != own_key and find(k) == root)


def _squash(s: str) -> str:
    s = unicodedata.normalize("NFKC", s).lower()
    s = s.replace("\u2019", "'").replace("\u2018", "'").replace("\u201c", '"').replace("\u201d", '"')
    return re.sub(r"[^0-9a-z]", "", s)  # drops whitespace, so small-caps artifacts like 'T HIS A MENDMENT' still match


def _words(s: str) -> list[str]:
    return re.findall(r"[0-9a-z]+", unicodedata.normalize("NFKC", s).lower())


def _in_order(quote: list[str], text: list[str], max_gap: int = 20) -> bool:
    """The quote's words occur in the text in order, each within max_gap words of the previous one, with up to 10%
    of the words (never numbers) missing. Table layouts read row by row interleave columns ('Name: John Fisher Name:
    Garret Gray'), so a quote of one column is not contiguous in the text layer."""
    max_miss = len(quote) // 10
    where: dict[str, list[int]] = {}
    for i, w in enumerate(text):
        where.setdefault(w, []).append(i)
    for anchor in range(max_miss + 1):
        if any(c.isdigit() for w in quote[:anchor] for c in w):
            break
        for start in where.get(quote[anchor], []):
            pos, miss = start, anchor
            for w in quote[anchor + 1:]:
                hits = where.get(w, [])
                j = bisect.bisect_right(hits, pos)
                if j < len(hits) and hits[j] - pos <= max_gap:
                    pos = hits[j]
                else:
                    miss += 1
                    if miss > max_miss or any(c.isdigit() for c in w):
                        break
            else:
                return True
    return False


def _found(quote: str, on_page: str | None, whole: str) -> bool:
    q = _squash(quote)
    if (on_page is not None and q in _squash(on_page)) or q in _squash(whole):
        return True
    words = _words(quote)
    if len(words) < 4:
        return False
    return (on_page is not None and _in_order(words, _words(on_page))) or _in_order(words, _words(whole))


def verify_quote(quote: str | None, page_texts: list[str], page: int | None = None) -> bool | None:
    """True if the evidence quote occurs in the text layer, verbatim apart from whitespace, case and punctuation, or
    as its words in order with small gaps (columns interleaved by the text layer; at least 4 words). Snippets joined
    with '...' are checked one by one. None when there is nothing to check against."""
    if not quote or not any(t.strip() for t in page_texts):
        return None
    if len(_squash(quote)) < 4:
        return None
    on_page = page_texts[page - 1] if page and 1 <= page <= len(page_texts) else None
    whole = "\n".join(page_texts)
    parts = [p for p in re.split(r"\.{3,}|\u2026", quote) if len(_squash(p)) >= 4] or [quote]
    return all(_found(p, on_page, whole) for p in parts)


def title_tokens(s: str | None) -> set[str]:
    if not s:
        return set()
    stop = {"the", "of", "to", "and", "for", "a", "an", "between", "dated", "agreement", "no", "number"}
    return {t for t in re.findall(r"[a-z0-9]+", s.lower()) if t not in stop}


_KINDS = (("amendment", r"amendments?|amend|amdt|amd"), ("addendum", r"addend(?:um|a)?"),
          ("sow", r"statements? of work|sows?"), ("schedule", r"schedules?"), ("supplement", r"supplements?"),
          ("exhibit", r"exhibits?"), ("change order", r"change orders?"), ("order", r"order forms?|orders?"),
          ("renewal", r"renewals?"))
_KIND = "(?P<kind>" + "|".join(p for _, p in _KINDS) + r")\b"
_UNITS = "one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen " \
         "eighteen nineteen".split()
_UNIT_ORDINALS = "first second third fourth fifth sixth seventh eighth ninth tenth eleventh twelfth thirteenth " \
                 "fourteenth fifteenth sixteenth seventeenth eighteenth nineteenth".split()
_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50}
_TEN_ORDINALS = {"twentieth": 20, "thirtieth": 30, "fortieth": 40, "fiftieth": 50}


def _number_words(units: list[str], tens: dict[str, int]) -> tuple[str, dict[str, int]]:
    values = {w: i for i, w in enumerate(units, 1)} | dict(tens)
    values |= {f"{t} {u}": n + i for t, n in _TENS.items() for i, u in enumerate(units[:9], 1)}
    return "(?P<w>" + "|".join(sorted(values, key=len, reverse=True)) + ")", values


_CARDINAL_RE, _CARDINALS = _number_words(_UNITS, _TENS)
_ORDINAL_RE, _ORDINALS = _number_words(_UNIT_ORDINALS, _TEN_ORDINALS)
_NUMBERED = (re.compile(rf"\b{_KIND}\s*(?:no\.?|number|#)?\s*(?P<n>\d{{1,3}})\b"),         # Amendment No. 22, SOW #3
             re.compile(rf"\b{_KIND}\s+(?:no\.?\s*|number\s+)?{_CARDINAL_RE}\b"),          # Amendment One
             re.compile(rf"\b(?P<n>\d{{1,3}})(?:st|nd|rd|th)\s+{_KIND}"),                   # 22nd Amendment
             re.compile(rf"\b{_ORDINAL_RE}\s+{_KIND}"))                                     # Twenty-Second Amendment


def title_ordinals(title: str | None) -> set[tuple[str, int]]:
    """Numbered parts named by a title, read from its own name (the words before ' to '):
    'Amendment No. 22 to the Master Services Agreement' -> {('amendment', 22)}; 'Second Addendum' -> {('addendum', 2)}.
    Letters (Schedule A-4.1) and years are not numbers here."""
    t = " ".join(re.sub(r"[-\u2010-\u2015]", " ", (title or "").lower()).split())
    own = re.split(r"\bto\b", t, maxsplit=1)[0].strip() or t
    out = set()
    for rx in _NUMBERED:
        for m in rx.finditer(own):
            n = int(m.group("n")) if "n" in m.groupdict() and m.group("n") else \
                (_CARDINALS.get(m.group("w")) or _ORDINALS.get(m.group("w")))
            kind = next(k for k, p in _KINDS if re.fullmatch(p, m.group("kind")))
            if n and 1 <= n <= 199:
                out.add((kind, n))
    return out


def jaccard(a: set, b: set) -> float:
    return len(a & b) / len(a | b) if a and b else 0.0


def shingles(text: str | None, k: int = 5) -> set[str]:
    words = re.findall(r"[a-z0-9]+", (text or "").lower())
    return {" ".join(words[i:i + k]) for i in range(max(0, len(words) - k + 1))}
