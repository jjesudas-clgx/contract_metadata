"""File parsing: bytes -> page texts + deterministic identifiers.

Scanned pages (no text layer) are flagged; the LLM client then attaches the PDF so the model reads the page images
itself, so no separate OCR service is required. In first-page mode only the leading pages of a PDF are sent: page 1,
or pages 1 to the page where the document's introduction starts when page 1 does not hold it (a cover page, a table of
contents, an e-signature certificate, an order summary); see introduction_page.
"""
from __future__ import annotations

import io
import re
import shutil
import subprocess
import tempfile
import threading
from dataclasses import dataclass, field, replace
from pathlib import Path

SPARSE_PAGE_CHARS = 40  # fewer characters than this (after removing e-signature stamps) => treat page as scanned
INTRO_SEARCH_PAGES = 20  # how far introduction_page looks; with no introduction by then, first-page mode reads page 1
# PDFium is not thread-safe: every pypdfium2 call in the package takes this lock
PDFIUM = threading.Lock()

_ENVELOPE = re.compile(r"(?i)docu\s?sign\s+envelope\s+id\s*:?\s*([0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{12})")
# DocuSign / AdobeSign put a text stamp on every page, including pages that are only an image
_STAMP = re.compile(r"(?i)docu\s?sign\s+envelope\s+id\s*:?\s*[0-9A-F-]{36}|document\s+ref\s*:?\s*[A-Z0-9]{5}(?:-[A-Z0-9]{5}){3}"
                    r"(?:\s*page\s+\d+\s+of\s+\d+)?")
_TEMPLATE = re.compile(r"\bCLv\d{6}-\d{1,2}\b")
_AR_NUMBER = re.compile(r"\b\d{8}\.\d{1,2}\b")            # Salesforce AR number e.g. 00137796.0
_LICENSE_NO = re.compile(r"\b\d{5}\.\d{2}\b")             # legacy license numbers e.g. 10341.01
_SR_NUMBER = re.compile(r"\bSR\d{10,12}\b")               # ServiceNow requests in file names
_DOC_REF = re.compile(r"(?i)document\s+ref\s*:?\s*([A-Z0-9]{5}(?:-[A-Z0-9]{5}){3})")

_DOC_NOUN = (r"(?:agreement|amendment|addendum|schedule|statement of work|sow|order form|ordering document|order"
             r"|exhibit|annex|appendix|attachment|supplement|license|licence|renewal|quote|quotation|proposal|letter"
             r"|contract|memorandum|mou|rider|terms and conditions|terms|lease|engagement letter|work order"
             r"|change order|purchase order|task order|service description|policy)")
_QUOTE = r"[\"“”'‘’]"
# Wording that opens a contract (matched on the page text with whitespace collapsed): a parties clause, the document
# describing itself or what it is issued under, recitals, or a labelled governing agreement (Oracle ordering documents)
_INTRODUCTION = [re.compile(p) for p in (
    r"(?i)\bby and (?:between|among)\b",
    r"(?i)\b(?:is|are)\s+(?:hereby\s+)?(?:made\s+|entered\s+into\s+|executed\s+)?(?:by\s+and\s+)?between\b",
    r"(?i)\b(?:agreement|contract|lease|amendment|addendum)\s+(?:is\s+)?(?:made|entered\s+into)\s+"
    r"(?:and\s+entered\s+into\s+)?(?:as\s+of|on|this|effective)\b",
    r"(?i)\b(?:this|the)\s+" + _QUOTE + _DOC_NOUN + _QUOTE + r"\s*\)",                    # this “Agreement”)
    r"(?i)\bthis\s+(?:[\w&/.-]+\s+){0,5}?" + _DOC_NOUN + r"\b.{0,200}?\b(?:is|are)\s+(?:hereby\s+)?"
    r"(?:issued\s+(?:under|pursuant)|attached\s+to|incorporated|governed\s+by\s+(?:and\s+subject\s+to\s+)?the\s+terms"
    r"|(?:part\s+of\s+and\s+)?subject\s+to\s+the\s+(?:following\s+)?terms"
    r"|entered\s+into\s+(?:as\s+of|on|effective|by|between|pursuant|under)"
    r"|made\s+(?:and\s+entered\s+into\s+)?(?:as\s+of|on|this|effective|by|between|pursuant|under))",
    r"\b(?:WHEREAS|Whereas,|RECITALS|Recitals\b|WITNESSETH)",
    r"(?i)\bagrees?\s+as\s+follows\b",
    r"(?i)\bentered\s+into\s+(?:a|an|that\s+certain|the|this)\s+(?:[\w&,.()/-]+\s+){0,6}?" + _DOC_NOUN + r"\b",
    r"(?i)\b(?:desire|wish|agree|intend)s?\s+to\s+amend\b|\bhereby\s+amend",
    r"(?i)\bthis\s+(?:letter\s+agreement|letter|engagement\s+letter)\s+(?:confirms|sets\s+(?:forth|out)|memorializes"
    r"|constitutes|will\s+confirm|is\s+to\s+confirm)",
    r"(?i)\b(?:applicable|governing)\s+agreements?\s*:",
)]


@dataclass
class ParsedDocument:
    file_name: str
    file_type: str
    size_bytes: int
    page_texts: list[str]
    sparse_pages: list[int] = field(default_factory=list)
    pdf_bytes: bytes | None = None  # the PDF pages that were read; attached to the LLM call when pages are scanned
    identifiers: dict[str, list[str]] = field(default_factory=dict)
    total_pages: int | None = None  # pages of the original file (page_count = pages read)
    first_page_only: bool = False  # only the leading pages of the original file were read (leading_pages)
    transcribed_pages: list[int] = field(default_factory=list)  # scanned pages whose text is a model transcription
    intro_page: int | None = None  # page of the original file where the introduction starts (introduction_page)

    @property
    def page_count(self) -> int:
        return len(self.page_texts)

    @property
    def ocr_needed(self) -> bool:
        return bool(self.sparse_pages)

    def tagged_text(self, max_chars: int = 600_000) -> str:
        parts = [f"<<PAGE {i}>>\n{t}" for i, t in enumerate(self.page_texts, start=1)]
        return "\n".join(parts)[:max_chars]


def _pdf_pages(data: bytes) -> list[str]:
    try:
        return _pdfium_pages(data)
    except Exception:  # PDFium could not open the file: try pypdf before giving up
        return _pypdf_pages(data)


def _pdfium_pages(data: bytes) -> list[str]:
    """PDFium (Chrome's PDF engine): ~40x faster than pypdf on DocuSign-generated contracts."""
    import pypdfium2 as pdfium

    with PDFIUM:
        pdf = pdfium.PdfDocument(data)
        pages = []
        try:
            for i in range(len(pdf)):
                page = pdf[i]
                try:
                    textpage = page.get_textpage()
                    text = textpage.get_text_range()
                    textpage.close()
                except Exception:  # damaged page: keep position, the model will read the image
                    text = ""
                finally:
                    page.close()
                pages.append(text.replace("\r\n", "\n").replace("\r", "\n"))
        finally:
            pdf.close()
    return pages


def leading_pages_pdf(data: bytes, count: int) -> bytes:
    """A PDF of the first count pages of data."""
    import pypdfium2 as pdfium

    with PDFIUM:
        src = pdfium.PdfDocument(data)
        try:
            out = pdfium.PdfDocument.new()
            out.import_pages(src, list(range(count)))
            buf = io.BytesIO()
            out.save(buf)
            out.close()
        finally:
            src.close()
    return buf.getvalue()


def introduction_page(page_texts: list[str], max_pages: int = INTRO_SEARCH_PAGES) -> int | None:
    """The first of the first max_pages pages whose text opens the contract: a parties clause ('... is made by and
    between ...'), the document describing itself ('This Statement of Work is issued under ...'), recitals ('WHEREAS')
    or a labelled governing agreement ('Applicable Agreement: ...'). None when no page does; scanned pages have no text
    and never do."""
    for number, text in enumerate(page_texts[:max_pages], start=1):
        flat = re.sub(r"\s+", " ", text or "")
        if any(p.search(flat) for p in _INTRODUCTION):
            return number
    return None


def leading_pages(doc: ParsedDocument) -> ParsedDocument:
    """doc as a first-page run reads it: page 1, or pages 1 to intro_page when the introduction starts on a later page
    (a cover page, a table of contents, an e-signature certificate or an order summary comes first). A .docx has no
    fixed pages and is returned whole."""
    if doc.pdf_bytes is None:
        return doc
    count = doc.intro_page or 1
    pages = doc.page_texts[:count]
    return replace(doc, page_texts=pages, sparse_pages=[p for p in doc.sparse_pages if p <= count],
                   pdf_bytes=leading_pages_pdf(doc.pdf_bytes, count), first_page_only=True,
                   identifiers=find_identifiers("\n".join(pages), doc.file_name))


def _pypdf_pages(data: bytes) -> list[str]:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    pages = []
    for p in reader.pages:
        try:
            pages.append(p.extract_text() or "")
        except Exception:
            pages.append("")
    return pages


def _docx_text(data: bytes) -> str:
    import docx

    d = docx.Document(io.BytesIO(data))
    lines = [p.text for p in d.paragraphs if p.text.strip()]
    for t in d.tables:
        for r in t.rows:
            lines.append(" | ".join(c.text.strip() for c in r.cells))
    return "\n".join(lines)


def _doc_to_pdf(data: bytes) -> bytes:
    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if not soffice:
        raise RuntimeError("legacy .doc needs LibreOffice: install it and put soffice on PATH")
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "in.doc"
        src.write_bytes(data)
        subprocess.run([soffice, "--headless", "--convert-to", "pdf", "--outdir", tmp, str(src)],
                       check=True, capture_output=True, timeout=180)
        return (Path(tmp) / "in.pdf").read_bytes()


def find_identifiers(text: str, file_name: str = "") -> dict[str, list[str]]:
    def uniq(xs):
        return sorted({x.strip() for x in xs if x and x.strip()})

    both = f"{file_name}\n{text}"
    return {
        "agreement_numbers": uniq(_AR_NUMBER.findall(both) + _LICENSE_NO.findall(both)),
        "docusign_envelope_ids": uniq(m.upper() for m in _ENVELOPE.findall(text)),
        "template_ids": uniq(_TEMPLATE.findall(text)),
        "other_ids": uniq(_SR_NUMBER.findall(both) + [m.upper() for m in _DOC_REF.findall(text)]),
    }


def file_kind(data: bytes, file_name: str) -> str:
    """Detect the format from the bytes (uploads are sometimes misnamed); fall back to the extension."""
    if b"%PDF-" in data[:1024]:
        return "pdf"
    if data[:4] == b"PK\x03\x04":
        return "docx"
    if data[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":  # OLE2 container: legacy Word .doc
        return "doc"
    return Path(file_name).suffix.lower().lstrip(".")


def parse_bytes(data: bytes, file_name: str, *, first_page_only: bool = False) -> ParsedDocument:
    """Every page of a PDF (or of a .doc converted to PDF); first_page_only keeps its leading pages (leading_pages).
    A .docx has no fixed pages and is always read in full."""
    ext = file_kind(data, file_name)
    pdf_bytes = None
    if ext in ("pdf", "doc"):
        pdf_bytes = data if ext == "pdf" else _doc_to_pdf(data)
        pages = _pdf_pages(pdf_bytes)
    elif ext == "docx":
        pages = [_docx_text(data)]
    else:
        raise ValueError(f"unsupported file type: {file_name}")
    sparse = [i for i, t in enumerate(pages, start=1) if len(re.sub(r"\s", "", _STAMP.sub("", t))) < SPARSE_PAGE_CHARS]
    doc = ParsedDocument(
        file_name=file_name, file_type=ext, size_bytes=len(data),
        page_texts=pages, sparse_pages=sparse if pdf_bytes else [], pdf_bytes=pdf_bytes,
        identifiers=find_identifiers("\n".join(pages), file_name),
        total_pages=len(pages), intro_page=introduction_page(pages),
    )
    return leading_pages(doc) if first_page_only else doc
