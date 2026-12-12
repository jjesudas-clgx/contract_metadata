"""Job Aid metadata extraction: one call per document that reads the whole document for every Job Aid field.

The system prompts (prompts/metadata_seller.txt: 42 sell-side fields, prompts/metadata_vendor.txt: the 19 buy-side
fields) are the contract team's Job Aid extraction prompts, used verbatim, as is the user message (the document
text, then a JSON template of the answer). The answer's keys are the snake_case names before each field heading
('agreement_id (Field 1 - Agreement ID / AR Number) | type: text | ...'); each value is an object with value,
evidence, page and confidence.

map_answer() turns an answer into this pipeline's fields. A config field takes the key of its own name unless its
"metadata" entry says otherwise: {"key": k} renames, {"keys": {sub-field: k, ...}} composes a struct from several
keys, and "transform" converts the value to the column's form (TRANSFORMS).
"""
from __future__ import annotations

import json
import re
from functools import lru_cache

from .config import FieldSpec, SideConfig
from .normalize import to_number, to_str
from .parse import ParsedDocument
from .settings import PROMPTS_DIR

DOCUMENT_MAP_KEY = "document_map"
ANSWER_KEYS = ("value", "evidence", "page", "confidence")
_FIELD_HEADING = re.compile(r"^([a-z][a-z0-9_]*) \(Field .*? \| type: ([^|\n]+)", re.MULTILINE)
_PERCENT = re.compile(r"\s*(\d+(?:\.\d+)?)\s*%\s*")


@lru_cache(maxsize=None)
def system_prompt(name: str) -> str:
    """prompts/<name>.txt as is (no placeholders: the prompts contain '$' amounts)."""
    return (PROMPTS_DIR / f"{name}.txt").read_text(encoding="utf-8").removesuffix("\n")


@lru_cache(maxsize=None)
def answer_keys(name: str) -> tuple[str, ...]:
    """The output keys of a metadata prompt, in prompt order."""
    keys = tuple(m.group(1) for m in _FIELD_HEADING.finditer(system_prompt(name)))
    if not keys:
        raise ValueError(f"no field headings in prompts/{name}.txt")
    if len(keys) != len(set(keys)):
        raise ValueError(f"duplicate field keys in prompts/{name}.txt")
    return keys


def _sources(f: FieldSpec) -> dict[str | None, str]:
    """{sub-field (None for the whole value): answer key} of a field."""
    m = f.metadata or {}
    return dict(m["keys"]) if "keys" in m else {None: m.get("key", f.name)}


def metadata_fields(cfg: SideConfig) -> list[FieldSpec]:
    """The fields the metadata call answers: those whose answer keys are all in the prompt."""
    keys = set(answer_keys(cfg.metadata_prompt))
    return [f for f in cfg.fields if set(_sources(f).values()) <= keys]


def check_mapping(cfg: SideConfig) -> list[str]:
    """Problems with a side's mapping (for tests and checks): unknown keys or transforms, unused prompt keys."""
    keys = answer_keys(cfg.metadata_prompt)
    problems, used = [], set()
    for f in cfg.fields:
        src = set(_sources(f).values())
        used |= src
        if (f.metadata or {}).get("transform") not in (None, *TRANSFORMS):
            problems.append(f"{f.name}: unknown transform {f.metadata['transform']!r}")
        if f.metadata and not src <= set(keys):
            problems.append(f"{f.name}: keys not in the prompt: {sorted(src - set(keys))}")
    problems += [f"prompt key {k!r} is not mapped to a field" for k in keys if k not in used]
    return problems


def document_body(doc: ParsedDocument) -> str:
    """The document text in pages ('--- Page n ---'); scanned pages are read from the attached PDF, or are
    transcriptions when the document was too large to attach."""
    if doc.ocr_needed and len(doc.sparse_pages) == doc.page_count:
        return "The document is attached as a PDF of page images, in page order."
    text = "\n\n".join(f"--- Page {n} ---\n{t}" for n, t in enumerate(doc.page_texts, start=1))
    if doc.ocr_needed:
        pages = ", ".join(map(str, doc.sparse_pages))
        text += (f"\n\nPages {pages} have no text layer: read them from the attached PDF (page images, in page "
                 "order).")
    if doc.transcribed_pages:
        which = "All pages" if len(doc.transcribed_pages) == doc.page_count else \
            "Pages " + ", ".join(map(str, doc.transcribed_pages))
        text += f"\n\n{which} are transcriptions of scanned page images."
    return text


def user_message(cfg: SideConfig, doc: ParsedDocument) -> str:
    keys = answer_keys(cfg.metadata_prompt)
    template = json.dumps({DOCUMENT_MAP_KEY: [], **{k: dict.fromkeys(ANSWER_KEYS) for k in keys}}, indent=2)
    shapes = "".join(
        f"The value of {src[None]} is a list of objects with the keys "
        f"{', '.join(n for n, _ in f.struct_fields)} (numbers without currency symbols).\n"
        for f in metadata_fields(cfg) if f.type == "struct_list" and None in (src := _sources(f))
    )
    return (f"<document>\n{document_body(doc)}\n</document>\n\n"
            "Return ONLY a JSON object with exactly these keys. Each field is an object with "
            "value, evidence, page and confidence. Use null where the document does not state the field.\n"
            f"{shapes}{template}")


# --- answer -> fields ------------------------------------------------------------------------------------------

def _days_notice(v):
    n = to_number(v) if not isinstance(v, str) or re.fullmatch(r"\s*\d+\s*", v) else None
    if n is None:
        return to_str(v)
    return f"{int(float(n))} days prior to expiration"


def _join(v):
    if isinstance(v, list):
        return "; ".join(s for s in (to_str(x) for x in v) if s) or None
    return to_str(v)


def _name_title(v):
    if isinstance(v, dict) or v is None:
        return v
    s = to_str(_join(v))
    if not s:
        return None
    name, sep, title = s.partition(", ")
    return {"name": name.strip(), "title": title.strip() if sep else None}


def _percent_text(v):
    if isinstance(v, dict) or v is None:
        return v
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        pct = v * 100 if v < 1 else v
        return {"percent": f"{pct}%", "description": f"{pct:g}%"}
    s = to_str(_join(v))
    if not s:
        return None
    return {"percent": s if _PERCENT.fullmatch(s) else None, "description": s}


def _yes_no(v):
    if isinstance(v, bool):
        return "Yes" if v else "No"
    return to_str(v)


TRANSFORMS = {
    "days_notice": _days_notice,  # 90 -> '90 days prior to expiration'
    "join": _join,  # ['Fixed Fee / Lump Sum', 'Tiered'] -> 'Fixed Fee / Lump Sum; Tiered'
    "name_title": _name_title,  # 'Dana Brooks, VP, Procurement' -> {name: 'Dana Brooks', title: 'VP, Procurement'}
    "percent_text": _percent_text,  # '3%' -> {percent: '3%' (0.03 once coerced), description: '3%'}
    "yes_no": _yes_no,  # true -> 'Yes'
}


def _entry(answer: dict, key: str) -> dict:
    e = answer.get(key)
    if e is None:
        return {}
    if not isinstance(e, dict) or not any(k in e for k in ANSWER_KEYS):  # a bare value instead of the object
        return {"value": e}
    return e


def _blank(v) -> bool:
    return v is None or v == "" or v == [] or v == {}


def page_of(v) -> int | None:
    """First page number of an answer's page (a number, '3', '3-4', [3, 5], ...)."""
    if isinstance(v, list):
        return next((p for p in map(page_of, v) if p), None)
    if isinstance(v, bool) or v is None:
        return None
    m = re.search(r"\d+", str(v))
    return int(m.group()) if m and int(m.group()) > 0 else None


def evidence_of(v) -> str | None:
    if isinstance(v, list):
        return " ... ".join(s for s in map(evidence_of, v) if s) or None
    if isinstance(v, dict):
        return to_str(json.dumps(v, ensure_ascii=False))
    return to_str(v)


def _confidence(v) -> float | None:
    try:
        return min(max(float(v), 0.0), 1.0)
    except (TypeError, ValueError):
        return None


def map_answer(cfg: SideConfig, answer: dict) -> dict[str, dict]:
    """{field name: {value, page, quote, confidence, answered}} for the fields the metadata call answers. Values are
    raw (transformed but not yet coerced: the extractor coerces them to the column type); answered is False when
    the answer left out the field's key(s)."""
    out = {}
    for f in metadata_fields(cfg):
        src = _sources(f)
        if None in src:
            e = _entry(answer, src[None])
            item = {"value": e.get("value"), "page": page_of(e.get("page")), "quote": evidence_of(e.get("evidence")),
                    "confidence": _confidence(e.get("confidence"))}
        else:  # a struct composed of several keys
            parts = {sub: _entry(answer, key) for sub, key in src.items()}
            found = [e for e in parts.values() if not _blank(e.get("value"))]
            quotes = [q for q in (evidence_of(e.get("evidence")) for e in found) if q]
            confs = [c for c in (_confidence(e.get("confidence")) for e in found) if c is not None]
            item = {"value": {sub: e.get("value") for sub, e in parts.items()},
                    "page": next((p for p in (page_of(e.get("page")) for e in found) if p), None),
                    "quote": " ... ".join(dict.fromkeys(quotes)) or None, "confidence": min(confs) if confs else None}
        transform = (f.metadata or {}).get("transform")
        if transform:
            item["value"] = TRANSFORMS[transform](item["value"])
        item["answered"] = any(k in answer for k in src.values())
        out[f.name] = item
    return out
