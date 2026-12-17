"""The Document repository's metadata export: every Job Aid field of the listed documents as one Excel workbook. A
sheet per contract side lists a document per row and a field per column, with the field's meaning on its heading.
The line items and the evidence behind each value have sheets of their own, and the About sheet explains the
colours."""
from __future__ import annotations

import io
import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import streamlit as st
import xlsxwriter
from xlsxwriter.format import Format
from xlsxwriter.utility import xl_col_to_name
from xlsxwriter.worksheet import Worksheet

from core import data, review
from contract_pipeline.config import FieldSpec, SideConfig  # noqa: E402 - core.data puts the project root on sys.path
from contract_pipeline.prompts import field_set_of  # noqa: E402
from contract_pipeline.store import plain  # noqa: E402

FILE_NAME = "contract_metadata.xlsx"
MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_ROW_COLUMNS = ("document_id", "processing_status", "document_type", "prompt_version", "review_reasons",
                "field_provenance")
_MONEY = {"total_contract_value", "contract_acv", "acv", "tcv", "unit_price", "total_price"}
_MAX_TEXT = 32_000  # an Excel cell holds at most 32,767 characters
_BAND_ROW, _HEADER_ROW, _FIRST_ROW = 1, 2, 3
_DATE, _DATETIME, _PERCENT = "dd mmm yyyy", "dd mmm yyyy hh:mm", "0%"
_FONT = {"font_name": "Calibri", "font_size": 10, "valign": "vcenter"}
_NAVY, _WHITE, _GRAY, _MUTED, _LINK, _RED = "#1F3864", "#FFFFFF", "#595959", "#A6A6A6", "#0563C1", "#C00000"
_LOW_FILL = "#FFF2CC"
_DOCUMENT_FILL, _FIELDS_FILL, _REFERENCE_FILL = "#D9E1F2", "#E2EFDA", "#EDEDED"
_DOCUMENT_BAND, _REFERENCE_BAND = "About the document", "Reference"
_TABLE_STYLE = "Table Style Light 1"
_LOOKS: dict[str, dict[str, Any]] = {  # a value's look by where it came from (field_provenance.source)
    "INHERITED": {"font_color": "#7030A0", "italic": True},
    "MANUAL": {"font_color": "#1F4E79", "bold": True},
    "DEFAULT": {"font_color": _GRAY},
}
_MUTED_LOOK = {"font_color": _MUTED, "italic": True, "align": "center"}
_LINK_LOOK = {"font_color": _LINK, "underline": 1}
_ID_LOOK = {"font_color": _GRAY}
_CENTER = {"align": "center"}
_EMPTY = {"NOT_APPLICABLE": "N/A", review.NOT_EXTRACTED: "Not extracted"}
_FOUND_IN = {"DOCUMENT": "This document", "MANUAL": "Set by a reviewer",
             "DEFAULT": "Default value: not stated in the file", "CLASSIFICATION": "Follows the document type"}
_STATUS_LOOKS: dict[str, dict[str, Any]] = {
    data.STATUS_PROCESSED: {"bg_color": "#E2EFDA", "font_color": "#375623"},
    data.STATUS_REVIEWED: {"bg_color": "#DDEBF7", "font_color": "#1F4E79"},
    data.STATUS_REVIEW: {"bg_color": "#FFF2CC", "font_color": "#7F6000"},
    data.STATUS_FAILED: {"bg_color": "#FCE4D6", "font_color": _RED},
    data.STATUS_REJECTED: {"bg_color": "#EDEDED", "font_color": _GRAY},
}
_STATUS_TEXT = {
    data.STATUS_PROCESSED: "Processed, with nothing for a reviewer to check",
    data.STATUS_REVIEWED: "Checked and approved by a reviewer",
    data.STATUS_REVIEW: "Waiting for a reviewer: the Review notes column says why",
    data.STATUS_FAILED: "The file could not be read, so it has no metadata",
    data.STATUS_REJECTED: "Rejected by a reviewer",
}

Cell = tuple[Any, str, dict[str, Any]]  # an Excel value, the text it shows (to size the column) and its look


@st.cache_data(ttl=f"{data.CACHE_MINUTES}m", max_entries=4, show_spinner=False)
def stored_rows(side: str, version: str) -> dict[str, dict[str, Any]]:
    """The side's stored rows with the columns the export reads, by document id. ``version`` (when the dataset was
    loaded) keys the cache, so the export matches the documents listed."""
    s = data.settings()
    cfg = review.side_config(side)
    columns = ", ".join(f"`{name}`" for name in dict.fromkeys([*_ROW_COLUMNS, *(spec.name for spec in cfg.fields)]))
    job = data.bq_client().query(f"SELECT {columns} FROM `{s.bq_project}.{s.bq_dataset}.{cfg.table}`")
    return {str(row["document_id"]): row for row in (plain(dict(r.items())) for r in job.result())}


def export_metadata(docs: pd.DataFrame, names: dict[str, str], tz: str, scope: str, version: str) -> bytes:
    """The workbook of the listed documents, read from BigQuery when the button is pressed."""
    rows = {str(side): stored_rows(str(side), version) for side in docs["side"].unique()}
    return metadata_workbook(docs, rows, names, tz, scope)


# ------------------------------------------------------------------ values
@dataclass(frozen=True)
class _Document:
    doc: pd.Series
    doc_id: str
    side: str
    name: str  # the dataset's display name
    views: dict[str, review.FieldView]  # by field name; empty when the stored row is gone
    min_confidence: float


def _documents(docs: pd.DataFrame, rows: dict[str, dict[str, dict[str, Any]]]) -> list[_Document]:
    out = []
    for _, doc in docs.iterrows():
        side, doc_id, name = str(doc["side"]), str(doc["document_id"]), str(doc["display_name"])
        row = rows.get(side, {}).get(doc_id)
        if row is None:
            minimum = float(review.side_config(side).review_rules.get("min_field_confidence", 0.7))
            out.append(_Document(doc, doc_id, side, name, {}, minimum))
            continue
        rv = review.Review(doc, row, review.side_config(side, field_set_of(row.get("prompt_version"))), "export")
        views = {view.name: view for view in review.job_aid_views(rv)}
        out.append(_Document(doc, doc_id, side, name, views, rv.min_confidence))
    return out


def _clip(text: str) -> str:
    return text if len(text) <= _MAX_TEXT else text[:_MAX_TEXT - 1] + "…"


def _number(value: Any) -> float | None:
    number = pd.to_numeric(value, errors="coerce")
    return float(number) if pd.notna(number) and abs(float(number)) != float("inf") else None


def _day(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _typed(kind: str | None, name: str, value: Any) -> Cell:
    """A stored value as an Excel value, the text it shows and its number format."""
    if value is None or value == "" or value == []:
        return None, "", {}
    if kind == "date" and (day := _day(value)):
        shown = day.strftime("%d %b %Y")  # as text before 1900: Excel has no earlier dates
        return (day, shown, {"num_format": _DATE}) if day.year >= 1900 else (shown, shown, {"align": "right"})
    if kind in review.NUMBER_TYPES and (number := _number(value)) is not None:
        if name == "percent":  # a fraction: 0.05 is 5%
            whole = round(number * 100, 6).is_integer()
            return number, review.subfield_text(name, kind, value), {"num_format": "0%" if whole else "0.0#%"}
        if name in _MONEY:
            return number, f"{number:,.2f}", {"num_format": "#,##0.00"}
        return number, review.number_text(value), {"num_format": "#,##0" if number.is_integer() else "#,##0.00##"}
    if kind == "boolean" or isinstance(value, bool):
        return ("Yes" if value else "No"), "Yes", {"align": "center"}
    text = _list_text(value) if isinstance(value, list) else " ".join(str(value).split())
    return text, text, {}


def _list_text(items: list[Any]) -> str:
    return "; ".join(map(str, items))  # items such as "Irvine, CA" hold commas


def _look(view: review.FieldView, minimum: float) -> dict[str, Any]:
    """How a value looks: shaded when the AI is unsure of it, coloured when inherited, set by a reviewer or a
    default."""
    look = dict(_LOOKS.get(view.source, {}))
    if view.source != "MANUAL" and view.confidence is not None and view.confidence < minimum:
        look["bg_color"] = _LOW_FILL
    return look


def _local(value: Any, tz: str) -> datetime | None:
    if value is None or pd.isna(value):
        return None
    stamp = pd.Timestamp(value)
    stamp = stamp.tz_localize("UTC") if stamp.tzinfo is None else stamp
    local = stamp.tz_convert(tz).tz_localize(None).to_pydatetime()
    return local if isinstance(local, datetime) else None


def _plural(count: int, word: str) -> str:
    return f"{count:,} {word}{'' if count == 1 else 's'}"


# ------------------------------------------------------------------ sheets
class _Styles:
    """The workbook's formats, made on first use: XlsxWriter needs one Format per distinct look."""

    def __init__(self, book: xlsxwriter.Workbook) -> None:
        self._book = book
        self._made: dict[tuple[tuple[str, Any], ...], Format] = {}

    def __call__(self, **props: Any) -> Format:
        key = tuple(sorted(props.items()))
        if key not in self._made:
            self._made[key] = self._book.add_format({**_FONT, **props})
        return self._made[key]


@dataclass(frozen=True)
class _Column:
    header: str
    note: str  # shown when the heading is selected
    band: str  # the title of the group of columns it belongs to
    fill: str  # the band's colour
    widths: tuple[int, int] = (10, 40)


class _Sheet:
    """A worksheet holding one Excel table under a title and banded headings; it sizes each column to its widest
    text."""

    def __init__(self, book: xlsxwriter.Workbook, styles: _Styles, name: str, table: str) -> None:
        self.ws: Worksheet = book.add_worksheet(name)
        self.name, self.table, self.styles = name, table, styles
        self.widths: dict[int, int] = {}

    def location(self, row: int, col: int = 0) -> str:
        """A cell of this sheet, for an internal hyperlink."""
        return "'{}'!{}{}".format(self.name.replace("'", "''"), xl_col_to_name(col), row + 1)

    def put(self, row: int, col: int, value: Any, shown: str = "", look: dict[str, Any] | None = None,
            link: str | None = None) -> None:
        ws, fmt = self.ws, self.styles(**(look or {}))
        if link:
            ws.write_url(row, col, f"internal:{link}", fmt, string=shown, tip="Show the line items")
        elif value is None or value == "":
            ws.write_blank(row, col, None, fmt)
        elif isinstance(value, (datetime, date)):
            ws.write_datetime(row, col, value, fmt)
        elif isinstance(value, (int, float)):
            ws.write_number(row, col, value, fmt)
        else:
            ws.write_string(row, col, _clip(str(value)), fmt)
            shown = shown or str(value)
        self.widths[col] = max(self.widths.get(col, 0), len(shown))

    def finish(self, title: str, subtitle: str, columns: list[_Column], rows: int) -> None:
        """The title, the bands over the headings, the table with its filter buttons and the column widths."""
        ws, styles = self.ws, self.styles
        ws.write_rich_string(0, 0, styles(bold=True, font_size=14, font_color=_NAVY), title,
                             styles(font_size=10, font_color=_GRAY), f"    {subtitle}")
        ws.set_row(0, 26)
        start = 0
        for end in range(1, len(columns) + 1):
            if end < len(columns) and columns[end].band == columns[start].band:
                continue
            look = styles(bold=True, font_color=_NAVY, bg_color=columns[start].fill, left=1, left_color=_WHITE)
            if end - start > 1:
                ws.merge_range(_BAND_ROW, start, _BAND_ROW, end - 1, columns[start].band, look)
            else:
                ws.write_string(_BAND_ROW, start, columns[start].band, look)
            start = end
        ws.set_row(_BAND_ROW, 18)
        header = styles(bold=True, font_color=_WHITE, bg_color=_NAVY, text_wrap=True, valign="top", border=1,
                        border_color="#8EA9DB")
        ws.add_table(_HEADER_ROW, 0, _HEADER_ROW + max(rows, 1), len(columns) - 1, {
            "name": self.table, "style": _TABLE_STYLE, "autofilter": True,
            "columns": [{"header": column.header, "header_format": header} for column in columns],
        })
        ws.set_row(_HEADER_ROW, 45)
        for col, column in enumerate(columns):
            ws.data_validation(_HEADER_ROW, col, _HEADER_ROW, col, {
                "validate": "any", "input_title": column.header[:32], "input_message": column.note[:255]})
            low, high = column.widths
            words = max((len(word) for word in column.header.split()), default=0) + 2
            ws.set_column(col, col, max(low, words, min(high, self.widths.get(col, 0) + 2)))
        ws.freeze_panes(_FIRST_ROW, 1)
        ws.set_landscape()
        ws.repeat_rows(_HEADER_ROW)
        ws.repeat_columns(0, 0)


def _unique(columns: list[_Column]) -> list[_Column]:
    """Excel table headings must differ."""
    seen: dict[str, int] = {}
    out = []
    for column in columns:
        seen[column.header] = seen.get(column.header, 0) + 1
        out.append(column if seen[column.header] == 1 else replace(column, header=f"{column.header} "
                                                                                 f"({seen[column.header]})"))
    return out


def _sheet_name(text: str) -> str:
    return re.sub(r"[\[\]:*?/\\]", " ", text)[:31].strip()


def _widths(kind: str | None, name: str = "") -> tuple[int, int]:
    if name == "description":
        return 20, 60
    return {"date": (12, 12), "boolean": (8, 10), "struct_list": (14, 14), "integer": (10, 14),
            "number": (10, 16)}.get(kind or "", (12, 45))


def _document_column(header: str, note: str, widths: tuple[int, int]) -> _Column:
    return _Column(header, note, _DOCUMENT_BAND, _DOCUMENT_FILL, widths)


_ID_COLUMN = _Column("Document ID", "The document's reference in the contract database", _REFERENCE_BAND,
                     _REFERENCE_FILL, (12, 38))


def _document_columns(tz: str) -> list[tuple[_Column, Callable[[_Document], Cell]]]:
    """The columns about the document itself, with how each gets its cell."""
    def text(column: str) -> Callable[[_Document], Cell]:
        return lambda d: (str(d.doc[column]), str(d.doc[column]), {})

    def status(d: _Document) -> Cell:
        value = str(d.doc["status"])
        return value, value, {**_STATUS_LOOKS.get(value, {}), "align": "center"}

    def latest(d: _Document) -> Cell:
        return ("Yes" if d.doc["is_latest_version"] else "No"), "Yes", {"align": "center"}

    def uploaded(d: _Document) -> Cell:
        when = _local(d.doc["uploaded_at"], tz)
        return (when, "00 Mmm 0000 00:00", {"num_format": _DATETIME}) if when else (None, "", {})

    def confidence(d: _Document) -> Cell:
        value = _number(d.doc["extraction_confidence"])
        if value is None:
            return None, "", {}
        return value, "100%", {"num_format": _PERCENT, **({"bg_color": _LOW_FILL} if value < d.min_confidence else {})}

    def notes(d: _Document) -> Cell:
        issues = d.doc["issues"] if isinstance(d.doc["issues"], list) else []
        error = d.doc["error_short"]
        value = "; ".join(map(str, issues)) or (str(error) if isinstance(error, str) else "")
        return value, value, {}

    return [
        (_document_column("Document", "The agreement name, or the file name when the document has none", (24, 48)),
         lambda d: (d.name, d.name, {})),
        (_document_column("File name", "The contract file", (16, 40)), text("file_label")),
        (_document_column("Document type", "The kind of document, such as an MSA, an SOW or an amendment", (12, 24)),
         text("type_label")),
        (_document_column("Client", "The client the contract belongs to", (14, 36)), text("client_label")),
        (_document_column("Review status", "Processed, Needs review, Reviewed (approved by a reviewer), Rejected or "
                          "Failed (the file could not be read). The About sheet explains each one.", (13, 15)),
         status),
        (_document_column("Execution status", "Whether every party has signed the document", (12, 20)),
         text("execution_label")),
        (_document_column("Family role", "Family root: the agreement other documents belong to. Family member: a "
                          "document linked to one. Standalone: not linked to other documents.", (12, 18)),
         text("role_label")),
        (_document_column("Latest version", "No when a newer version of this document has been found", (9, 10)),
         latest),
        (_document_column("Uploaded", f"When the file was added ({tz} time)", (16, 18)), uploaded),
        (_document_column("Overall confidence", "How sure the AI is of the values it found, on average. Shaded when "
                          "a reviewer should check it.", (11, 12)), confidence),
        (_document_column("Review notes", "Why the document needs a reviewer's attention", (16, 60)), notes),
    ]


def _field_columns(cfg: SideConfig) -> list[tuple[FieldSpec, str | None, str]]:
    """(field, sub-field, its type) per column, in Job Aid order: a field with parts has a column per part."""
    out: list[tuple[FieldSpec, str | None, str]] = []
    for spec in cfg.fields:
        if spec.type == "struct":
            out += [(spec, name, kind) for name, kind in spec.struct_fields]
        else:
            out.append((spec, None, spec.type))
    return out


def _field_header(spec: FieldSpec, sub: str | None = None) -> str:
    label = f"{spec.no}. {review.sentence_case(spec.label)}"
    return f"{label}: {review.subfield_label(sub)}" if sub else label


def _contracts_sheet(sheet: _Sheet, side: str, documents: list[_Document], tz: str, subtitle: str,
                     item_links: dict[tuple[str, str], str]) -> None:
    """A document per row and a Job Aid field per column."""
    cfg = review.side_config(side)
    doc_columns = _document_columns(tz)
    fields = _field_columns(cfg)
    band = f"Job Aid fields · {cfg.job_aid}"
    columns = _unique([column for column, _ in doc_columns]
                      + [_Column(_field_header(spec, sub), spec.description or review.sentence_case(spec.label),
                                 band, _FIELDS_FILL, _widths(kind, sub or ""))
                         for spec, sub, kind in fields]
                      + [_ID_COLUMN])
    for row, document in enumerate(documents, _FIRST_ROW):
        for col, (_, cell) in enumerate(doc_columns):
            value, shown, look = cell(document)
            sheet.put(row, col, value, shown, look)
        for col, (spec, sub, kind) in enumerate(fields, len(doc_columns)):
            view = document.views.get(spec.name)
            if view is None:
                sheet.put(row, col, None)
            elif not review.metadata_text(spec, view.value):
                empty = _EMPTY.get(view.source)
                sheet.put(row, col, empty, empty or "", _MUTED_LOOK if empty else None)
            elif spec.type == "struct_list":
                shown = review.metadata_text(spec, view.value)
                link = item_links.get((document.doc_id, spec.name))
                look = {**_look(view, document.min_confidence), **(_LINK_LOOK if link else {})}
                sheet.put(row, col, shown, shown, look, link)
            else:
                part = view.value.get(sub) if sub and isinstance(view.value, dict) else view.value
                value, shown, number = _typed(kind, sub or spec.name, part)
                sheet.put(row, col, value, shown, {**number, **(_look(view, document.min_confidence) if shown else {})})
        sheet.put(row, len(doc_columns) + len(fields), document.doc_id, document.doc_id, _ID_LOOK)
    sheet.finish(f"{data.SIDES.get(side, side)} contracts", subtitle, columns, len(documents))


def _items_sheet(sheet: _Sheet, specs: list[FieldSpec], documents: list[_Document],
                 subtitle: str) -> dict[tuple[str, str], str]:
    """A line item per row; returns where each document's items start, by (document id, field name)."""
    kinds = dict(part for spec in specs for part in spec.struct_fields)
    band = review.sentence_case(specs[0].label)
    columns = _unique([
        _document_column("Document", "The agreement name, or the file name when the document has none", (24, 48)),
        _document_column("Item", "The line's place in the document's fee table", (6, 7)),
        *[_Column(review.subfield_label(name), f"{band}: {review.subfield_label(name)}", band, _FIELDS_FILL,
                  _widths(kind, name)) for name, kind in kinds.items()],
        _ID_COLUMN,
    ])
    names = {spec.name for spec in specs}
    links: dict[tuple[str, str], str] = {}
    row = _FIRST_ROW
    for document in documents:
        for view in (v for v in document.views.values() if v.name in names and isinstance(v.value, list)):
            items = [item for item in view.value if isinstance(item, dict)]
            if items:
                links[(document.doc_id, view.name)] = sheet.location(row)
            look = _look(view, document.min_confidence)
            for number, item in enumerate(items, 1):
                sheet.put(row, 0, document.name)
                sheet.put(row, 1, number, str(number), _CENTER)
                for col, (name, kind) in enumerate(kinds.items(), 2):
                    value, shown, fmt = _typed(kind, name, item.get(name))
                    sheet.put(row, col, value, shown, {**fmt, **(look if shown else {})})
                sheet.put(row, len(kinds) + 2, document.doc_id, document.doc_id, _ID_LOOK)
                row += 1
    sheet.finish(band, f"{_plural(row - _FIRST_ROW, 'line item')} · {subtitle}", columns, row - _FIRST_ROW)
    return links


def _evidence_sheet(sheet: _Sheet, documents: list[_Document], names: dict[str, str], subtitle: str) -> None:
    """A row per value: where it was found, how sure the AI is and the quote it is based on."""
    band = "Where each value was found"

    def column(header: str, note: str, widths: tuple[int, int]) -> _Column:
        return _Column(header, note, band, _FIELDS_FILL, widths)

    columns = [
        _document_column("Document", "The agreement name, or the file name when the document has none", (24, 48)),
        _document_column("Contract side", "Sell-side or Vendor", (10, 12)),
        column("Job Aid no.", "The field's number in the Job Aid", (8, 9)),
        column("Field", "The Job Aid field", (16, 36)),
        column("Value", "The value, as on the contract sheets", (12, 48)),
        column("Found in", "This document, its parent agreement (an inherited value), a reviewer, a default or the "
               "document type", (14, 48)),
        column("Page", "The page of the quote. For an inherited value, the page of the parent agreement.", (6, 7)),
        column("Confidence", "How sure the AI is of the value. Shaded when a reviewer should check it.", (10, 11)),
        column("Evidence quote", "The text of the file the value is based on", (24, 90)),
        column("Quote found in the file", "No when the quote could not be found in the file's text: check the value",
               (10, 11)),
        _ID_COLUMN,
    ]
    row = _FIRST_ROW
    for document in documents:
        for view in document.views.values():
            shown = "" if view.value is None else review.metadata_text(view.spec, view.value)
            if not shown:
                continue
            if view.spec.type == "string_list" and isinstance(view.value, list):
                shown = _list_text(view.value)
            look = _look(view, document.min_confidence)
            found = (f"Parent agreement: {names.get(view.source_document_id or '') or 'its parent agreement'}"
                     if view.source == "INHERITED" else _FOUND_IN.get(view.source, ""))
            number = int(view.spec.no) if str(view.spec.no).isdigit() else str(view.spec.no)
            quote = " ".join(str(view.quote or "").split())
            verified = None if view.verified is None else "Yes" if view.verified else "No"
            sheet.put(row, 0, document.name)
            sheet.put(row, 1, data.SIDES.get(document.side, document.side), data.SIDES.get(document.side, ""))
            sheet.put(row, 2, number, str(number), _CENTER)
            sheet.put(row, 3, view.label)
            sheet.put(row, 4, shown, shown, look)
            sheet.put(row, 5, found)
            sheet.put(row, 6, view.page, str(view.page or ""), _CENTER)
            if view.confidence is not None:
                sheet.put(row, 7, float(view.confidence), "100%",
                          {"num_format": _PERCENT, **({"bg_color": _LOW_FILL} if "bg_color" in look else {})})
            else:
                sheet.put(row, 7, None)
            sheet.put(row, 8, quote)
            sheet.put(row, 9, verified, verified or "",
                      {**_CENTER, **({"font_color": _RED, "bold": True} if verified == "No" else {})})
            sheet.put(row, 10, document.doc_id, document.doc_id, _ID_LOOK)
            row += 1
    sheet.ws.ignore_errors({"number_stored_as_text": f"E{_FIRST_ROW + 1}:E{max(row, _FIRST_ROW + 1)}"})
    sheet.finish("Evidence", f"{_plural(row - _FIRST_ROW, 'value')} · {subtitle}", columns, row - _FIRST_ROW)


def _about_sheet(ws: Worksheet, styles: _Styles, stamp: str, scope: str, sheets: list[tuple[str, str]],
                 minimum: float) -> None:
    """What the workbook holds and what its colours mean."""
    ws.hide_gridlines(2)
    ws.set_column(0, 0, 2)
    ws.set_column(1, 1, 26)
    ws.set_column(2, 2, 100)
    text, label = styles(font_size=11), styles(font_size=11, bold=True, font_color=_GRAY)
    sample = {"font_size": 11, "border": 1, "border_color": "#D9D9D9"}
    ws.write_string(1, 1, "Contract metadata export", styles(bold=True, font_size=20, font_color=_NAVY))
    ws.set_row(1, 32)
    ws.write_string(2, 1, "Every Job Aid field of the documents listed on the Document repository page",
                    styles(font_size=11, font_color=_GRAY))
    ws.write_string(4, 1, "Exported", label)
    ws.write_string(4, 2, stamp, text)
    ws.write_string(5, 1, "Documents", label)
    ws.write_string(5, 2, scope, text)
    row = 7

    def section(title: str) -> None:
        nonlocal row
        ws.merge_range(row, 1, row, 2, title, styles(bold=True, font_size=12, font_color=_NAVY, bottom=2,
                                                     bottom_color=_NAVY))
        ws.set_row(row, 20)
        row += 1

    def line(cell: str, look: dict[str, Any], meaning: str, link: str | None = None) -> None:
        nonlocal row
        if link:
            ws.write_url(row, 1, f"internal:{link}", styles(**look), string=cell)
        elif cell:
            ws.write_string(row, 1, cell, styles(**look))
        else:
            ws.write_blank(row, 1, None, styles(**look))
        ws.write_string(row, 2, meaning, text)
        ws.set_row(row, 18)
        row += 1

    section("Sheets")
    for name, meaning in sheets:
        line(name, {"font_size": 11, **_LINK_LOOK},
             meaning, "'{}'!A1".format(name.replace("'", "''")))
    row += 1
    section("What the colours mean")
    low = f"{minimum:.0%}"
    for cell, look, meaning in [
        ("1,250,000.00", {"bg_color": _LOW_FILL}, f"The AI is less than {low} sure of the value: check it against "
                                                  "the file"),
        ("Inherited value", _LOOKS["INHERITED"], "Not stated in this document: taken from its parent agreement"),
        ("Reviewer's value", _LOOKS["MANUAL"], "Set or corrected by a reviewer"),
        ("Default value", _LOOKS["DEFAULT"], "Not stated in the file, so the standard default applies"),
        ("N/A", _MUTED_LOOK, "The field does not apply to this type of document"),
        ("Not extracted", _MUTED_LOOK, "The field was not read from this document"),
        ("", {}, "Empty: the value was not found in the document"),
        ("3 items", _LINK_LOOK, "Select it to see the document's line items"),
    ]:
        line(cell, {**sample, **look}, meaning)
    row += 1
    section("Review status")
    for status in data.STATUS_ORDER:
        line(status, {**sample, **_STATUS_LOOKS[status], "align": "center"}, _STATUS_TEXT[status])
    row += 1
    section("Tips")
    for tip in ["Use the filter buttons in the column headings to narrow the list, for example to one client or "
                "document type.",
                "Select a column heading to see what the field means.",
                "The headings and the Document column stay in view as you scroll."]:
        line("•", {"font_size": 11, "align": "right"}, tip)


def _has_items(documents: list[_Document], name: str) -> bool:
    """Whether a document has line items in the struct_list field ``name``."""
    views = (document.views.get(name) for document in documents)
    return any(view is not None and isinstance(view.value, list) and any(isinstance(item, dict) for item in view.value)
               for view in views)


def metadata_workbook(docs: pd.DataFrame, rows: dict[str, dict[str, dict[str, Any]]], names: dict[str, str],
                      tz: str, scope: str) -> bytes:
    """The workbook of ``docs`` (dataset documents) with their stored rows (side -> document id -> row). names:
    document id -> name, for inherited values; scope: which documents these are, for the About sheet."""
    documents = _documents(docs, rows)
    now = datetime.now(ZoneInfo(tz))
    stamp = f"{now:%d %b %Y, %H:%M} ({tz})"
    buffer = io.BytesIO()
    book = xlsxwriter.Workbook(buffer, {"in_memory": True, "strings_to_formulas": False, "strings_to_urls": False,
                                        "strings_to_numbers": False})
    book.set_properties({"title": "Contract metadata", "subject": scope, "comments": f"Exported {stamp}"})
    styles = _Styles(book)

    sides = [side for side in data.SIDES if any(document.side == side for document in documents)]
    by_side = {side: [document for document in documents if document.side == side] for side in sides}
    contracts = {side: _Sheet(book, styles, _sheet_name(f"{data.SIDES[side]} contracts"), f"{side.title()}Contracts")
                 for side in sides}
    item_specs: dict[str, list[FieldSpec]] = {}
    for side in sides:
        for spec in review.side_config(side).fields:
            if spec.type == "struct_list" and _has_items(by_side[side], spec.name):
                item_specs.setdefault(spec.name, []).append(spec)
    item_sheets = {name: _Sheet(book, styles, _sheet_name(review.sentence_case(specs[0].label)),
                                f"Items{index + 1}")
                   for index, (name, specs) in enumerate(item_specs.items())}
    evidence = _Sheet(book, styles, "Evidence", "EvidenceRows")
    about = book.add_worksheet("About")

    exported = f"exported {stamp}"
    links: dict[tuple[str, str], str] = {}
    for name, sheet in item_sheets.items():
        links |= _items_sheet(sheet, item_specs[name], documents, exported)
    for side, sheet in contracts.items():
        _contracts_sheet(sheet, side, by_side[side], tz, f"{_plural(len(by_side[side]), 'document')} · {exported}",
                         links)
    _evidence_sheet(evidence, documents, names, exported)

    listing = [(sheet.name, f"A document per row, with every field of the {review.side_config(side).job_aid}")
               for side, sheet in contracts.items()]
    listing += [(sheet.name, "The line items of each document's fee table, one per row")
                for sheet in item_sheets.values()]
    listing.append((evidence.name, "Where each value was found: the page, how sure the AI is and the quote"))
    minimum = min((document.min_confidence for document in documents), default=0.7)
    _about_sheet(about, styles, stamp, scope, listing, minimum)
    book.close()
    return buffer.getvalue()
