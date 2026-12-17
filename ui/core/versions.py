"""What changed between two versions of a document: the copies the pipeline groups as versions of one document (a
draft and its signed copy, say; see data.version_groups), their Job Aid values side by side, and the wording that
changed between their files.

The wording is compared in two passes, so long contracts compare quickly: first sentence by sentence, then word by
word inside the sentences that differ. Words are compared ignoring case, the style of quotes and dashes, how the text
is broken into lines and pages, and e-signature stamps, so a Word draft compares with its signed PDF.
"""
from __future__ import annotations

import difflib
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from typing import Any

import pandas as pd
import streamlit as st

from core import documents, review
from core.components import md
from contract_pipeline.config import FieldSpec  # noqa: E402 - core.data puts the project root on sys.path

CHANGED, ADDED, REMOVED, SAME, NOT_COMPARED = "Changed", "Added", "Removed", "Same", "Not compared"
CHANGE_BADGES = {
    CHANGED: ":orange-badge[:material/edit: Changed]",
    ADDED: ":green-badge[:material/add: Added]",
    REMOVED: ":red-badge[:material/remove: Removed]",
    SAME: ":gray-badge[Same]",
    NOT_COMPARED: ":gray-badge[:material/help: Not compared]",
}
DIFFERENT = (CHANGED, ADDED, REMOVED)
DETAILS_SECTION = "Document details"
MIN_WORDS = 30  # a copy with fewer words is scanned: its wording is not in the file's text
CONTEXT = 12  # unchanged words shown on each side of a change
MAX_UNIT = 60  # longest run of words compared as one unit in the first pass
MAX_WORD_DIFF = 8000  # longest block of differing sentences compared word by word; longer ones show whole
_UNIT_END = re.compile(r"[.;:?!][\"')\]]*$")
# E-signature stamps that differ between a copy and its signed copy, but are not part of the contract's wording.
_STAMPS = re.compile(r"\bDocuSign Envelope ID:\s*[0-9A-F]{8}(?:-[0-9A-F]{4}){3}-[0-9A-F]{12}\b", re.IGNORECASE)
_QUOTES = str.maketrans({"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u2013": "-", "\u2014": "-",
                         "\u2010": "-", "\u2011": "-", "\u00a0": " ", "\u00ad": None, "\u200b": None})


def plural(count: int, word: str, many: str | None = None) -> str:
    return f"{count:,} {word if count == 1 else many or word + 's'}"


def listing(items: list[str], limit: int = 6) -> str:
    """'a, b and c'; past ``limit`` items, 'a, b, … and 4 more'."""
    if len(items) > limit:
        return f"{', '.join(items[:limit - 1])} and {len(items) - limit + 1:,} more"
    return items[0] if len(items) == 1 else f"{', '.join(items[:-1])} and {items[-1]}"


def page_list(pages: list[int], limit: int = 8) -> str:
    """'page 3' or 'pages 2, 3 and 7'."""
    pages = sorted(set(pages))
    return f"page {pages[0]}" if len(pages) == 1 else f"pages {listing([str(p) for p in pages], limit)}"


def version_label(doc: pd.Series, number: int, latest: bool) -> str:
    """'Version 2 (latest) · Fully executed · MSA signed.pdf'."""
    return f"Version {number}{' (latest)' if latest else ''} · {doc['execution_label']} · {doc['file_label']}"


# ------------------------------------------------------------------ field values
@dataclass(frozen=True)
class FieldChange:
    section: str
    label: str
    before: str | None  # the value as text; '' when it is not stated, None when the version was not read for it
    after: str | None
    change: str
    removed_items: tuple[str, ...] = ()  # line items only in the earlier version
    added_items: tuple[str, ...] = ()


def _key(text: str) -> str:
    """The text as compared: ignoring capital letters, spacing, quote styles and closing punctuation."""
    return " ".join(unicodedata.normalize("NFKC", text).translate(_QUOTES).casefold().split()).rstrip(".,;:")


def _change(before: str | None, after: str | None) -> str:
    if before is None or after is None:
        return NOT_COMPARED if before or after else SAME
    if not before or not after:
        return SAME if before == after else ADDED if after else REMOVED
    return SAME if _key(before) == _key(after) else CHANGED


def _item_text(spec: FieldSpec, item: Any) -> str:
    if not isinstance(item, dict):
        return "" if item is None else str(item)
    kinds = dict(spec.struct_fields)
    return " · ".join(f"{review.subfield_label(name)}: {review.subfield_text(name, kinds.get(name), part)}"
                      for name, part in item.items() if part not in (None, ""))


def _items(spec: FieldSpec, value: Any) -> list[str]:
    return [text for text in (_item_text(spec, item) for item in value) if text] if isinstance(value, list) else []


def _only_in(items: list[str], other: list[str]) -> list[str]:
    """The items not in ``other``, counting repeats: [a, a, b] and [a] leave [a, b]."""
    left = Counter(_key(item) for item in items) - Counter(_key(item) for item in other)
    out = []
    for item in items:
        if left[_key(item)] > 0:
            left[_key(item)] -= 1
            out.append(item)
    return out


def _field_change(before: review.FieldView, after: review.FieldView) -> FieldChange | None:
    """How a Job Aid field differs between the versions; None when it applies to neither version's document type."""
    if before.source == after.source == "NOT_APPLICABLE":
        return None
    spec = before.spec
    label = f"{spec.no}. {before.label}" if spec.no else before.label

    def text(view: review.FieldView) -> str | None:
        return None if view.source == review.NOT_EXTRACTED else review.metadata_text(spec, view.value)

    old, new = text(before), text(after)
    if spec.type != "struct_list":
        return FieldChange(review.section_of(spec.name), label, old, new, _change(old, new))
    old_items, new_items = _items(spec, before.value), _items(spec, after.value)
    removed, added = _only_in(old_items, new_items), _only_in(new_items, old_items)
    change = _change(old, new)  # compares the item counts ('3 items'); the items decide when both have some
    if old and new:
        change = CHANGED if removed or added else SAME
    return FieldChange(review.section_of(spec.name), label, old, new, change, tuple(removed), tuple(added))


def _pages_text(doc: pd.Series) -> str:
    pages = pd.to_numeric(doc["page_count"], errors="coerce")
    return plural(int(pages), "page") if pd.notna(pages) else ""


DETAIL_COLUMNS = {"Document type": "type_label", "Execution status": "execution_label", "Client": "client_label"}


def detail_changes(before: pd.Series, after: pd.Series) -> list[FieldChange]:
    """The documents' details that are not Job Aid fields: type, execution status, client and length."""
    out = []
    for label, column in DETAIL_COLUMNS.items():
        old, new = str(before[column]), str(after[column])
        out.append(FieldChange(DETAILS_SECTION, label, old, new, _change(old, new)))
    old, new = _pages_text(before), _pages_text(after)
    out.append(FieldChange(DETAILS_SECTION, "Length", old, new, _change(old, new)))
    return out


def field_changes(before: review.Review | None, after: review.Review | None) -> list[FieldChange]:
    """Every Job Aid field of the versions' side, in Job Aid order, with how it differs; empty when either version has
    no stored metadata or could not be processed."""
    if before is None or after is None or before.failed or after.failed:
        return []
    later = {view.name: view for view in review.job_aid_views(after)}
    changes = (_field_change(view, later[view.name]) for view in review.job_aid_views(before) if view.name in later)
    return [change for change in changes if change is not None]


# ------------------------------------------------------------------ wording
def _removed(words: list[str]) -> str:
    return f":red-background[~~{md(' '.join(words))}~~]"


def _added(words: list[str]) -> str:
    return f":green-background[**{md(' '.join(words))}**]"


def inline_diff(before: str, after: str) -> tuple[str, str]:
    """Two values as Markdown, with the words only in ``before`` struck out in red and those only in ``after`` in bold
    green."""
    old, new = before.split(), after.split()
    left, right = [], []
    matcher = difflib.SequenceMatcher(None, [_key(w) for w in old], [_key(w) for w in new], autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            left.append(md(" ".join(old[i1:i2])))
            right.append(md(" ".join(new[j1:j2])))
            continue
        if i2 > i1:
            left.append(_removed(old[i1:i2]))
        if j2 > j1:
            right.append(_added(new[j1:j2]))
    return " ".join(left), " ".join(right)


@dataclass(frozen=True)
class Words:
    """A file's words with the page each is on; ``keys`` are the words as compared."""
    words: list[str]
    keys: list[str]
    pages: list[int]

    @classmethod
    def of(cls, page_texts: list[str]) -> Words:
        words, pages = [], []
        for number, text in enumerate(page_texts, start=1):
            for word in _STAMPS.sub(" ", unicodedata.normalize("NFKC", text).translate(_QUOTES)).split():
                words.append(word)
                pages.append(number)
        return cls(words, [word.casefold() for word in words], pages)

    def __len__(self) -> int:
        return len(self.words)

    def units(self) -> list[tuple[int, int]]:
        """Runs of words that end a sentence or clause, a page, or MAX_UNIT words: (start, end) indices."""
        bounds, start = [], 0
        for i, key in enumerate(self.keys):
            if i + 1 == len(self.keys) or self.pages[i + 1] != self.pages[i] or _UNIT_END.search(key) \
                    or i + 1 - start >= MAX_UNIT:
                bounds.append((start, i + 1))
                start = i + 1
        return bounds

    def page_at(self, index: int) -> int | None:
        """The page of the word at ``index``, or of the word before it at the end of the text."""
        if not self.pages:
            return None
        return self.pages[min(max(index, 0), len(self.pages) - 1)]


Op = tuple[bool, int, int, int, int]  # (changed, a start, a end, b start, b end): unchanged and changed runs alternate


def _ops(a: Words, b: Words) -> list[Op]:
    units_a, units_b = a.units(), b.units()

    def span(units: list[tuple[int, int]], i1: int, i2: int, total: int) -> tuple[int, int]:
        start = units[i1][0] if i1 < len(units) else total
        return start, units[i2 - 1][1] if i2 > i1 else start

    raw: list[tuple[str, int, int, int, int]] = []
    matcher = difflib.SequenceMatcher(None, ["\x1f".join(a.keys[s:e]) for s, e in units_a],
                                      ["\x1f".join(b.keys[s:e]) for s, e in units_b], autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        a1, a2 = span(units_a, i1, i2, len(a))
        b1, b2 = span(units_b, j1, j2, len(b))
        if tag == "replace" and (a2 - a1) + (b2 - b1) <= MAX_WORD_DIFF:
            words = difflib.SequenceMatcher(None, a.keys[a1:a2], b.keys[b1:b2])
            raw += [(t, a1 + x1, a1 + x2, b1 + y1, b1 + y2) for t, x1, x2, y1, y2 in words.get_opcodes()]
        else:
            raw.append((tag, a1, a2, b1, b2))
    ops: list[Op] = []
    for tag, a1, a2, b1, b2 in raw:
        changed = tag != "equal"
        if ops and ops[-1][0] == changed:
            ops[-1] = (changed, ops[-1][1], a2, ops[-1][3], b2)
        elif a2 > a1 or b2 > b1:
            ops.append((changed, a1, a2, b1, b2))
    return ops


@dataclass(frozen=True)
class Hunk:
    """A passage that changed, with a little unchanged text around it."""
    page_before: int | None  # where it is in the earlier version
    page_after: int | None
    removed: int  # words
    added: int
    markdown: str
    find_before: tuple[str, ...]  # the changed words, as quotes to highlight on the earlier version's page
    find_after: tuple[str, ...]


def _quote(words: Words, start: int, end: int) -> str:
    """The words to highlight on the page: the changed words, with a few words around a short change so it is found in
    the right place; all on one page."""
    if end - start < 4:
        page = words.pages[start]
        start, end = max(start - 2, 0), min(end + 2, len(words))
        while start < end and words.pages[start] != page:
            start += 1
        while end > start and words.pages[end - 1] != page:
            end -= 1
    return " ".join(words.words[start:end])


def _hunk(a: Words, b: Words, ops: list[Op]) -> Hunk:
    """A hunk from changed runs and the unchanged runs between them, with CONTEXT words before and after."""
    first, last = ops[0], ops[-1]
    _, a1, _, b1, _ = first
    _, _, a2, _, b2 = last
    lead = max(a1 - CONTEXT, 0)
    trail = min(a2 + CONTEXT, len(a))
    parts = ["…" if lead > 0 else "", md(" ".join(a.words[lead:a1]))]
    removed = added = 0
    find_before, find_after = [], []
    for changed, x1, x2, y1, y2 in ops:
        if not changed:
            parts.append(md(" ".join(a.words[x1:x2])))
            continue
        if x2 > x1:
            parts.append(_removed(a.words[x1:x2]))
            removed += x2 - x1
            find_before.append(_quote(a, x1, x2))
        if y2 > y1:
            parts.append(_added(b.words[y1:y2]))
            added += y2 - y1
            find_after.append(_quote(b, y1, y2))
    parts += [md(" ".join(a.words[a2:trail])), "…" if trail < len(a) else ""]
    has_before = next((x1 for changed, x1, x2, _, _ in ops if changed and x2 > x1), None)
    has_after = next((y1 for changed, _, _, y1, y2 in ops if changed and y2 > y1), None)
    return Hunk(
        page_before=a.page_at(has_before if has_before is not None else a1),
        page_after=b.page_at(has_after if has_after is not None else b1),
        removed=removed,
        added=added,
        markdown=" ".join(part for part in parts if part),
        find_before=tuple(dict.fromkeys(q for q in find_before if q.strip())),
        find_after=tuple(dict.fromkeys(q for q in find_after if q.strip())),
    )


def hunks(a: Words, b: Words) -> list[Hunk]:
    """The passages that differ between two texts. Changes closer together than twice CONTEXT words share a hunk."""
    groups: list[list[Op]] = []
    pending: Op | None = None  # the unchanged run since the last change
    for op in _ops(a, b):
        changed, a1, a2, _, _ = op
        if not changed:
            pending = op
            continue
        if groups and pending is not None and pending[2] - pending[1] <= 2 * CONTEXT:
            groups[-1] += [pending, op]
        elif groups and pending is None:
            groups[-1].append(op)
        else:
            groups.append([op])
        pending = None
    return [_hunk(a, b, group) for group in groups]


@dataclass(frozen=True)
class TextDiff:
    words_before: int
    words_after: int
    hunks: tuple[Hunk, ...]

    @property
    def readable(self) -> bool:
        """Both versions have text to compare: neither is a scanned copy or a file that can't be read."""
        return min(self.words_before, self.words_after) >= MIN_WORDS

    @property
    def removed(self) -> int:
        return sum(h.removed for h in self.hunks)

    @property
    def added(self) -> int:
        return sum(h.added for h in self.hunks)


def compare_texts(before: list[str], after: list[str]) -> TextDiff:
    """The wording that differs between two files' page texts."""
    a, b = Words.of(before), Words.of(after)
    if min(len(a), len(b)) < MIN_WORDS:
        return TextDiff(len(a), len(b), ())
    return TextDiff(len(a), len(b), tuple(hunks(a, b)))


@st.cache_data(ttl="1h", max_entries=32, show_spinner=False)
def text_diff(before: documents.FileRef, after: documents.FileRef) -> TextDiff:
    """The wording that differs between the files of two versions."""
    return compare_texts(documents.page_texts(before), documents.page_texts(after))


# ------------------------------------------------------------------ summary
def summary(name_a: str, name_b: str, details: list[FieldChange], fields: list[FieldChange], diff: TextDiff | None,
            wording_note: str | None) -> list[str]:
    """What changed from version A to version B, as Markdown sentences for people who don't know the pipeline."""
    lines = []
    for change in details:
        if change.change != CHANGED:
            continue
        if change.label == "Length":
            lines.append(f"{name_b} has **{md(change.after)}**; {name_a} had **{md(change.before)}**.")
        else:
            lines.append(f"The {change.label.lower()} changed from **{md(change.before)}** to **{md(change.after)}**.")
    differing = [c for c in fields if c.change in DIFFERENT]
    names = [md(c.label.partition(". ")[2] or c.label) for c in differing]
    if differing:
        lines.append(f"**{plural(len(differing), 'Job Aid field')} changed**: {listing(names)}. "
                     "See them side by side on the **Field changes** tab.")
    elif fields:
        lines.append("All the Job Aid field values are the same.")
    else:
        lines.append("The Job Aid fields can't be compared because one of the versions has no metadata yet.")
    if diff is not None and diff.readable:
        if diff.hunks:
            pages = [h.page_after for h in diff.hunks if h.page_after]
            where = f" on {page_list(pages)} of {name_b}" if pages else ""
            lines.append(f"The wording changed in **{plural(len(diff.hunks), 'place')}**{where}: "
                         f"**{plural(diff.removed, 'word')} removed** and **{diff.added:,} added**. "
                         "Read them on the **Wording changes** tab.")
        else:
            lines.append("The wording is the same in both versions.")
            if differing:
                lines.append("Because the wording is the same, the field differences come from how each copy was "
                             "read, not from changes to the contract. Check them in Human review.")
    elif wording_note:
        lines.append(wording_note)
        if differing:
            lines.append("Without the wording to compare, some field differences may come from how each copy was "
                         "read rather than from changes to the contract. Check them against the pages.")
    skipped = [c for c in fields if c.change == NOT_COMPARED]
    if skipped:
        lines.append(f"{plural(len(skipped), 'field')} could not be compared because one version was processed before "
                     "those fields were collected.")
    return lines
