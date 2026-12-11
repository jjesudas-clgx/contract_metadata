"""LLM prompts, rendered from the templates in prompts/*.txt ($name placeholders, Python string.Template).

The templates hold the wording; this module fills in the side config (document types, fields, relationship types)
and the document text. Bump PROMPT_VERSION whenever a template or the rendering below changes: stored results
with another prompt_version are re-extracted on the next run.
"""
from __future__ import annotations

from functools import lru_cache
from string import Template

from .config import SideConfig
from .parse import ParsedDocument
from .settings import PROMPTS_DIR

PROMPT_VERSION = "v2"  # v2: client name (parties clause, else the opening block of page 1)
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
    """Stored on every row; identifies the prompt wording, the pages read and the field set."""
    return f"{PROMPT_VERSION}-{_PAGE_MODES[first_page_only]}-{field_set}"


def field_set_of(version: str | None) -> str | None:
    """The field set part of a prompt_version (None for versions written before field sets existed)."""
    for mode in _PAGE_MODES.values():
        _, sep, field_set = (version or "").partition(f"-{mode}-")
        if sep:
            return field_set
    return None


def _page_scope_note(doc: ParsedDocument, task: str) -> str:
    if not doc.first_page_only:
        return ""
    total = f" (the full document has {doc.total_pages} pages)" if doc.total_pages else ""
    return render(f"first_page_{task}", page_total=total) + "\n\n"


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
        file_name=doc.file_name,
        document_text=text[:CLASSIFICATION_TEXT_LIMIT],
    )


def extraction_prompt(cfg: SideConfig, doc: ParsedDocument, document_type: str) -> str:
    na = cfg.not_applicable_for(document_type)
    fields = []
    for f in cfg.fields:
        if f.from_classification:
            continue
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
        file_name=doc.file_name,
        document_text=doc.tagged_text(),
    )
