"""File parsing: bytes -> page texts + deterministic identifiers.

Scanned pages (no text layer) are flagged; the LLM client then attaches the PDF so the model reads the page images
itself, so no separate OCR service is required. In first-page mode only page 1 of a PDF is parsed and sent.
"""
from __future__ import annotations

import io
import re
import shutil
import subprocess
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path

SPARSE_PAGE_CHARS = 40  # fewer characters than this (after removing e-signature stamps) => treat page as scanned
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
    first_page_only: bool = False  # only page 1 of the original file was read
    transcribed_pages: list[int] = field(default_factory=list)  # scanned pages whose text is a model transcription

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


def first_page_pdf(data: bytes) -> tuple[bytes, int]:
    """(a one-page PDF holding page 1, page count of the original)."""
    import pypdfium2 as pdfium

    with PDFIUM:
        src = pdfium.PdfDocument(data)
        try:
            total = len(src)
            out = pdfium.PdfDocument.new()
            out.import_pages(src, [0])
            buf = io.BytesIO()
            out.save(buf)
            out.close()
        finally:
            src.close()
    return buf.getvalue(), total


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
    """first_page_only keeps only page 1 of a PDF (or of a .doc converted to PDF). A .docx has no fixed pages and is
    always read in full."""
    ext = file_kind(data, file_name)
    pdf_bytes = total = None
    if ext in ("pdf", "doc"):
        pdf_bytes = data if ext == "pdf" else _doc_to_pdf(data)
        if first_page_only:
            pdf_bytes, total = first_page_pdf(pdf_bytes)
        pages = _pdf_pages(pdf_bytes)
    elif ext == "docx":
        pages = [_docx_text(data)]
    else:
        raise ValueError(f"unsupported file type: {file_name}")
    sparse = [i for i, t in enumerate(pages, start=1) if len(re.sub(r"\s", "", _STAMP.sub("", t))) < SPARSE_PAGE_CHARS]
    return ParsedDocument(
        file_name=file_name, file_type=ext, size_bytes=len(data),
        page_texts=pages, sparse_pages=sparse if pdf_bytes else [], pdf_bytes=pdf_bytes,
        identifiers=find_identifiers("\n".join(pages), file_name),
        total_pages=total or len(pages), first_page_only=total is not None,
    )
