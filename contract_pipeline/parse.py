"""File parsing: bytes -> page texts + deterministic identifiers.

Every file is read as PDF pages except a .docx (one page of text): a legacy .doc is converted with LibreOffice, an
image (TIFF, PNG, JPEG, GIF, BMP, WebP) becomes a page per frame, and an Outlook .msg email becomes text pages of its
header and body followed by the pages of its attachments (email_pages).

Scanned pages (no text layer, or a page image under the few words an e-signature tool adds) are flagged; the LLM
client then attaches the PDF so the model reads the page images itself, so no separate OCR service is required. In first-page mode only the leading pages of a PDF are sent: page 1,
or pages 1 to the page where the document's introduction starts when page 1 does not hold it (a cover page, a table of
contents, an e-signature certificate, an order summary); see introduction_page. For an email that is its own pages and
at least the first page after them (its first attachment), up to the introduction when an attachment holds one.
"""
from __future__ import annotations

import codecs
import io
import logging
import re
import shutil
import subprocess
import tempfile
import textwrap
import threading
from dataclasses import dataclass, field, replace
from pathlib import Path

from . import outlook

log = logging.getLogger(__name__)

SPARSE_PAGE_CHARS = 40  # fewer characters than this (after removing e-signature stamps) => treat page as scanned
# A page mostly covered by one image is scanned too when its text is short: that text is only what an e-signature
# tool (DocuSign fills in the signer's name, title and date) or a header and footer put over the page image
IMAGE_PAGE_SHARE = 0.5  # the page's largest image covers at least this share of it
IMAGE_PAGE_CHARS = 500  # and it has fewer characters than this (after removing e-signature stamps)
INTRO_SEARCH_PAGES = 20  # how far introduction_page looks; with no introduction by then, first-page mode reads page 1
# PDFium is not thread-safe: every pypdfium2 call in the package takes this lock
PDFIUM = threading.Lock()

IMAGE_KINDS = ("tiff", "png", "jpeg", "gif", "bmp", "webp")  # file_kind of the images read (a scanned page per frame)
_IMAGE_SUFFIXES = {"tif": "tiff", "jpg": "jpeg", "jpe": "jpeg", "jfif": "jpeg"}
IMAGE_PAGE_INCHES = 11.0  # an image's longer side on its PDF page (the height of a US Letter page)
IMAGE_MAX_DPI = 300  # a larger image is scaled down to this resolution on that page
TEXT_LINE_CHARS, TEXT_PAGE_LINES = 92, 60  # an email's text pages: Courier 9 pt on US Letter
EMAIL_IMAGE_MIN_PX = 300  # an attached image whose shorter side is smaller is a logo or an icon: not read
EMAIL_INLINE_IMAGE_MIN_PX = 600  # the same for an image shown in the body (a signature logo, a banner)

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
    min_lead_pages: int = 1  # pages a first-page run reads at least (an email: its own pages and the next page)

    @property
    def page_count(self) -> int:
        return len(self.page_texts)

    @property
    def lead_count(self) -> int:
        """The pages a first-page run reads (leading_pages): up to the introduction, and at least min_lead_pages."""
        return max(self.intro_page or 1, self.min_lead_pages)

    @property
    def ocr_needed(self) -> bool:
        return bool(self.sparse_pages)

    def tagged_text(self, max_chars: int = 600_000) -> str:
        parts = [f"<<PAGE {i}>>\n{t}" for i, t in enumerate(self.page_texts, start=1)]
        return "\n".join(parts)[:max_chars]


def _text_chars(text: str) -> int:
    """Characters of a page's text, apart from whitespace and e-signature stamps."""
    return len(re.sub(r"\s", "", _STAMP.sub("", text)))


def _is_scanned(text: str, image_share: float) -> bool:
    """A page the model has to read as an image: (almost) no text, or mostly an image with little text."""
    chars = _text_chars(text)
    return chars < SPARSE_PAGE_CHARS or (chars < IMAGE_PAGE_CHARS and image_share >= IMAGE_PAGE_SHARE)


def _pdf_pages(data: bytes) -> tuple[list[str], list[float]]:
    """The text of each page and the share of the page its largest image covers (only measured on a page with
    little text; 0 otherwise or when unknown)."""
    try:
        return _pdfium_pages(data)
    except Exception:  # PDFium could not open the file: try pypdf before giving up
        pages = _pypdf_pages(data)
        return pages, [0.0] * len(pages)


def _pdfium_pages(data: bytes) -> tuple[list[str], list[float]]:
    """PDFium (Chrome's PDF engine): ~40x faster than pypdf on DocuSign-generated contracts."""
    import pypdfium2 as pdfium

    with PDFIUM:
        pdf = pdfium.PdfDocument(data)
        pages, shares = [], []
        try:
            for i in range(len(pdf)):
                page = pdf[i]
                try:
                    try:
                        textpage = page.get_textpage()
                        text = textpage.get_text_range()
                        textpage.close()
                    except Exception:  # damaged page: keep position, the model will read the image
                        text = ""
                    shares.append(_image_share(page) if _text_chars(text) < IMAGE_PAGE_CHARS else 0.0)
                finally:
                    page.close()
                pages.append(text.replace("\r\n", "\n").replace("\r", "\n"))
        finally:
            pdf.close()
    return pages, shares


def _image_share(page) -> float:
    """The share of a PDFium page (0-1) that its largest image covers; 0 when its objects cannot be read."""
    import pypdfium2.raw as pdfium_raw

    try:
        left, bottom, right, top = page.get_bbox()
        area = (right - left) * (top - bottom)
        if area <= 0:
            return 0.0
        best = 0.0
        for image in page.get_objects(filter=(pdfium_raw.FPDF_PAGEOBJ_IMAGE,)):
            l, b, r, t = image.get_bounds()
            covered = max(0.0, min(r, right) - max(l, left)) * max(0.0, min(t, top) - max(b, bottom))
            best = max(best, covered / area)
        return min(best, 1.0)
    except Exception:
        return 0.0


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
    (a cover page, a table of contents, an e-signature certificate or an order summary comes first), and at least
    min_lead_pages (an email: its own pages and the first page of its first attachment). A .docx has no fixed pages
    and is returned whole."""
    if doc.pdf_bytes is None:
        return doc
    count = min(doc.lead_count, doc.page_count)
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


def merge_pdfs(parts: list[bytes]) -> bytes:
    """One PDF of the pages of the PDFs parts, in order."""
    if len(parts) == 1:
        return parts[0]
    import pypdfium2 as pdfium

    with PDFIUM:
        out, sources = pdfium.PdfDocument.new(), []
        try:
            for part in parts:
                sources.append(pdfium.PdfDocument(part))
                out.import_pages(sources[-1])
            buf = io.BytesIO()
            out.save(buf)
        finally:
            out.close()
            for source in sources:
                source.close()
    return buf.getvalue()


# ------------------------------------------------------------------ images

def _image_kind(head: bytes) -> str | None:
    """The image format (one of IMAGE_KINDS) that a file's first bytes show, if any."""
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if head[:4] in (b"II*\x00", b"MM\x00*", b"II+\x00", b"MM\x00+"):  # TIFF, BigTIFF
        return "tiff"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head[:2] == b"BM" and int.from_bytes(head[14:18], "little") in (12, 16, 40, 52, 56, 64, 108, 124):  # DIB header
        return "bmp"
    return None


def image_pdf(data: bytes) -> bytes:
    """A PDF of an image file: a page per frame (every page of a multi-page TIFF, the first frame of an animation),
    the image filling a page whose longer side is IMAGE_PAGE_INCHES. The pages have no text: they are scanned pages."""
    from PIL import Image, ImageSequence

    parts = []
    with Image.open(io.BytesIO(data)) as image:
        for index, frame in enumerate(ImageSequence.Iterator(image)):
            if index and image.format != "TIFF":
                break
            if index and frame.tag_v2.get(254, 0) & 1:  # NewSubfileType: a reduced-resolution copy of a page
                continue
            parts.append(_frame_pdf(frame))
    return merge_pdfs(parts)


def _frame_pdf(frame) -> bytes:
    from PIL import Image, ImageOps

    dpi = frame.info.get("dpi")
    image = _gray_or_rgb(ImageOps.exif_transpose(frame))
    longest = round(IMAGE_PAGE_INCHES * IMAGE_MAX_DPI)
    if image.mode != "1" and max(image.size) > longest:  # a bilevel scan is small as it is (CCITT G4)
        image.thumbnail((longest, longest), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    options = {} if image.mode == "1" else {"quality": 85}  # JPEG quality; a bilevel image is saved as CCITT G4
    image.save(buf, "PDF", dpi=_page_dpi(image.size, dpi), **options)
    return buf.getvalue()


def _gray_or_rgb(image):
    """image as bilevel, grayscale or RGB, the modes a PDF page holds compactly; transparent areas become white."""
    from PIL import Image

    if image.mode in ("1", "L", "RGB"):
        return image
    if image.mode.startswith(("I", "F")):  # more than 8 bits a pixel: stretch its range of values to 0-255
        image = image.convert("F" if image.mode == "F" else "I")
        low, high = image.getextrema()
        scale = 255 / (high - low) if high > low else 1
        return image.point(lambda v: v * scale - low * scale).convert("L")
    if image.mode in ("RGBA", "RGBa", "LA", "La", "PA") or "transparency" in image.info:
        image = image.convert("RGBA")
        page = Image.new("RGB", image.size, "white")
        page.paste(image, mask=image.getchannel("A"))
        return page
    return image.convert("RGB")


def _page_dpi(size: tuple[int, int], dpi) -> tuple[float, float]:
    """The resolution that makes an image's longer side IMAGE_PAGE_INCHES, keeping the ratio of the horizontal to the
    vertical resolution that it declares (a fax: 204 x 98 dpi); its declared size is often wrong (72 dpi)."""
    ratio = 1.0
    try:
        x, y = float(dpi[0]), float(dpi[1])
        if x > 0 and y > 0 and 0.25 <= x / y <= 4:
            ratio = x / y
    except (TypeError, ValueError, IndexError):
        pass
    width, height = size
    y_dpi = max(width / ratio, height) / IMAGE_PAGE_INCHES
    return ratio * y_dpi, y_dpi


# ------------------------------------------------------------------ text pages

_LINE_BREAK = re.compile(r"\r\n?|[\f\v\x85\u2028\u2029]")
_INVISIBLE = re.compile(r"[\u00ad\u200b-\u200d\u2060\ufeff]")  # soft hyphens, zero-width characters
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def text_pages(text: str) -> list[list[str]]:
    """Text laid out as pages of lines: lines of at most TEXT_LINE_CHARS characters (longer ones are wrapped), at most
    TEXT_PAGE_LINES lines a page, at most one blank line in a row and none at the top of a page. No text, no pages."""
    text = _CONTROL.sub(" ", _INVISIBLE.sub("", _LINE_BREAK.sub("\n", text))).replace("\xa0", " ")
    text = re.sub(r"\n(?:[ \t]*\n){2,}", "\n\n", text).rstrip()
    pages: list[list[str]] = []
    page: list[str] = []
    for paragraph in text.split("\n"):
        for line in textwrap.wrap(paragraph.expandtabs(4).rstrip(), TEXT_LINE_CHARS, break_on_hyphens=False) or [""]:
            if page or line:
                page.append(line)
            if len(page) == TEXT_PAGE_LINES:
                pages.append(page)
                page = []
    if page:
        pages.append(page)
    return pages


def text_pdf(pages: list[list[str]]) -> bytes:
    """A PDF of text pages (text_pages) in Courier on US Letter; characters that Windows-1252 lacks print as '?' (the
    page texts keep them)."""
    import ctypes

    import pypdfium2 as pdfium
    import pypdfium2.raw as pdfium_raw

    size, leading, margin = 9.0, 11.0, 54.0
    with PDFIUM:
        pdf = pdfium.PdfDocument.new()
        font = pdfium_raw.FPDFText_LoadStandardFont(pdf.raw, b"Courier")
        try:
            for lines in pages:
                page = pdf.new_page(612, 792)
                try:
                    for row, line in enumerate(lines):
                        if not line.strip():
                            continue
                        text = pdfium_raw.FPDFPageObj_CreateTextObj(pdf.raw, font, ctypes.c_float(size))
                        wide = (line.encode("cp1252", "replace").decode("cp1252") + "\x00").encode("utf-16-le")
                        pdfium_raw.FPDFText_SetText(text, ctypes.cast(wide, pdfium_raw.FPDF_WIDESTRING))
                        pdfium_raw.FPDFPageObj_Transform(text, 1, 0, 0, 1, margin, 792 - margin - size - row * leading)
                        pdfium_raw.FPDFPage_InsertObject(page.raw, text)
                    pdfium_raw.FPDFPage_GenerateContent(page.raw)
                finally:
                    page.close()
            buf = io.BytesIO()
            pdf.save(buf)
        finally:
            pdfium_raw.FPDFFont_Close(font)
            pdf.close()
    return buf.getvalue()


def _decode_text(data: bytes) -> str:
    """A text file's text: by its byte order mark, else UTF-8, else Windows-1252."""
    if data.startswith(codecs.BOM_UTF8):
        return data[3:].decode("utf-8", "replace")
    if data[:2] in (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE):
        return data.decode("utf-16", "replace")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("cp1252", "replace")


# ------------------------------------------------------------------ Outlook emails

@dataclass
class _Part:
    """An email's attachment as read: a PDF and its page texts, an attached email, or why it was not read (note)."""
    name: str
    pdf: bytes | None = None
    texts: list[str] = field(default_factory=list)
    sparse: list[int] = field(default_factory=list)  # its scanned pages, numbered from 1 within the attachment
    email: _Email | None = None
    note: str | None = None
    listed: bool = True  # named in the email's Attachments line (a logo or a picture in the body is not)


@dataclass
class _Email:
    message: outlook.Message
    parts: list[_Part]


def email_pages(data: bytes, file_name: str = "") -> tuple[bytes, list[str], list[int], int]:
    """An Outlook .msg email as pages: the email itself as text pages (From, Sent, To, Cc, Subject, its attachments
    with the pages they are on, then the body), followed by each attachment's pages: a PDF, a Word file, an image (a
    scanned page per frame), a text, HTML or RTF file, or an attached email (its pages likewise). Other files, and
    logos and other small images, are not read; the Attachments line says why.
    Returns (a PDF of all the pages, their texts, the scanned pages, the number of pages of the email itself)."""
    email = _read_email(outlook.read_msg(data), 0, file_name)
    pieces, texts, sparse = _lay_out(email, 1)
    pdf = merge_pdfs([piece if isinstance(piece, bytes) else text_pdf(piece) for piece in pieces])
    return pdf, texts, sparse, len(pieces[0])


def _read_email(message: outlook.Message, depth: int, file_name: str) -> _Email:
    """message's attachments read; depth: how many emails message is attached inside."""
    return _Email(message, [_read_attachment(att, depth, file_name) for att in message.attachments])


def _read_attachment(att: outlook.Attachment, depth: int, file_name: str) -> _Part:
    if att.message is not None:
        return _Part(att.name, email=_read_email(att.message, depth + 1, file_name))
    if att.data is None:
        return _Part(att.name, note=f"not read: {att.error or 'no file'}", listed=not att.inline)
    try:
        return _read_file(att.name, att.data, att.inline, depth, file_name)
    except Exception as exc:  # a damaged or protected attachment: list it as not read, keep the email
        log.warning("%s: attachment %r not read (%s: %s)", file_name, att.name, type(exc).__name__, exc)
        return _Part(att.name, note=f"not read: {_why(exc)}", listed=not att.inline)


def _read_file(name: str, data: bytes, inline: bool, depth: int, file_name: str) -> _Part:
    kind, ext, rtf = file_kind(data, name), Path(name).suffix.lower(), data.startswith(b"{\\rtf")
    if kind == "msg":
        if depth >= outlook.MAX_DEPTH:
            return _Part(name, note="not read: attached too deeply")
        return _Part(name, email=_read_email(outlook.read_msg(data, depth + 1), depth + 1, file_name))
    if kind in IMAGE_KINDS:
        from PIL import Image

        with Image.open(io.BytesIO(data)) as image:
            shorter = min(image.size)
        if shorter < (EMAIL_INLINE_IMAGE_MIN_PX if inline else EMAIL_IMAGE_MIN_PX):
            return _Part(name, note="not read: a small image", listed=not inline)
        pdf = image_pdf(data)
    elif kind == "pdf":
        pdf = data
    elif kind == "doc" and not rtf and ext in ("", ".doc", ".dot"):
        pdf = _doc_to_pdf(data)
    else:
        if kind == "docx" and ext in ("", ".docx", ".docm", ".dotx", ".dotm"):
            text = _docx_text(data)
        elif rtf or ext == ".rtf":
            text = outlook.rtf_to_text(data)
        elif ext in (".htm", ".html"):
            text = outlook.html_to_text(outlook.decode_html(data))
        elif ext in (".txt", ".text", ".csv"):
            text = _decode_text(data)
        else:
            return _Part(name, note="not read: unsupported file type", listed=not inline)
        pages = text_pages(text)
        if not pages:
            return _Part(name, note="empty", listed=not inline)
        return _Part(name, pdf=text_pdf(pages), texts=["\n".join(lines) for lines in pages])
    texts, shares = _pdfium_pages(pdf)
    if not texts:
        return _Part(name, note="empty", listed=not inline)
    sparse = [i for i, (text, share) in enumerate(zip(texts, shares), start=1) if _is_scanned(text, share)]
    return _Part(name, pdf=pdf, texts=texts, sparse=sparse)


def _why(exc: Exception) -> str:
    """Why an attachment could not be read, as the email's Attachments line says it."""
    text = str(exc).lower()
    if "password" in text:
        return "password-protected"
    if "libreoffice" in text:
        return "a .doc file needs LibreOffice"
    return "could not be opened"


def _lay_out(email: _Email, start: int) -> tuple[list, list[str], list[int]]:
    """email's pages from page start on: its own text pages, then its attachments' pages. Returns (the pieces to merge
    in order: text pages to print or PDFs; the page texts; the scanned pages). The header gives each attachment's
    pages, which depend on how many pages the email itself takes, so it is laid out again until that settles."""
    own = 1
    while True:
        page, pieces, texts, sparse, entries = start + own, [], [], [], []
        for part in email.parts:
            if part.email is not None:
                sub_pieces, sub_texts, sub_sparse = _lay_out(part.email, page)
                pieces += sub_pieces
                texts += sub_texts
                sparse += sub_sparse
                count = len(sub_texts)
            elif part.pdf is not None:
                pieces.append(part.pdf)
                texts += part.texts
                sparse += [page + p - 1 for p in part.sparse]
                count = len(part.texts)
            else:
                if part.listed:
                    entries.append(f"{part.name} ({part.note})")
                continue
            entries.append(f"{part.name} ({_pages_label(page, count)})")
            page += count
        mine = text_pages(_email_text(email.message, entries))
        if len(mine) <= own:
            break
        own = len(mine)
    mine += [[] for _ in range(own - len(mine))]
    return [mine, *pieces], ["\n".join(lines) for lines in mine] + texts, sparse


def _pages_label(first: int, count: int) -> str:
    return f"page {first}" if count == 1 else f"pages {first}-{first + count - 1}"


_HEADER_INDENT = 13  # 'Attachments: '


def _email_text(message: outlook.Message, attachments: list[str]) -> str:
    """The text of an email's own pages: From, Sent, To, Cc, Subject and Attachments (one a line), then its body."""
    sent = f"{message.sent:%Y-%m-%d %H:%M} UTC" if message.sent else None
    lines = []
    for label, value in (("From", message.sender), ("Sent", sent), ("To", "; ".join(message.to)),
                         ("Cc", "; ".join(message.cc)), ("Subject", message.subject or "(no subject)")):
        if value:
            lines += _header_lines(label, value)
    for number, entry in enumerate(attachments):
        lines += _header_lines("" if number else "Attachments", entry)
    body = re.sub(r"\[cid:[^\]]*\]", "", message.body)  # where Outlook's plain-text body had a picture
    return "\n".join(lines) + "\n\n" + body


def _header_lines(label: str, value: str) -> list[str]:
    indent = " " * _HEADER_INDENT
    first = f"{label}:".ljust(_HEADER_INDENT) if label else indent
    return textwrap.wrap(" ".join(value.split()), TEXT_LINE_CHARS, initial_indent=first, subsequent_indent=indent,
                         break_on_hyphens=False) or [first.rstrip()]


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
    """The format, detected from the bytes (uploads are sometimes misnamed): pdf, docx, msg (an Outlook item), doc
    (another OLE2 file: legacy Word) or one of IMAGE_KINDS; else the extension (tif is tiff, jpg is jpeg)."""
    if b"%PDF-" in data[:1024]:
        return "pdf"
    if data[:4] == b"PK\x03\x04":
        return "docx"
    if data[:8] == outlook.OLE_MAGIC:  # OLE2 container: an Outlook item or a legacy Word .doc
        return "msg" if outlook.is_msg(data, file_name) else "doc"
    ext = Path(file_name).suffix.lower().lstrip(".")
    return _image_kind(data[:32]) or _IMAGE_SUFFIXES.get(ext, ext)


def parse_bytes(data: bytes, file_name: str, *, first_page_only: bool = False) -> ParsedDocument:
    """Every page of a PDF, of a .doc converted to PDF, of an image (a page per frame: image_pdf) or of an Outlook
    email and its attachments (email_pages); first_page_only keeps the leading pages (leading_pages). A .docx has no
    fixed pages and is always read in full."""
    kind = file_kind(data, file_name)
    pdf_bytes, sparse, min_lead = None, [], 1
    if kind == "msg":
        pdf_bytes, pages, sparse, own = email_pages(data, file_name)
        found = introduction_page(pages[own:])  # the email is a cover letter: look in its attachments
        intro = own + found if found else None
        min_lead = own + 1 if len(pages) > own else own  # and the first page of the first attachment
    elif kind == "docx":
        pages = [_docx_text(data)]
        intro = introduction_page(pages)
    elif kind in ("pdf", "doc", *IMAGE_KINDS):
        pdf_bytes = data if kind == "pdf" else _doc_to_pdf(data) if kind == "doc" else image_pdf(data)
        pages, shares = _pdf_pages(pdf_bytes)
        sparse = [i for i, (text, share) in enumerate(zip(pages, shares), start=1) if _is_scanned(text, share)]
        intro = introduction_page(pages)
    else:
        raise ValueError(f"unsupported file type: {file_name}")
    doc = ParsedDocument(
        file_name=file_name, file_type=kind, size_bytes=len(data),
        page_texts=pages, sparse_pages=sparse, pdf_bytes=pdf_bytes,
        identifiers=find_identifiers("\n".join(pages), file_name),
        total_pages=len(pages), intro_page=intro, min_lead_pages=min_lead,
    )
    return leading_pages(doc) if first_page_only else doc
