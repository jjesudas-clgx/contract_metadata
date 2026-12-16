"""Outlook .msg files ([MS-OXMSG]: MAPI properties in an OLE2 compound file), read with olefile: the sender,
recipients, date and subject, the body as plain text and the attachments, including attached Outlook items.

The body is the plain-text body when it has text, else the HTML body, else the compressed RTF body ([MS-OXRTFCP])
converted to text (an RTF body that wraps HTML, [MS-OXRTFEX], is read as that HTML).
"""
from __future__ import annotations

import codecs
import email.utils
import io
import logging
import re
import struct
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser

log = logging.getLogger(__name__)

OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
MAX_DEPTH = 3  # Outlook items attached inside one another that are read (a forwarded email in a forwarded email ...)

# MAPI property ids ([MS-OXPROPS])
_SUBJECT, _NORMALIZED_SUBJECT = 0x0037, 0x0E1D
_SENT_REPRESENTING = (0x0042, 0x5D02, 0x0065)  # name, SMTP address, address: whom the email is from
_SENDER = (0x0C1A, 0x5D01, 0x0C1F)  # who sent it (a delegate sends on behalf of the above)
_SUBMIT_TIME, _DELIVERY_TIME, _TRANSPORT_HEADERS = 0x0039, 0x0E06, 0x007D
_DISPLAY_TO, _DISPLAY_CC = 0x0E04, 0x0E03
_BODY, _RTF_COMPRESSED, _HTML = 0x1000, 0x1009, 0x1013
_CODEPAGE, _INTERNET_CPID = 0x3FFD, 0x3FDE
_RECIPIENT_TYPE, _DISPLAY_NAME, _EMAIL_ADDRESS, _SMTP_ADDRESS = 0x0C15, 0x3001, 0x3003, 0x39FE
_ATTACH_DATA, _ATTACH_FILENAME, _ATTACH_METHOD, _ATTACH_LONG_FILENAME = 0x3701, 0x3704, 0x3705, 0x3707
_ATTACH_CONTENT_ID, _ATTACHMENT_HIDDEN = 0x3712, 0x7FFE
_EMBEDDED_MESSAGE = 5  # PR_ATTACH_METHOD of an attached Outlook item
_PT_LONG, _PT_BOOLEAN, _PT_SYSTIME = 0x0003, 0x000B, 0x0040
_STREAM, _STORAGE = 2, 1  # olefile entry types

_CODEPAGES = {1200: "utf-16-le", 1201: "utf-16-be", 10000: "mac-roman", 20127: "ascii", 20866: "koi8-r",
              21866: "koi8-u", 50220: "iso2022-jp", 50221: "iso2022-jp", 50222: "iso2022-jp", 51932: "euc-jp",
              51949: "euc-kr", 52936: "hz", 54936: "gb18030", 65001: "utf-8"}


@dataclass
class Attachment:
    name: str
    data: bytes | None = None  # the file; None for an attached Outlook item or one that could not be read
    message: Message | None = None  # an attached Outlook item
    content_id: str | None = None
    hidden: bool = False
    inline: bool = False  # shown in the body (a logo, a signature image or a pasted picture), not attached as a file
    error: str | None = None  # why there is neither data nor a message


@dataclass
class Message:
    subject: str | None = None
    sender: str | None = None  # 'Name <address>'
    to: list[str] = field(default_factory=list)
    cc: list[str] = field(default_factory=list)
    sent: datetime | None = None  # UTC
    body: str = ""
    attachments: list[Attachment] = field(default_factory=list)


def is_msg(data: bytes, file_name: str = "") -> bool:
    """An Outlook item (an OLE2 file holding a message's properties), not a Word .doc; a damaged OLE2 file is one
    when it is named .msg."""
    if data[:8] != OLE_MAGIC:
        return False
    try:
        import olefile

        with olefile.OleFileIO(io.BytesIO(data)) as ole:
            names = {kid.name.lower() for kid in ole.root.kids}
    except Exception:
        return file_name.lower().endswith(".msg")
    return "__properties_version1.0" in names and any(n.startswith("__substg1.0_") for n in names)


def read_msg(data: bytes, depth: int = 0) -> Message:
    """The email in an Outlook .msg file; depth: how many Outlook items this file is attached inside."""
    import olefile

    with olefile.OleFileIO(io.BytesIO(data)) as ole:
        return _message(ole, [], 32, depth, None)


def _codec(codepage: int | None) -> str | None:
    """The Python codec of a Windows code page; None when unknown."""
    if not codepage or codepage < 0:
        return None
    name = _CODEPAGES.get(codepage)
    if name is None:
        name = f"iso8859-{codepage - 28590}" if 28591 <= codepage <= 28606 else f"cp{codepage}"
    try:
        return codecs.lookup(name).name
    except LookupError:
        return None


class _Props:
    """The properties of one object of a .msg file (the email, a recipient, an attachment or an attached email):
    variable-length values are streams of its storage, fixed-length ones are in its property stream after a header
    of header bytes."""

    def __init__(self, ole, path: list[str], header: int, codec: str | None):
        self.ole, self.path = ole, path
        entry = ole.root
        for name in path:
            entry = entry.kids_dict[name.lower()]
        self.kids = {kid.name.lower(): kid for kid in entry.kids}
        stream = self._read("__properties_version1.0") or b""
        self.fixed = {struct.unpack_from("<I", stream, off)[0]: stream[off + 8:off + 16]
                      for off in range(header, len(stream) - 15, 16)}
        own = _codec(self.long(_CODEPAGE)) or _codec(self.long(_INTERNET_CPID))
        if own and ("16" in own or "32" in own):  # not a code page of 8-bit strings
            own = None
        self.codec = own or codec or "cp1252"

    def _read(self, name: str) -> bytes | None:
        kid = self.kids.get(name.lower())
        if kid is None or kid.entry_type != _STREAM:
            return None
        with self.ole.openstream(self.path + [kid.name]) as stream:
            return stream.read()

    def storages(self, prefix: str) -> list[str]:
        prefix = prefix.lower()
        return sorted(kid.name for key, kid in self.kids.items() if key.startswith(prefix) and kid.entry_type == _STORAGE)

    def string(self, prop: int) -> str | None:
        raw = self._read(f"__substg1.0_{prop:04X}001F")
        if raw is not None:
            text = raw.decode("utf-16-le", "replace")
        else:
            raw = self._read(f"__substg1.0_{prop:04X}001E")
            if raw is None:
                return None
            try:
                text = raw.decode(self.codec)
            except UnicodeDecodeError:  # the code page an ANSI file declares is often not its strings' one
                text = raw.decode("cp1252", "replace")
        return text.split("\x00", 1)[0].strip() or None

    def binary(self, prop: int) -> bytes | None:
        return self._read(f"__substg1.0_{prop:04X}0102")

    def long(self, prop: int) -> int | None:
        value = self.fixed.get(prop << 16 | _PT_LONG)
        return struct.unpack_from("<i", value)[0] if value else None

    def boolean(self, prop: int) -> bool:
        value = self.fixed.get(prop << 16 | _PT_BOOLEAN)
        return bool(value and any(value[:2]))

    def time(self, prop: int) -> datetime | None:
        value = self.fixed.get(prop << 16 | _PT_SYSTIME)
        if not value:
            return None
        try:  # FILETIME: 100-nanosecond intervals since 1601 (UTC)
            t = datetime(1601, 1, 1, tzinfo=timezone.utc) + timedelta(microseconds=struct.unpack_from("<Q", value)[0] // 10)
        except OverflowError:
            return None
        return t if 1970 <= t.year <= 2100 else None


def _message(ole, path: list[str], header: int, depth: int, codec: str | None) -> Message:
    p = _Props(ole, path, header, codec)
    msg = Message(subject=p.string(_SUBJECT) or p.string(_NORMALIZED_SUBJECT),
                  sender=_person(*map(p.string, _SENT_REPRESENTING)) or _person(*map(p.string, _SENDER)),
                  sent=p.time(_SUBMIT_TIME) or p.time(_DELIVERY_TIME) or _header_date(p.string(_TRANSPORT_HEADERS)))
    for name in p.storages("__recip_version1.0_#"):
        r = _Props(ole, path + [name], 8, p.codec)
        who = _person(r.string(_DISPLAY_NAME), r.string(_SMTP_ADDRESS), r.string(_EMAIL_ADDRESS))
        kind = (r.long(_RECIPIENT_TYPE) or 1) & 0x0F  # 1 To, 2 Cc, 3 Bcc (high bits are flags)
        if who and kind in (1, 2):
            (msg.cc if kind == 2 else msg.to).append(who)
    if not msg.to and not msg.cc:
        msg.to, msg.cc = _split(p.string(_DISPLAY_TO)), _split(p.string(_DISPLAY_CC))

    raw_html = p.binary(_HTML)
    html = decode_html(raw_html, p.long(_INTERNET_CPID)) if raw_html is not None else p.string(_HTML)
    body, rtf = p.string(_BODY) or "", ""
    if not body.strip() and html:
        body = html_to_text(html)
    if not body.strip():
        compressed = p.binary(_RTF_COMPRESSED)
        if compressed:
            try:
                rtf = decompress_rtf(compressed).decode("latin-1")
                body = rtf_to_text(rtf)
            except ValueError:
                pass
    msg.body = body.strip()

    references = "\n".join((msg.body, html or "", rtf)).lower()  # where the body shows images: 'cid:<content id>'
    for number, name in enumerate(p.storages("__attach_version1.0_#"), start=1):
        att = Attachment(name="")
        try:
            a = _Props(ole, path + [name], 8, p.codec)
            att.name = a.string(_ATTACH_LONG_FILENAME) or a.string(_ATTACH_FILENAME) or a.string(_DISPLAY_NAME) or ""
            att.content_id = (a.string(_ATTACH_CONTENT_ID) or "").strip("<> ") or None
            att.hidden = a.boolean(_ATTACHMENT_HIDDEN)
            item = a.kids.get("__substg1.0_3701000d")
            if item is not None and item.entry_type == _STORAGE:
                if a.long(_ATTACH_METHOD) != _EMBEDDED_MESSAGE:
                    att.error = "an embedded object"
                elif depth >= MAX_DEPTH:
                    att.error = "attached too deeply"
                else:
                    att.message = _message(ole, path + [name, item.name], 24, depth + 1, p.codec)
                    att.name = att.name or att.message.subject or ""
            else:
                att.data = a.binary(_ATTACH_DATA)
                if att.data is None:
                    att.error = "no file"
        except Exception as exc:  # a damaged attachment: list it as unread, keep the email
            log.warning("attachment %d of an Outlook item not read (%s: %s)", number, type(exc).__name__, exc)
            att.data, att.message, att.error = None, None, "could not be opened"
        att.name = " ".join(att.name.split()) or f"attachment {number}"
        att.inline = att.hidden or bool(att.content_id and f"cid:{att.content_id.lower()}" in references)
        msg.attachments.append(att)
    return msg


def _person(name: str | None, *addresses: str | None) -> str | None:
    """'Name <address>' (an Exchange address, '/O=...', is left out)."""
    address = next((a for a in addresses if a and "@" in a and not a.startswith("/")), None)
    if name and address and address.lower() not in name.lower():
        return f"{name} <{address}>"
    return name or address


def _split(names: str | None) -> list[str]:
    return [n.strip() for n in (names or "").split(";") if n.strip()]


def _header_date(headers: str | None) -> datetime | None:
    """The Date: of the internet headers a received email keeps."""
    m = re.search(r"(?im)^date:[ \t]*(.+)$", headers or "")
    if not m:
        return None
    try:
        t = email.utils.parsedate_to_datetime(m.group(1).strip())
    except (TypeError, ValueError, IndexError):
        return None
    return (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def decode_html(raw: bytes, codepage: int | None = None) -> str:
    """HTML bytes as text: in the email's internet code page, else the charset the HTML declares, else UTF-8."""
    if raw.startswith(codecs.BOM_UTF8):
        return raw[3:].decode("utf-8", "replace")
    if raw[:2] in (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE):
        return raw.decode("utf-16", "replace")
    declared = re.search(rb"""<meta[^>]*charset\s*=\s*["']?\s*([\w.:-]+)""", raw[:8192], re.I)
    for name in (_codec(codepage), declared and declared.group(1).decode("ascii", "replace"), "utf-8"):
        if name:
            try:
                return raw.decode(name)
            except (LookupError, UnicodeDecodeError):
                pass
    return raw.decode("cp1252", "replace")


# ------------------------------------------------------------------ HTML

class _HTMLText(HTMLParser):
    _BLOCK = {"address", "article", "aside", "blockquote", "caption", "center", "dd", "div", "dl", "dt", "fieldset",
              "figure", "footer", "form", "h1", "h2", "h3", "h4", "h5", "h6", "header", "hr", "li", "main", "nav", "ol",
              "p", "pre", "section", "table", "tr", "ul"}
    _HIDDEN = {"head", "script", "style", "title", "xml"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.hidden: str | None = None  # the element whose content is skipped
        self.pre = 0
        self.cells = 0  # cells started in the current table row

    def _at_line_start(self) -> bool:
        return not self.out or self.out[-1].endswith("\n")

    def _newline(self):
        if not self._at_line_start():
            self.out.append("\n")

    def handle_starttag(self, tag, attrs):
        if self.hidden:
            if not (self.hidden == "head" and tag == "body"):  # a <head> that is never closed ends at <body>
                return
            self.hidden = None
        if tag in self._HIDDEN:
            self.hidden = tag
        elif tag == "br":
            self.out.append("\n")
        elif tag in ("td", "th"):
            if self.cells and not self._at_line_start():
                self.out.append(" | ")
            self.cells += 1
        elif tag in self._BLOCK:
            self._newline()
            if tag == "tr":
                self.cells = 0
            elif tag == "li":
                self.out.append("- ")
            elif tag == "pre":
                self.pre += 1

    def handle_endtag(self, tag):
        if self.hidden:
            if tag == self.hidden:
                self.hidden = None
            return
        if tag in self._BLOCK:
            self._newline()
            if tag == "pre":
                self.pre = max(0, self.pre - 1)

    def handle_data(self, data):
        if self.hidden:
            return
        if not self.pre:
            data = re.sub(r"\s+", " ", data)
            if self._at_line_start():
                data = data.lstrip()
        if data:
            self.out.append(data)


def html_to_text(html: str) -> str:
    """The text of an HTML document as a reader sees it: a line per paragraph, ' | ' between table cells."""
    parser = _HTMLText()
    try:
        parser.feed(html)
        parser.close()
    except Exception:  # malformed markup: keep what was read
        pass
    return _tidy("".join(parser.out))


def _tidy(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\xa0", " ").replace("\x00", "")
    return re.sub(r"\n{3,}", "\n\n", "\n".join(line.rstrip() for line in text.split("\n"))).strip()


# ------------------------------------------------------------------ RTF

_RTF_PREFILL = (b"{\\rtf1\\ansi\\mac\\deff0\\deftab720{\\fonttbl;}{\\f0\\fnil \\froman \\fswiss \\fmodern \\fscript "
                b"\\fdecor MS Sans SerifSymbolArialTimes New RomanCourier{\\colortbl\\red0\\green0\\blue0\r\n\\par "
                b"\\pard\\plain\\f0\\fs20\\b\\i\\u\\tab\\tx")


def decompress_rtf(data: bytes) -> bytes:
    """PR_RTF_COMPRESSED ([MS-OXRTFCP]) -> RTF."""
    if len(data) < 16:
        raise ValueError("compressed RTF is too short")
    size, raw_size, magic, _crc = struct.unpack_from("<IIII", data)
    if magic == 0x414C454D:  # 'MELA': stored uncompressed
        return data[16:16 + raw_size]
    if magic != 0x75465A4C:  # 'LZFu'
        raise ValueError("not compressed RTF")
    window = bytearray(4096)
    window[:len(_RTF_PREFILL)] = _RTF_PREFILL
    pos, out = len(_RTF_PREFILL), bytearray()
    i, end = 16, min(len(data), size + 4)
    while i < end:
        flags = data[i]
        i += 1
        for bit in range(8):
            if i >= end:
                break
            if flags >> bit & 1:  # a reference into the window: 12-bit offset, 4-bit length - 2
                if i + 1 >= end:
                    return bytes(out)
                offset, length = data[i] << 4 | data[i + 1] >> 4, (data[i + 1] & 0x0F) + 2
                i += 2
                if offset == pos:  # the end marker
                    return bytes(out)
                for k in range(length):
                    c = window[(offset + k) & 0xFFF]
                    window[pos] = c
                    pos = (pos + 1) & 0xFFF
                    out.append(c)
            else:
                window[pos] = data[i]
                pos = (pos + 1) & 0xFFF
                out.append(data[i])
                i += 1
    return bytes(out)


_RTF_TOKEN = re.compile(r"\\([a-zA-Z]{1,32})(-?\d{1,10})? ?|\\'([0-9a-fA-F]{2})|\\(.)|([{}])|[\r\n]+|[^\\{}\r\n]+|\\",
                        re.S)
# destinations whose text is not part of the document's text
_RTF_HIDDEN = {"annotation", "atnauthor", "atnid", "colortbl", "datastore", "fldinst", "filetbl", "fonttbl", "footer",
               "footerf", "footerl", "footerr", "footnote", "header", "headerf", "headerl", "headerr", "info",
               "latentstyles", "listoverridetable", "listtable", "nonshppict", "object", "pict", "pntxta", "pntxtb",
               "revtbl", "rsidtbl", "shpinst", "stylesheet", "themedata", "xmlnstbl"}
_RTF_WORDS = {"par": "\n", "line": "\n", "sect": "\n\n", "page": "\n\n", "row": "\n", "tab": "\t", "cell": " | ",
              "nestcell": " | ", "emdash": "\u2014", "endash": "\u2013", "emspace": " ", "enspace": " ",
              "qmspace": " ", "bullet": "\u2022", "lquote": "\u2018", "rquote": "\u2019", "ldblquote": "\u201c",
              "rdblquote": "\u201d"}
_RTF_SYMBOLS = {"\\": "\\", "{": "{", "}": "}", "~": " ", "_": "-", "-": "", "\n": "\n", "\r": "\n"}
_RTF_CHARSETS = {"mac": "mac-roman", "pc": "cp437", "pca": "cp850"}


def rtf_to_text(rtf: str | bytes) -> str:
    """The text of an RTF document; for RTF that wraps HTML (\\fromhtml1, as Outlook stores HTML emails), the text of
    that HTML."""
    if isinstance(rtf, bytes):
        rtf = rtf.decode("latin-1")  # RTF is 7-bit; \'hh escapes carry the bytes of the document's code page
    out: list[str] = []
    pending = bytearray()  # \'hh bytes, decoded together so multi-byte characters survive
    codec = "cp1252"
    stack: list[tuple] = []
    hidden = htmlrtf = tag = star = fromhtml = False
    uc, skip_chars = 1, 0  # \ucN: characters after \uN that stand in for it

    def flush():
        if pending:
            out.append(pending.decode(codec, "replace"))
            pending.clear()

    i, n = 0, len(rtf)
    while i < n:
        m = _RTF_TOKEN.match(rtf, i)
        assert m is not None  # the pattern matches any character, so every step consumes at least one
        i = m.end()
        word, param, hexbyte, symbol, brace = m.groups()
        if star and word is None and m.group(0).strip("\r\n"):  # \* not followed by a control word: ignore the group
            hidden, star = True, False
        visible = not hidden and (tag or not htmlrtf)
        if brace:
            flush()
            if brace == "{":
                stack.append((hidden, htmlrtf, tag, uc))
                tag = False
            elif stack:
                hidden, htmlrtf, tag, uc = stack.pop()
            skip_chars = 0
        elif word is not None:
            number = int(param) if param else None
            if word == "bin":  # binary data follows
                i += max(number or 0, 0)
                continue
            if star:
                star = False
                if word == "htmltag" and fromhtml:
                    flush()
                    tag = True
                else:
                    hidden = True
                continue
            if hidden:
                continue
            if word in _RTF_HIDDEN:
                hidden = True
            elif word == "u" and number is not None:
                if visible and number % 65536:
                    flush()
                    out.append(chr(number % 65536))
                skip_chars = uc
            elif word == "uc":
                uc = max(number or 0, 0)
            elif word == "ansicpg":
                codec = _codec(number) or codec
            elif word in _RTF_CHARSETS:
                codec = _RTF_CHARSETS[word]
            elif word == "fromhtml":
                fromhtml = number != 0
            elif word == "htmlrtf":
                htmlrtf = number != 0
            elif word in _RTF_WORDS and visible:
                flush()
                if word == "row" and out and out[-1] == " | ":
                    out.pop()
                out.append(_RTF_WORDS[word])
        elif hexbyte is not None:
            if skip_chars:
                skip_chars -= 1
            elif visible:
                pending.append(int(hexbyte, 16))
        elif symbol is not None:
            if symbol == "*":
                star = True
            elif symbol in _RTF_SYMBOLS and visible:
                flush()
                out.append(_RTF_SYMBOLS[symbol])
        elif m.group(0)[0] not in "\r\n\\":  # text
            chunk = m.group(0)
            if skip_chars:
                dropped = min(skip_chars, len(chunk))
                chunk, skip_chars = chunk[dropped:], skip_chars - dropped
            if visible and chunk:
                pending.extend(chunk.encode("latin-1", "replace"))
    flush()
    text = "".join(out).encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")  # pair \uN surrogates
    return html_to_text(text) if fromhtml else _tidy(text)
