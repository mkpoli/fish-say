"""Plain documents that a post may carry: what they are, how large, and what they must not hold.

A name is not trusted. Each kind is recognised by its content, and a file that runs something, hides another file, or
names a place on somebody's computer is refused.
"""

from __future__ import annotations

import dataclasses
import io
import os
import re
import stat
import zipfile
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
    rb"(?<![A-Za-z0-9._-])(?:/home|/Users)/[A-Za-z0-9._-]+/|[A-Za-z]:\\+Users\\+[^\\\s]|\\\\wsl[.$]|\b[a-z0-9-]+\.[a-z0-9-]+\.ts\.net\b", re.IGNORECASE)
_SECRET_RE = re.compile(
    rb"-----BEGIN [A-Z ]*PRIVATE KEY-----|\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,}|sk-[A-Za-z0-9_-]{30,}|syt_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16})")
_CHAT_ID_RE = re.compile(rb"@(?:qq|discord|telegram|wecom|irc)_[A-Za-z0-9]{3,}:[a-z0-9.-]+", re.IGNORECASE)
_PDF_ACTIVE_RE = re.compile(rb"/(?:JavaScript|Launch|EmbeddedFiles?|RichMedia|Encrypt)(?![A-Za-z])")
_XLSX_ACTIVE_RE = re.compile(r"vbaProject|vbaData|/activeX/|/embeddings/|/externalLinks/|/ctrlProps/|/macrosheets/|connections\.xml$|\.(?:bin|exe|dll|js|vbs|ps1|bat|cmd|zip)$", re.IGNORECASE)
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


def _private(data: bytes) -> str:
    if _LOCAL_RE.search(data):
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


def _pdf(data: bytes) -> str:
    if not data.startswith(b"%PDF-") or b"%%EOF" not in data[-2048:]:
        raise FileError("it is no complete PDF")
    # A name may be written with hex escapes, as in /Java#53cript.
    names = re.sub(rb"#([0-9A-Fa-f]{2})", lambda match: bytes([int(match[1], 16)]), data)
    if active := _PDF_ACTIVE_RE.search(names):
        raise FileError(f"the PDF is no plain document ({active[0].decode()})")
    return _private(data)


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
                if part.filename == "[Content_Types].xml" and b"macroEnabled" in content:
                    raise FileError("the workbook holds macros")
                if part.filename.endswith((".xml", ".rels", ".vml")) and (found := _private(content)):
                    return f"{found} (in {part.filename})"
    except FileError:
        raise
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError, ValueError, EOFError, OSError) as error:
        raise FileError(f"it cannot be read as an Excel workbook: {error}") from None
    except Exception as error:  # zlib.error and lzma.LZMAError have no common parent.
        raise FileError(f"the workbook is damaged: {error}") from None
    return ""


_CHECKS = {".xlsx": _xlsx, ".csv": _text, ".pdf": _pdf, ".txt": _text}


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
