"""Plain documents that a post may carry: what they are, how large, and what they must not hold.

A name is not trusted. Each kind is recognised by its content, and a file that runs something, hides another file, or
names a place on somebody's computer is refused.
"""

from __future__ import annotations

import csv
import dataclasses
import html
import io
import os
import re
import stat
import xml.etree.ElementTree
import zipfile
import zlib
from pathlib import Path

# Discord takes about 10 MB from a bridge; Matrix, Telegram and QQ take more.
MAX_BYTES = 10_000_000
MAX_NAME_BYTES = 180
MAX_UNPACKED = 200_000_000
MAX_PARTS = 2_000

KINDS = {
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".csv": "text/csv",
    ".pdf": "application/pdf",
    ".txt": "text/plain",
}

_LOCAL_RE = re.compile(
    rb"(?<![A-Za-z0-9._-])(?:(?:/home|/Users|/mnt/[a-z])/[^/\s\"'<>]+/|/root/[.\w])|[A-Za-z]:\\+Users\\+[^\\\s]|\\\\wsl[.$]"
    rb"|\b[a-z0-9-]+\.[a-z0-9-]+\.ts\.net\b", re.IGNORECASE)
# Too short to look for among the bytes of a font or a picture.
_TILDE_RE = re.compile(rb"(?<![\w/.])~/[.\w]")
_SECRET_RE = re.compile(
    rb"-----BEGIN [A-Z ]*PRIVATE KEY-----|\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,}|sk-[A-Za-z0-9_-]{30,}|syt_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16})")
_CHAT_ID_RE = re.compile(rb"(?<![\w.])@[a-z0-9._=+-]+:[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}\b", re.IGNORECASE)
_PDF_ACTIVE_RE = re.compile(rb"/(?:JavaScript|Launch|EmbeddedFiles?|RichMedia|Encrypt)(?![A-Za-z])")
_PDF_STREAM_RE = re.compile(rb"stream\r?\n(.*?)endstream", re.DOTALL)
_XLSX_ACTIVE_RE = re.compile(r"vbaProject|vbaData|/activeX/|/embeddings/|/externalLinks/|/ctrlProps/|/macrosheets/|connections\.xml$|\.(?:bin|exe|dll|js|vbs|ps1|bat|cmd|zip)$", re.IGNORECASE)
# The same by what a part is declared to be, since its name is free.
_XLSX_DECLARED_RE = re.compile(r"macroEnabled|vbaProject|activeX|oleObject|externalLink|/relationships/(?:control|package|connections|xlMacrosheet)\b", re.IGNORECASE)
_XLSX_CALL_RE = re.compile(r"<(?:\w+:)?f\b[^>]*>[^<]*\b(?:WEBSERVICE|RTD|DDE|CALL|EXEC)\s*\(", re.IGNORECASE)
# A cell that a spreadsheet program would run: =F(…), +F(…), or =program|…
_CSV_CALL_RE = re.compile(r"\s*[=+@-].*(?:[A-Za-z]\s*\(|\|)", re.DOTALL)
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0e-\x1f\x7f]")


class FileError(ValueError):
    """Why a file may not be posted."""


@dataclasses.dataclass(frozen=True)
class Document:
    name: str
    mime: str
    data: bytes

    @property
    def size(self) -> int:
        return len(self.data)


def _private(data: bytes, *, text: bool = True) -> str:
    if _LOCAL_RE.search(data) or text and _TILDE_RE.search(data):
        return "a path or an address of somebody's computer"
    if _SECRET_RE.search(data):
        return "what looks like a key or a token"
    if _CHAT_ID_RE.search(data):
        return "the account ID of a chat member"
    return ""


def _text(data: bytes) -> str:
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        raise FileError("it is UTF-16; save it as UTF-8")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise FileError("it is no UTF-8 text") from None
    if _CONTROL_RE.search(text):
        raise FileError("it holds control characters, so it is no plain text")
    return _private(data)


def _csv(data: bytes) -> str:
    found = _text(data)
    text = data.decode("utf-8-sig")
    for mark in ",;\t":
        try:
            if any(_CSV_CALL_RE.match(cell) for row in csv.reader(io.StringIO(text, newline=""), delimiter=mark) for cell in row):
                raise FileError("it holds a formula; write the value")
        except csv.Error as error:
            raise FileError(f"it cannot be read as CSV: {error}") from None
    return found


def _pdf(data: bytes) -> str:
    if not data.startswith(b"%PDF-") or b"%%EOF" not in data[-2048:] or b"startxref" not in data[-4096:] or not re.search(rb"\d+\s+\d+\s+obj\b", data):
        raise FileError("it is no complete PDF")
    # What the page shows is in streams and may well speak of scripts; the objects of the document are outside, or in object streams.
    objects, left, found = [_PDF_STREAM_RE.sub(b"", data)], MAX_UNPACKED, _private(data, text=False)
    for stream in _PDF_STREAM_RE.finditer(data):
        head = data[max(0, stream.start() - 600):stream.start()].rpartition(b" obj")[2]
        if b"FlateDecode" not in head and b"/Fl" not in head or b"/Image" in head:
            continue
        try:
            unpacked = zlib.decompressobj().decompress(stream[1], left)
        except zlib.error:
            continue
        left -= len(unpacked)
        if left <= 0:
            raise FileError("the PDF unpacks to too much")
        found = found or _private(unpacked, text=False)
        if b"/ObjStm" in head:
            objects.append(unpacked)
    for part in objects:
        # A name may be written with hex escapes, as in /Java#53cript.
        if active := _PDF_ACTIVE_RE.search(re.sub(rb"#([0-9A-Fa-f]{2})", lambda match: bytes([int(match[1], 16)]), part)):
            raise FileError(f"the PDF is no plain document ({active[0].decode()})")
    return found


def _xml(name: str, content: bytes) -> str:
    """The text of a part of a workbook, with its character references resolved."""
    text = content.decode("utf-16" if content.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig", "replace")
    if re.search(r"<!(?:DOCTYPE|ENTITY)", text, re.IGNORECASE):
        raise FileError(f"the workbook is no plain table ({name} defines entities)")
    if name in ("[Content_Types].xml", "xl/workbook.xml") or name.endswith(".rels"):
        try:
            xml.etree.ElementTree.fromstring(content)
        except xml.etree.ElementTree.ParseError as error:
            raise FileError(f"the workbook is damaged: {name}, {error}") from None
    return html.unescape(text)


def _xlsx(data: bytes) -> str:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as book:
            parts = book.infolist()
            names = {part.filename for part in parts}
            if not {"[Content_Types].xml", "xl/workbook.xml"} <= names:
                raise FileError("it is no Excel workbook")
            if len(parts) > MAX_PARTS or sum(part.file_size for part in parts) > MAX_UNPACKED:
                raise FileError("the workbook unpacks to too much")
            for part in parts:
                if part.flag_bits & 1:
                    raise FileError("the workbook is locked with a password")
                # Printer settings are written by Excel itself and run nothing.
                if _XLSX_ACTIVE_RE.search("/" + part.filename) and not re.fullmatch(r"xl/printerSettings/printerSettings\d+\.bin", part.filename):
                    raise FileError(f"the workbook is no plain table ({part.filename})")
            for part in parts:
                content = book.read(part)
                if not part.filename.lower().endswith((".xml", ".rels", ".vml")):
                    continue
                text = _xml(part.filename, content)
                if part.filename == "[Content_Types].xml" or part.filename.endswith(".rels"):
                    if declared := _XLSX_DECLARED_RE.search(text):
                        raise FileError(f"the workbook is no plain table ({declared[0]})")
                elif _XLSX_CALL_RE.search(text):
                    raise FileError(f"the workbook holds a formula that calls something outside ({part.filename})")
                # A cell may be written in several runs, so the text is read with and without its tags.
                if found := _private(text.encode()) or _private(re.sub(r"<[^>]*>", "", text).encode()):
                    return f"{found} (in {part.filename})"
    except FileError:
        raise
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError, ValueError, EOFError, OSError) as error:
        raise FileError(f"it cannot be read as an Excel workbook: {error}") from None
    except Exception as error:  # zlib.error and lzma.LZMAError have no common parent.
        raise FileError(f"the workbook is damaged: {error}") from None
    return ""


_CHECKS = {".xlsx": _xlsx, ".csv": _csv, ".pdf": _pdf, ".txt": _text}


def read_document(path: Path) -> Document:
    """The file, read once, so that what is checked is what is sent. Raises FileError when it may not be posted."""
    name, kind = path.name, path.suffix.lower()
    if kind not in KINDS:
        raise FileError(f"{name}: only {', '.join(sorted(KINDS))} can be sent; a picture goes with --image")
    if name.startswith(".") or not name.isprintable() or len(name.encode("utf-8", "replace")) > MAX_NAME_BYTES:
        raise FileError(f"{name!r}: give the file a plain, shorter name")
    try:
        # O_NONBLOCK keeps a pipe from holding the program; a link could lead to a file nobody meant to send.
        handle = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as error:
        reason = "it is a link; name the file itself" if path.is_symlink() else error.strerror
        raise FileError(f"{name}: {reason}") from None
    if not stat.S_ISREG(os.fstat(handle).st_mode):
        os.close(handle)
        raise FileError(f"{name}: it is no file")
    with os.fdopen(handle, "rb") as file:
        data = file.read(MAX_BYTES + 1)
    if not data:
        raise FileError(f"{name}: it is empty")
    if len(data) > MAX_BYTES:
        raise FileError(f"{name}: it is larger than {MAX_BYTES // 1_000_000} MB, which not every chat takes; split it")
    try:
        found = _private(name.encode("utf-8", "replace")) or _CHECKS[kind](data)
    except FileError as error:
        raise FileError(f"{name}: {error}") from None
    if found:
        raise FileError(f"{name}: it holds {found}; take that out first")
    return Document(name, KINDS[kind], data)
