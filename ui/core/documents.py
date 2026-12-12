"""The contract files behind the metadata: where each file is, its pages as images with the evidence highlighted, its
text, and the contracts bucket that new files are uploaded to.

Files are read from the side's input folder (``SELLER_INPUT_DIR`` / ``VENDOR_INPUT_DIR``), from the ``file:///`` URI
the pipeline stored, or from Cloud Storage when the URI is ``gs://``.
"""
from __future__ import annotations

import io
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlparse
from urllib.request import url2pathname

import pandas as pd
import streamlit as st

from core import data
from contract_pipeline import parse  # noqa: E402 - core.data puts the project root on sys.path
from contract_pipeline.store import google_credentials  # noqa: E402

PAGE_SCALE = 1.5  # ~108 dpi: sharp in half the page width
THUMB_SCALE = 0.4
_HIGHLIGHT_FILL = (255, 196, 0, 80)
_HIGHLIGHT_LINE = (230, 160, 0, 200)
_QUOTES = str.maketrans({"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u2013": "-", "\u2014": "-",
                         "\u00a0": " ", "\u00ad": None})
CONTENT_TYPES = {"pdf": "application/pdf",
                 "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                 "doc": "application/msword"}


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


def local_path(ref: FileRef) -> Path | None:
    """The file on this machine: in the side's input folder, or where a file:/// URI points."""
    candidates = []
    folder = data.settings().input_dirs.get(ref.side)
    if folder and ref.file_name:
        candidates.append(Path(folder).joinpath(*PurePosixPath(ref.file_name.replace("\\", "/")).parts))
    if ref.uri and ref.uri.startswith("file:"):
        candidates.append(Path(url2pathname(urlparse(ref.uri).path)))
    return next((p for p in candidates if p.is_file()), None)


def available(ref: FileRef) -> bool:
    return local_path(ref) is not None or bool(ref.uri and ref.uri.startswith("gs://"))


@st.cache_data(ttl="1h", max_entries=24, show_spinner=False)
def file_bytes(ref: FileRef) -> bytes | None:
    """The original file, or None when it is neither on this machine nor in Cloud Storage."""
    path = local_path(ref)
    if path:
        return path.read_bytes()
    if ref.uri and ref.uri.startswith("gs://"):
        bucket, _, name = ref.uri[5:].partition("/")
        return _storage().bucket(bucket).blob(name).download_as_bytes()
    return None


def _pdf(ref: FileRef) -> bytes | None:
    payload = file_bytes(ref)
    return payload if payload and parse.file_kind(payload, ref.name) == "pdf" else None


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


def _quote_rects(textpage, quote: str) -> list[tuple[float, float, float, float]]:
    """Rectangles (left, bottom, right, top in PDF points) of the quote's first occurrence on the page."""
    count = textpage.count_chars()
    text = textpage.get_text_range(0, count) if count > 0 else ""
    if not text or len(text) != count:  # char and text indices differ: nothing reliable to map back
        return []
    haystack, index = _normalized(text)
    for fragment in _fragments(quote):
        found = haystack.find(fragment)
        if found >= 0:
            start, end = index[found], index[found + len(fragment) - 1] + 1
            return [textpage.get_rect(i) for i in range(textpage.count_rects(start, end - start))]
    return []


@dataclass(frozen=True)
class PageImage:
    png: bytes
    width: int
    height: int
    highlighted: bool  # the quote was found and marked


@st.cache_data(ttl="1h", max_entries=96, show_spinner=False)
def render_page(ref: FileRef, page: int, quote: str | None = None, scale: float = PAGE_SCALE) -> PageImage | None:
    """Page ``page`` (1-based) as a PNG, with ``quote`` highlighted when it is found on the page."""
    payload = _pdf(ref)
    if not payload:
        return None
    import pypdfium2 as pdfium
    from PIL import Image, ImageDraw

    with parse.PDFIUM:
        pdf = pdfium.PdfDocument(payload)
        try:
            if not 1 <= page <= len(pdf):
                return None
            pdf_page = pdf[page - 1]
            try:
                image = pdf_page.render(scale=scale, rotation=0).to_pil().convert("RGBA")
                rects = []
                if quote and quote.strip() and pdf_page.get_rotation() == 0:
                    textpage = pdf_page.get_textpage()
                    try:
                        rects = _quote_rects(textpage, quote)
                    finally:
                        textpage.close()
                left, _, _, top = pdf_page.get_bbox()
            finally:
                pdf_page.close()
        finally:
            pdf.close()
    if rects:
        overlay = Image.new("RGBA", image.size, (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay)
        for x0, y0, x1, y1 in rects:
            box = [(x0 - left) * scale - 1, (top - y1) * scale - 1, (x1 - left) * scale + 1, (top - y0) * scale + 1]
            draw.rectangle(box, fill=_HIGHLIGHT_FILL)
            draw.line([(box[0], box[3]), (box[2], box[3])], fill=_HIGHLIGHT_LINE, width=2)
        image = Image.alpha_composite(image, overlay)
    buffer = io.BytesIO()
    image.convert("RGB").save(buffer, format="PNG", optimize=True)
    return PageImage(buffer.getvalue(), image.width, image.height, bool(rects))


# ------------------------------------------------------------------ contracts bucket
_BUCKET = re.compile(r"gs://([a-z0-9][a-z0-9._-]{1,220}[a-z0-9])(?:/(.*))?")


@dataclass(frozen=True)
class Bucket:
    name: str
    prefix: str  # '' or 'folder/' : files go to <prefix><side>/<file name>

    def object_name(self, side: str, file_name: str) -> str:
        return f"{self.prefix}{side}/{file_name}"

    def uri(self, side: str, file_name: str) -> str:
        return f"gs://{self.name}/{self.object_name(side, file_name)}"

    @property
    def location(self) -> str:
        return f"gs://{self.name}/{self.prefix}"


def bucket() -> Bucket | None:
    """The contracts bucket from CONTRACTS_BUCKET (gs://bucket or gs://bucket/folder), or None when it is unset."""
    found = _BUCKET.fullmatch(data.settings().contracts_bucket or "")
    if not found:
        return None
    prefix = (found.group(2) or "").strip("/")
    return Bucket(found.group(1), f"{prefix}/" if prefix else "")


@st.cache_resource(ttl="45m", show_spinner=False)
def _storage():
    from google.cloud import storage

    return storage.Client(project=data.settings().bq_project, credentials=google_credentials())


def safe_name(name: str) -> str:
    """A file name without folders or characters that make awkward object names."""
    base = PurePosixPath(name.replace("\\", "/")).name
    return re.sub(r"[^\w.\- ()&]+", "_", base).strip(" .") or "document"


def upload(target: Bucket, side: str, name: str, payload: bytes, *, replace: bool = False) -> str:
    """Upload a file to <bucket>/<prefix><side>/<name>; returns its gs:// URI. Without ``replace`` an existing object
    of the same name raises google.api_core.exceptions.PreconditionFailed."""
    kind = parse.file_kind(payload, name)
    blob = _storage().bucket(target.name).blob(target.object_name(side, name))
    blob.metadata = {"contract_side": side}
    blob.upload_from_string(payload, content_type=CONTENT_TYPES.get(kind, "application/octet-stream"),
                            if_generation_match=None if replace else 0)
    return target.uri(side, name)


@st.cache_data(ttl="2m", show_spinner=False)
def bucket_files(target: Bucket) -> pd.DataFrame:
    """Every contract file in the bucket: side, relative file name, gs:// URI, size and upload time."""
    rows = []
    for side in data.SIDES:
        prefix = f"{target.prefix}{side}/"
        for blob in _storage().list_blobs(target.name, prefix=prefix):
            if blob.name.endswith("/"):
                continue
            rows.append({"side": side, "file_name": blob.name[len(prefix):], "uri": f"gs://{target.name}/{blob.name}",
                         "size": blob.size, "uploaded_at": blob.updated})
    frame = pd.DataFrame(rows, columns=["side", "file_name", "uri", "size", "uploaded_at"])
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
