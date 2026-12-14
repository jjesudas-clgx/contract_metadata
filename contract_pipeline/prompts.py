"""LLM prompts, rendered from the templates in prompts/*.txt ($name placeholders, Python string.Template).

The templates hold the wording; this module fills in the side config (document types, fields, relationship types)
and the document text. Bump PROMPT_VERSION whenever a template (including the metadata prompts
prompts/metadata_*.txt, which metadata.py sends as they are) or the rendering below changes: stored results with
another prompt_version are re-extracted on the next run.
"""
from __future__ import annotations

import re
from functools import lru_cache
from string import Template

from .config import SideConfig
from .parse import ParsedDocument
from .settings import PROMPTS_DIR

PROMPT_VERSION = "v6"  # v6: Salesforce / vendor picklist document types and the TERMINATES relationship; v5: SCHEDULE
# type (a document titled Schedule is no longer SOW); v4: a first-page run reads up to the introduction when page 1
# doesn't hold it (parse.py)
CLASSIFICATION_TEXT_LIMIT = 60_000  # characters of page text sent to the classifier
_PARTY = {"seller": "customer (sell-side)", "vendor": "third-party vendor (buy-side)"}
_PAGE_MODES = {True: "first-page", False: "full-document"}


@lru_cache(maxsize=None)
def _template(name: str) -> Template:
    return Template((PROMPTS_DIR / f"{name}.txt").read_text(encoding="utf-8").removesuffix("\n"))


def render(name: str, **values) -> str:
    """Render prompts/<name>.txt. A missing value raises KeyError, so a template typo fails fast."""
    return _template(name).substitute(values)


def prompt_version(field_set: str, first_page_only: bool) -> str:
    """Stored on every row; identifies the prompt wording, the pages read and the field set. The pages are those the
    classification and extraction calls read: the metadata call (field set 'all') always reads every page."""
    return f"{PROMPT_VERSION}-{_PAGE_MODES[first_page_only]}-{field_set}"


def field_set_of(version: str | None) -> str | None:
    """The field set part of a prompt_version (None for versions written before field sets existed)."""
    for mode in _PAGE_MODES.values():
        _, sep, field_set = (version or "").partition(f"-{mode}-")
        if sep:
            return field_set
    return None


def _page_scope_note(doc: ParsedDocument, task: str) -> str:
    """What a first-page run provides: page 1, or the pages up to the introduction (parse.leading_pages)."""
    if not doc.first_page_only:
        return ""
    total = f" (the full document has {doc.total_pages} pages)" if doc.total_pages else ""
    if doc.page_count > 1:
        return render(f"introduction_{task}", last_page=doc.page_count, page_total=total) + "\n\n"
    return render(f"first_page_{task}", page_total=total) + "\n\n"


def _luhn(digits: str) -> bool:
    total = 0
    for i, c in enumerate(reversed(digits)):
        d = int(c) * (2 if i % 2 else 1)
        total += d - 9 if d > 9 else d
    return total % 10 == 0


def prompt_file_name(name: str) -> str:
    """The file name as prompts show it: 13-19 digit numbers that pass the Luhn check are masked, because the
    gateway's Model Armor blocks requests with a 'credit card number' (e.g. the JPMC agreement number
    300000128080303 in a file name). Identifiers are still read from the real file name (parse.find_identifiers)."""
    return re.sub(r"(?<!\d)\d{13,19}(?!\d)", lambda m: "[number]" if _luhn(m.group()) else m.group(), name)


_TAX_ID_TYPES = {"US_SOCIAL_SECURITY_NUMBER", "US_INDIVIDUAL_TAXPAYER_IDENTIFICATION_NUMBER",
                 "US_EMPLOYER_IDENTIFICATION_NUMBER"}
# a run of 9-19 digits, alone or in the usual groupings (123-45-6789, 12-3456789, 4111 1111 1111 1111)
_NUMBER = re.compile(r"(?<![\w-])(?:\d{9,19}|\d{3}([- ])\d{2}\1\d{4}|\d{2}-\d{7}|\d{4}([- ])\d{4}\2\d{4}\2\d{1,7})(?![\w-])")


def mask_sensitive(text: str, info_types) -> str:
    """text with the numbers that look like the given Model Armor sensitive-data info types masked as "[number]":
    Luhn-valid 12-19 digit numbers for CREDIT_CARD_NUMBER (e.g. the Dallas County recording number 'cc#
    200600423947'), 9-digit numbers for SSN / taxpayer ids (e.g. a supplier's FEIN), every 9-19 digit number for any
    other type. Used only to resend a prompt the gateway refused."""
    types = set(info_types)
    other = bool(types - _TAX_ID_TYPES - {"CREDIT_CARD_NUMBER"})

    def repl(m: re.Match) -> str:
        d = re.sub(r"\D", "", m.group())
        if (other or ("CREDIT_CARD_NUMBER" in types and 12 <= len(d) <= 19 and _luhn(d))
                or (types & _TAX_ID_TYPES and len(d) == 9)):
            return "[number]"
        return m.group()

    return _NUMBER.sub(repl, text)


def classification_prompt(cfg: SideConfig, doc: ParsedDocument) -> str:
    pages = doc.page_texts
    excerpt = pages[:3] + (pages[-1:] if len(pages) > 3 else [])
    text = "\n".join(f"<<PAGE {i}>>\n{t}" for i, t in zip([1, 2, 3, len(pages)], excerpt))
    return render(
        "classification",
        page_scope_note=_page_scope_note(doc, "classification"),
        party=_PARTY[cfg.side],
        company_context=render("company_context"),
        document_types="\n".join(f"- {d['code']}: {d['description']}" for d in cfg.document_types),
        file_name=prompt_file_name(doc.file_name),
        document_text=text[:CLASSIFICATION_TEXT_LIMIT],
    )


def extraction_prompt(cfg: SideConfig, doc: ParsedDocument, document_type: str) -> str:
    na = cfg.not_applicable_for(document_type)
    fields = []
    for f in cfg.extraction_fields():
        flag = " (NOT APPLICABLE for this document type: return null)" if f.name in na else ""
        fields.append(f"- {f.name} [{f.type}] {f.label}: {f.description} {f.instructions}{flag}")
    return render(
        "extraction",
        page_scope_note=_page_scope_note(doc, "extraction"),
        side=cfg.side,
        party=_PARTY[cfg.side],
        job_aid=cfg.job_aid,
        company_context=render("company_context"),
        document_type=document_type,
        relationship_types=", ".join(r for r in cfg.relationship_types if r != "VERSION_OF"),
        fields="\n".join(fields),
        file_name=prompt_file_name(doc.file_name),
        document_text=doc.tagged_text(),
    )


def transcription_prompt(file_name: str, pages: list[int]) -> str:
    """Transcribe scanned pages (attached as a PDF of those pages) whose document is too large to attach whole."""
    return render("transcription", file_name=prompt_file_name(file_name), count=len(pages),
                  page_list=", ".join(map(str, pages)))
