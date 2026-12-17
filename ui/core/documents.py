"""The contract files behind the metadata: where each file is in Cloud Storage, its pages as images with the evidence
highlighted, its text, and the contracts bucket that new files are uploaded to.

Files are read only from Cloud Storage: at the document's gs:// URI or, for a document whose stored URI is not gs://
(such as a file:/// URI from a run over local folders), at its place in the contracts bucket (CONTRACTS_BUCKET):
<location>/<side>_data/<file name>.
"""
from __future__ import annotations

import base64
import hashlib
import io
import re
import unicodedata
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

import pandas as pd
import streamlit as st

from core import data
from contract_pipeline import parse  # noqa: E402 - core.data puts the project root on sys.path
from contract_pipeline.ingest import Bucket  # noqa: E402
from contract_pipeline.store import google_credentials  # noqa: E402

PAGE_SCALE = 1.5  # ~108 dpi: sharp in half the page width
THUMB_SCALE = 0.4
_HIGHLIGHT_FILL = (0, 200, 83, 80)  # the selected value: green, underlined
_HIGHLIGHT_LINE = (0, 140, 60, 210)
_MARK_FILL = (255, 235, 59, 55)  # the other quotes on the page: a lighter yellow, with no underline
_TAG_FOCUS, _TAG_OTHER = (27, 128, 56, 255), (96, 96, 96, 235)
# Part of the drawn pages' cache key, so pages drawn before a color change aren't shown again.
_PALETTE = (_HIGHLIGHT_FILL, _HIGHLIGHT_LINE, _MARK_FILL, _TAG_FOCUS, _TAG_OTHER)
_QUOTES = str.maketrans({"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u2013": "-", "\u2014": "-",
                         "\u00a0": " ", "\u00ad": None})
CONTENT_TYPES = {"pdf": "application/pdf",  # by file extension (FileRef.kind) and by parse.file_kind
                 "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                 "doc": "application/msword",
                 "msg": "application/vnd.ms-outlook",
                 "tif": "image/tiff", "tiff": "image/tiff", "png": "image/png", "jpg": "image/jpeg",
                 "jpeg": "image/jpeg", "gif": "image/gif", "bmp": "image/bmp", "webp": "image/webp"}
PAGED_KINDS = ("msg", *parse.IMAGE_KINDS)  # shown page by page as the PDF the pipeline read (parse.parse_bytes)


@dataclass(frozen=True)
class FileRef:
    """Where a document's original file is: hashable, so the cached readers below can key on it."""
    side: str
    file_name: str
    uri: str | None

    @classmethod
    def of(cls, doc: pd.Series | dict[str, Any]) -> FileRef:
        uri = doc.get("gcs_uri")
        return cls(str(doc["side"]), str(doc.get("file_name") or ""), uri if isinstance(uri, str) else None)

    @property
    def name(self) -> str:
        return PurePosixPath(self.file_name.replace("\\", "/")).name or "document"

    @property
    def kind(self) -> str:
        return PurePosixPath(self.name).suffix.lower().lstrip(".")


def gcs_uri(ref: FileRef) -> str | None:
    """Where the file is in Cloud Storage: its gs:// URI, else its place in the contracts bucket; None without either."""
    if ref.uri and ref.uri.startswith("gs://"):
        return ref.uri
    target = bucket()
    name = ref.file_name.replace("\\", "/").strip("/")
    return target.uri(ref.side, name) if target and name else None


def available(ref: FileRef) -> bool:
    return gcs_uri(ref) is not None


def missing_note(ref: FileRef) -> str:
    """Why the file can't be shown, after file_bytes() found nothing."""
    uri = gcs_uri(ref)
    if uri:
        return f"The original file is not in Cloud Storage at `{uri}`."
    return ("The original file's Cloud Storage location is not known: set `CONTRACTS_BUCKET` in the project's `.env` "
            "file to the bucket that holds the contracts.")


@st.cache_data(ttl="1h", max_entries=24, show_spinner=False)
def _download(uri: str) -> bytes:
    bucket_name, _, name = uri[5:].partition("/")
    return _storage().bucket(bucket_name).blob(name).download_as_bytes()


def file_bytes(ref: FileRef) -> bytes | None:
    """The original file from Cloud Storage, or None when it has no Cloud Storage location or is not there."""
    from google.api_core.exceptions import NotFound

    uri = gcs_uri(ref)
    if not uri:
        return None
    try:
        return _download(uri)
    except NotFound:  # not cached, so a file uploaded later is found
        return None


def _pdf(ref: FileRef) -> bytes | None:
    """The file's pages as a PDF: a PDF itself, or the PDF the pipeline made of an email and its attachments or of an
    image; None for a Word file, which has no fixed pages."""
    payload = file_bytes(ref)
    if not payload:
        return None
    kind = parse.file_kind(payload, ref.name)
    if kind == "pdf":
        return payload
    return _made_pdf(ref) if kind in PAGED_KINDS else None


@st.cache_data(ttl="1h", max_entries=16, show_spinner=False)
def _made_pdf(ref: FileRef) -> bytes | None:
    payload = file_bytes(ref)
    return parse.parse_bytes(payload, ref.name).pdf_bytes if payload else None


@st.cache_data(ttl="1h", max_entries=64, show_spinner=False)
def page_count(ref: FileRef) -> int:
    payload = _pdf(ref)
    if not payload:
        return 0
    import pypdfium2 as pdfium

    with parse.PDFIUM:
        pdf = pdfium.PdfDocument(payload)
        try:
            return len(pdf)
        finally:
            pdf.close()


@st.cache_data(ttl="1h", max_entries=256, show_spinner=False)
def page_texts(ref: FileRef) -> list[str]:
    """The text of every page (a Word file is one page); empty when the file can't be read."""
    payload = file_bytes(ref)
    if not payload:
        return []
    try:
        return parse.parse_bytes(payload, ref.name).page_texts
    except Exception:  # noqa: BLE001 - an unreadable file has no text to search
        return []


def _normalized(text: str) -> tuple[str, list[int]]:
    """Lower-case text with runs of whitespace as one space, and the index in ``text`` of each kept character."""
    out, index, space = [], [], True
    for i, char in enumerate(text):
        for c in unicodedata.normalize("NFKC", char).translate(_QUOTES).lower():  # 'ﬁ' -> 'fi', ’ -> '
            if c.isspace():
                if not space:
                    out.append(" ")
                    index.append(i)
                space = True
            else:
                out.append(c)
                index.append(i)
                space = False
    return "".join(out), index


def _fragments(quote: str) -> list[str]:
    """The quote, then shorter pieces of it (start, end) for quotes that wrap columns or pages."""
    words = _normalized(quote)[0].split()
    whole = " ".join(words)
    pieces = []
    for size in (14, 8):
        if len(words) > size:
            pieces += [" ".join(words[:size]), " ".join(words[-size:])]
    return [whole] * (len(whole) >= 3) + [p for p in dict.fromkeys(pieces) if len(p) >= 12]


Rect = tuple[float, float, float, float]
_ELLIPSIS = re.compile(r"\s*(?:\.{3,}|\u2026)\s*")
# Words a quote puts in quotation marks, as in "Header on every page: 'Contract ID No. CW301116'". The quote is a
# description of where its words are, not the words themselves; an apostrophe inside a word does not open a quote.
_QUOTED = re.compile(r"(?<![\w'\"])['\"]([^'\"]{4,}?)['\"](?!\w)")


def _quote_rects(textpage, quotes: list[str]) -> list[list[list[Rect]]]:
    """For each quote, the passages of its words on the page, each as rectangles (left, bottom, right, top in PDF
    points): the first occurrence of each part of the quote (an ellipsis joins parts), else of the words it puts in
    quotation marks."""
    count = textpage.count_chars()
    text = textpage.get_text_range(0, count) if count > 0 else ""
    if not text or len(text) != count:  # char and text indices differ: nothing reliable to map back
        return [[] for _ in quotes]
    haystack, index = _normalized(text)

    def first(candidates: list[str]) -> list[Rect]:
        for fragment in candidates:
            found = haystack.find(fragment)
            if found >= 0:
                start, end = index[found], index[found + len(fragment) - 1] + 1
                return [textpage.get_rect(i) for i in range(textpage.count_rects(start, end - start))]
        return []

    out = []
    for quote in quotes:
        passages = [first(_fragments(part)) for part in _ELLIPSIS.split(quote) if part.strip()]
        if not any(passages):
            quoted = _QUOTED.findall(_normalized(quote)[0])
            passages = [first([words.strip()]) for words in dict.fromkeys(quoted)]
        out.append([rects for rects in passages if rects])
    return out


@dataclass(frozen=True)
class PageImage:
    png: bytes
    width: int
    height: int
    highlighted: bool  # the quote was found and marked
    marked: tuple[int, ...] = ()  # the 1-based numbers of the marks found and marked


def render_page(ref: FileRef, page: int, quote: str | None = None, scale: float = PAGE_SCALE,
                marks: tuple[str, ...] = (), labels: tuple[str, ...] = ()) -> PageImage | None:
    """Page ``page`` (1-based) as a PNG, with ``quote`` highlighted when it is found on the page. Each of ``marks``
    (the quotes of the other values read from the page) is highlighted more lightly and tagged in the margin with its
    label in ``labels``, or numbered from 1 without labels; the quote's tag is drawn in the highlight color when it
    is one of them."""
    return _render_page(ref, page, quote, scale, marks, _PALETTE, labels)


@st.cache_data(ttl="1h", max_entries=96, show_spinner=False)
def _render_page(ref: FileRef, page: int, quote: str | None, scale: float, marks: tuple[str, ...],
                 palette: tuple[tuple[int, int, int, int], ...], labels: tuple[str, ...] = ()) -> PageImage | None:
    highlight_fill, highlight_line, mark_fill, tag_focus, tag_other = palette
    payload = _pdf(ref)
    if not payload:
        return None
    import pypdfium2 as pdfium
    from PIL import Image, ImageDraw, ImageFont

    wanted = [quote or "", *marks]
    with parse.PDFIUM:
        pdf = pdfium.PdfDocument(payload)
        try:
            if not 1 <= page <= len(pdf):
                return None
            pdf_page = pdf[page - 1]
            try:
                image = pdf_page.render(scale=scale, rotation=0).to_pil().convert("RGBA")
                found: list[list[list[Rect]]] = [[] for _ in wanted]
                if any(q.strip() for q in wanted) and pdf_page.get_rotation() == 0:
                    textpage = pdf_page.get_textpage()
                    try:
                        found = _quote_rects(textpage, wanted)
                    finally:
                        textpage.close()
                left, _, _, top = pdf_page.get_bbox()
            finally:
                pdf_page.close()
        finally:
            pdf.close()

    def box(rect: Rect) -> list[float]:
        x0, y0, x1, y1 = rect
        return [(x0 - left) * scale - 1, (top - y1) * scale - 1, (x1 - left) * scale + 1, (top - y0) * scale + 1]

    rects = [rect for passage in found[0] for rect in passage]
    mark_passages = found[1:]
    if rects or any(mark_passages):
        overlay = Image.new("RGBA", image.size, (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay)
        for mark, passages in zip(marks, mark_passages):
            if mark != quote:
                for rect in (r for passage in passages for r in passage):
                    draw.rectangle(box(rect), fill=mark_fill)
        for rect in rects:
            x0, y0, x1, y1 = box(rect)
            draw.rectangle([x0, y0, x1, y1], fill=highlight_fill)
            draw.line([(x0, y1), (x1, y1)], fill=highlight_line, width=2)
        font = ImageFont.load_default(size=max(9, round(8 * scale)))
        lefts = [box(r)[0] for passages in mark_passages for passage in passages for r in passage]
        edge = min(lefts) - 6 if lefts else 0.0  # the tags sit in the margin, just left of the highlighted text
        taken: list[list[float]] = []
        for number, (mark, passages) in enumerate(zip(marks, mark_passages), start=1):
            label = labels[number - 1] if number <= len(labels) else str(number)
            _, _, w, h = draw.textbbox((0, 0), label, font=font)
            width, height = w + 8, h + 6
            fill = tag_focus if mark == quote and rects else tag_other
            for passage in passages:  # a tag at the start of each passage of the quote
                y = box(passage[0])[1]
                start, step = max(2.0, edge - width), width + 2
                # Beside a tag already on the same line: further into the margin, else to its right.
                spots = [start - k * step for k in range(12) if start - k * step >= 2] + \
                    [start + k * step for k in range(1, 12)]
                x = next((s for s in spots if not any(t[0] < s + width and s < t[2] and t[1] < y + height and
                                                      y < t[3] for t in taken)), start)
                tag = [x, y, x + width, y + height]
                taken.append(tag)
                draw.rounded_rectangle(tag, radius=height / 2, fill=fill)
                draw.text(((tag[0] + tag[2]) / 2, (tag[1] + tag[3]) / 2), label, font=font, anchor="mm",
                          fill=(255, 255, 255, 255))
        image = Image.alpha_composite(image, overlay)
    buffer = io.BytesIO()
    image.convert("RGB").save(buffer, format="PNG", optimize=True)
    marked = tuple(number for number, passages in enumerate(mark_passages, start=1) if passages)
    return PageImage(buffer.getvalue(), image.width, image.height, bool(rects), marked)


# ------------------------------------------------------------------ contracts bucket
def bucket() -> Bucket | None:
    """The contracts bucket from CONTRACTS_BUCKET (gs://bucket or gs://bucket/folder), or None when it is unset."""
    return Bucket.parse(data.settings().contracts_bucket)


@st.cache_resource(ttl="45m", show_spinner=False)
def _storage():
    from google.cloud import storage

    return storage.Client(project=data.settings().bq_project, credentials=google_credentials())


def safe_name(name: str) -> str:
    """A file name without folders or characters that make awkward object names."""
    base = PurePosixPath(name.replace("\\", "/")).name
    return re.sub(r"[^\w.\- ()&]+", "_", base).strip(" .") or "document"


def safe_path(name: str) -> str:
    """A relative file path with its folders kept, each part made safe as by safe_name; '' when no part is left."""
    parts = [part for part in name.replace("\\", "/").split("/") if part.strip(" .")]
    return "/".join(safe_name(part) for part in parts)


def content_md5(payload: bytes) -> str:
    """The base64 MD5 of a file's content, as Cloud Storage reports it for an object."""
    return base64.b64encode(hashlib.md5(payload).digest()).decode("ascii")


def upload(target: Bucket, side: str, name: str, payload: bytes, *, replace: bool = False) -> str:
    """Upload a file to <bucket>/<prefix><side>_data/<name>; returns its gs:// URI. Without ``replace`` an existing object
    of the same name raises google.api_core.exceptions.PreconditionFailed."""
    kind = parse.file_kind(payload, name)
    blob = _storage().bucket(target.name).blob(target.object_name(side, name))
    blob.metadata = {"contract_side": side}
    blob.upload_from_string(payload, content_type=CONTENT_TYPES.get(kind, "application/octet-stream"),
                            if_generation_match=None if replace else 0)
    return target.uri(side, name)


@st.cache_data(ttl="2m", show_spinner=False)
def bucket_files(target: Bucket) -> pd.DataFrame:
    """Every contract file in the bucket: side, relative file name, gs:// URI, size, upload time and content MD5."""
    rows = []
    for side in data.SIDES:
        prefix = target.folder(side)
        for blob in _storage().list_blobs(target.name, prefix=prefix):
            if blob.name.endswith("/"):
                continue
            rows.append({"side": side, "file_name": blob.name[len(prefix):], "uri": f"gs://{target.name}/{blob.name}",
                         "size": blob.size, "uploaded_at": blob.updated, "md5": blob.md5_hash})
    frame = pd.DataFrame(rows, columns=["side", "file_name", "uri", "size", "uploaded_at", "md5"])
    frame["uploaded_at"] = pd.to_datetime(frame["uploaded_at"], utc=True)
    return frame


def queued(files: pd.DataFrame, docs: pd.DataFrame) -> pd.DataFrame:
    """Bucket files the pipeline has not processed yet: neither their URI nor their side and name are in BigQuery."""
    if files.empty:
        return files
    known_uris = set(docs["gcs_uri"].dropna())
    known_names = set(zip(docs["side"], docs["file_name"].str.replace("\\", "/", regex=False)))
    by_name = pd.Series([key in known_names for key in zip(files["side"], files["file_name"])], index=files.index,
                        dtype=bool)
    done = files["uri"].isin(known_uris) | by_name
    return files[~done].sort_values("uploaded_at", ascending=False).reset_index(drop=True)
