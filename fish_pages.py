"""Whole texts the chat bot wants as a picture, drawn on this computer.

The bot sends a room event with the text. One fixed program draws it in a unit of its own, which has no network, no home
folder and no keys, and the picture goes back as a media address. One text is drawn at a time, beside the listener's loop.
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import dataclasses
import json
import os
import re
import shutil
import sqlite3
import stat
import struct
import subprocess
import tempfile
import unicodedata
import urllib.parse
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import fish_issues as fi
import fish_replies as fr

HOUR = 3_600_000
MAX_AGE = 60_000  # of a request; nothing is drawn after a stop for a turn that is over
MESSAGE_AGE = 600_000
PER_MEMBER, PER_HOUR = 6, 30
MAX_TEXT, MAX_TITLE = 600, 40
STYLES = ("sans", "serif", "woodblock", "fangsong", "regular", "pen-writing")
SECONDS = 60
MEMORY = "2G"
MAX_BYTES, MAX_PIXELS = 8 * 1024 * 1024, 20_000_000
MAX_MISSING = 50
TELL_FOR = 90_000  # the bot has stopped waiting after that
UNIT = "fish-say-page"
ENDS = ("done", "failed")
_PAGE_ID_RE = re.compile(r"[0-9a-f]{40}")
_FIELDS = {"event_id", "page_id", "text", "style", "title", "vertical", "wrap"}


class Failed(Exception):
    """Why there is no picture, in one of the words busy, limit, invalid, timeout, tool and upload."""


@dataclasses.dataclass(frozen=True)
class Settings:
    command: Path  # the drawing program, a script for node
    code: Path  # the folder with the program and its packages
    exports: Mapping[str, Path]  # for each style the folder of its export

    @classmethod
    def load(cls, raw: Mapping[str, Any] | None) -> Settings | None:
        if raw is None:
            return None
        wrong = ValueError("[pages] takes command, code and a table exports with a folder for each style; command lies inside code, and paths are absolute")
        exports = raw.get("exports")
        if set(raw) != {"command", "code", "exports"} or not isinstance(exports, dict) or not exports or set(exports) - set(STYLES):
            raise wrong

        home = Path.home().resolve()

        def path(value: Any) -> Path:
            found = Path(value).expanduser() if isinstance(value, str) else Path()
            # Links are followed here, since a link that leads out of a folder ends nowhere inside the unit.
            if not found.is_absolute() or re.search(r"[:\s]", str(found := found.resolve())):
                raise wrong
            if home == found or home.is_relative_to(found):
                raise wrong
            return found

        command, code = path(raw["command"]), path(raw["code"])
        if not command.is_relative_to(code):
            raise wrong
        return cls(command, code, {style: path(folder) for style, folder in exports.items()})

    @property
    def styles(self) -> list[str]:
        return [style for style, folder in self.exports.items() if folder.is_dir()]


def request_of(content: Mapping[str, Any]) -> dict[str, Any] | None:
    """The drawing a request asks for, or None when a field is not as agreed. Nothing is normalised, since that changes variants."""
    text, title, style = content.get("text"), content.get("title", ""), content.get("style")
    vertical, wrap = content.get("vertical", False), content.get("wrap", 0)
    if (set(content) - _FIELDS or not all(isinstance(value, str) for value in (text, title, style)) or not isinstance(vertical, bool)
            or type(wrap) is not int or wrap and not 4 <= wrap <= 60 or style not in STYLES):
        return None
    if not text.strip() or len(text) > MAX_TEXT or len(title) > MAX_TITLE or any(
            unicodedata.category(char) in ("Cc", "Cf", "Cs", "Zl", "Zp") for char in text.replace("\n", "") + title):
        return None
    return {"text": text, "title": title, "style": style, "vertical": vertical, "wrap": wrap}


def command_line(settings: Settings, page: Mapping[str, Any], folder: Path) -> list[str]:
    """The whole call: a unit without network, home folder, sockets or keys that may write into one folder only."""
    limits = {
        "PrivateNetwork": "yes", "RestrictAddressFamilies": "AF_NETLINK", "NoNewPrivileges": "yes", "ProtectSystem": "strict", "ProtectHome": "tmpfs",
        "PrivateTmp": "yes", "InaccessiblePaths": "-/mnt", "MemoryMax": MEMORY, "MemorySwapMax": "0", "TasksMax": "64", "RuntimeMaxSec": str(SECONDS + 10),
        "TimeoutStopSec": "2", "WorkingDirectory": str(folder), "BindPaths": str(folder),
    }
    drawing = ["-", "--out", str(folder / "page.png"), "--report", str(folder / "page.json"), "--style", page["style"],
               "--export", str(settings.exports[page["style"]]), "--size", "64", "--max", str(MAX_TEXT + MAX_TITLE), "--timeout", str(SECONDS)]
    if page["title"]:
        drawing.append(f"--title={page['title']}")
    if page["vertical"]:
        drawing.append("--vertical")
    if page["wrap"]:
        drawing += ["--wrap", str(page["wrap"])]
    return ["systemd-run", "--user", "--quiet", "--collect", "--wait", "--pipe", "--expand-environment=no", f"--unit={UNIT}",
            "--description=A page for the chat bot", "--slice=batch.slice", *(f"--property={key}={value}" for key, value in limits.items()),
            *(f"--property=BindReadOnlyPaths={path}" for path in (settings.code, settings.exports[page["style"]])), "--",
            "/usr/bin/env", "-i", "PATH=/usr/local/bin:/usr/bin:/bin", f"HOME={folder}", "LANG=C.UTF-8", "node", str(settings.command), *drawing]


def _read(path: Path, limit: int) -> bytes:
    """A plain file that is not longer than the limit."""
    with contextlib.suppress(OSError), os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
        data = file.read(limit + 1) if stat.S_ISREG(os.fstat(file.fileno()).st_mode) else b""
        if data and len(data) <= limit:
            return data
    raise Failed("tool")


def drawing_in(folder: Path) -> tuple[bytes, dict[str, Any]]:
    """The picture and what is known about it, once both are found to be what they should be."""
    png = _read(folder / "page.png", MAX_BYTES)
    if len(png) < 45 or png[:8] != b"\x89PNG\r\n\x1a\n" or png[12:16] != b"IHDR" or b"IDAT" not in png[33:-12] or png[-8:-4] != b"IEND":
        raise Failed("tool")
    width, height = struct.unpack(">II", png[16:24])
    if not width or not height or width * height > MAX_PIXELS:
        raise Failed("tool")
    try:
        report = json.loads(_read(folder / "page.json", 65_536))
        if not isinstance(report, dict):
            raise TypeError
        raw_missing = report["missing"]
        raw_kanjivg = report["kanjivg"]
        if not isinstance(raw_missing, list) or not all(isinstance(char, str) for char in raw_missing) or not isinstance(raw_kanjivg, bool):
            raise TypeError
        missing = [char[:60] for char in raw_missing][:MAX_MISSING]
        kanjivg = raw_kanjivg
    except (ValueError, KeyError, TypeError):
        raise Failed("tool") from None
    return png, {"w": width, "h": height, "size": len(png), "missing": missing, "kanjivg": kanjivg}


def make_tables(db: sqlite3.Connection) -> None:
    fr.make_tables(db, """
        CREATE TABLE IF NOT EXISTS pages(
            page_id TEXT PRIMARY KEY, event_id TEXT NOT NULL, room_id TEXT NOT NULL, request TEXT NOT NULL, asked INTEGER NOT NULL,
            state TEXT NOT NULL, answer TEXT NOT NULL DEFAULT '{}', person TEXT NOT NULL DEFAULT '', begun INTEGER NOT NULL DEFAULT 0,
            ended INTEGER NOT NULL DEFAULT 0, told INTEGER NOT NULL DEFAULT 1, tell INTEGER NOT NULL DEFAULT 0);
    """)


class Pages:
    """The listener's part. States: asked, looked at, drawing, sending, and at the end done or failed."""

    def __init__(self, store: fr.Store, settings: Settings, client: Any, *, bot_id: str, folder: Path, ignored: frozenset[str] = frozenset(),
                 start: Callable[..., Any] = subprocess.Popen, stop: Callable[[], None] | None = None, pool: Any = None, once: bool = False,
                 say: Callable[[str], None] = lambda line: print(line, flush=True)) -> None:
        self.store, self.db, self.settings, self.client, self.bot_id = store, store.db, settings, client, bot_id
        self.ignored, self.start, self.stop, self.say = ignored | {bot_id}, start, stop or _stop_unit, say
        # The chat server can be slow, and the listener must hear replies and votes meanwhile. This thread never touches the store.
        self.pool = pool or concurrent.futures.ThreadPoolExecutor(1)
        self.teller = pool or concurrent.futures.ThreadPoolExecutor(1)
        self.telling: tuple[str, bool, concurrent.futures.Future[str]] | None = None
        self.once = once  # a single pass is over before a drawing would be
        self.page_id = ""
        self.job: concurrent.futures.Future[Any] | None = None
        self.process: Any = None
        self.parent, self.folder = folder, folder
        make_tables(self.db)
        cut = self.db.execute("SELECT * FROM pages WHERE state NOT IN ('done','failed')").fetchall()
        if cut:
            self.stop()
        for row in cut:
            self._fail(row["page_id"], "tool")
        shutil.rmtree(self.parent, ignore_errors=True)

    @property
    def busy(self) -> bool:
        return bool(self.page_id or self.telling)

    def hear(self, room_id: str, event: Mapping[str, Any]) -> None:
        content, sent = event.get("content"), event.get("origin_server_ts")
        if event.get("sender") != self.bot_id or not isinstance(content, dict) or not isinstance(sent, int) or fr.now_ms() - sent > MAX_AGE:
            return
        page_id, event_id = content.get("page_id"), content.get("event_id")
        if (not isinstance(page_id, str) or not _PAGE_ID_RE.fullmatch(page_id) or not isinstance(event_id, str) or not fr.EVENT_ID_RE.fullmatch(event_id)
                or self.db.execute("SELECT 1 FROM pages WHERE page_id=?", (page_id,)).fetchone()):
            return
        page = request_of(content)
        with self.db:
            self.db.execute("INSERT INTO pages(page_id,event_id,room_id,request,asked,state) VALUES(?,?,?,?,?,'asked')",
                            (page_id, event_id, room_id, json.dumps(page, ensure_ascii=False) if page else "", fr.now_ms()))
        if page is None or page["style"] not in self.settings.styles:
            self._fail(page_id, "invalid")
        elif self.page_id:
            self._fail(page_id, "busy")
        elif self.once:
            self._fail(page_id, "tool")
        else:
            self.page_id = page_id
            self.job = self.pool.submit(self._writer, room_id, event_id)

    def tick(self) -> None:
        if self.page_id:
            try:
                self._go_on(self._row())
            except Failed as error:
                self._end(str(error))
        for row in self.db.execute("SELECT page_id FROM pages WHERE state NOT IN ('done','failed') AND page_id<>?", (self.page_id,)).fetchall():
            # Left behind when the store could not be written.
            self._fail(row["page_id"], "tool")
        self._settle()
        if not self.telling:
            row = self.db.execute("SELECT * FROM pages WHERE told=0 AND tell<=? ORDER BY tell, asked LIMIT 1", (fr.now_ms(),)).fetchone()
            if row:
                self.telling = row["page_id"], row["state"] in ENDS, self.teller.submit(self._tell, dict(row))
                self._settle()

    def _settle(self) -> None:
        if self.telling and self.telling[2].done():
            self._told(*self.telling)
            self.telling = None

    def give_up(self, error: Exception) -> None:
        """After an error nobody thought of: a drawing never stops the listener."""
        self.say(f"pages: {type(error).__name__}")
        self.telling = None
        with contextlib.suppress(sqlite3.Error):
            if self.page_id:
                self._end("tool")

    def finish(self) -> None:
        """For a single pass: send the answers that are due."""
        for _ in range(2 * self.db.execute("SELECT count(*) FROM pages WHERE told=0 AND tell<=?", (fr.now_ms(),)).fetchone()[0]):
            self.tick()
            if self.telling:
                concurrent.futures.wait([self.telling[2]], timeout=10)

    def _row(self) -> sqlite3.Row:
        return self.db.execute("SELECT * FROM pages WHERE page_id=?", (self.page_id,)).fetchone()

    def _go_on(self, row: sqlite3.Row) -> None:
        if row["state"] == "asked" and self.job and self.job.done():
            try:
                person = self.job.result()
            except Failed:
                raise
            except Exception as error:
                self.say(f"page: the member's message was not read: {type(error).__name__}")
                raise Failed("tool") from None
            self._begin(row, person)
        elif row["state"] == "drawing":
            self._look(row)
        elif row["state"] == "sending" and self.job and self.job.done():
            try:
                url = self.job.result()
            except (Exception, SystemExit) as error:  # The client ends the program where a command would.
                self.say(f"page not sent: {type(error).__name__}")
                raise Failed("upload") from None
            if not isinstance(url, str) or not url.startswith("mxc://"):
                raise Failed("upload")
            self._end("", {**json.loads(row["answer"]), "url": url})

    def _begin(self, row: sqlite3.Row, person: str) -> None:
        since = fr.now_ms() - HOUR
        own, all_of_them = self.db.execute("SELECT count(*) FILTER (WHERE person=?), count(*) FROM pages WHERE begun>?", (person, since)).fetchone()
        if own >= PER_MEMBER or all_of_them >= PER_HOUR:
            raise Failed("limit")
        page = json.loads(row["request"])
        # Written before the start, so that a store that cannot be written never leads to a second start.
        self._set(row["page_id"], state="drawing", person=person, begun=fr.now_ms())
        try:
            self.parent.mkdir(parents=True, exist_ok=True)
            self.folder = Path(tempfile.mkdtemp(prefix="page-", dir=self.parent))
            self.process = self.start(command_line(self.settings, page, self.folder), stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL)
            with contextlib.suppress(BrokenPipeError):
                # Shorter than what a pipe holds, so this never waits.
                self.process.stdin.write(page["text"].encode())
                self.process.stdin.close()
        except OSError as error:
            self.say(f"page not begun: {type(error).__name__}")
            raise Failed("tool") from None

    def _look(self, row: sqlite3.Row) -> None:
        if self.process is None:
            raise Failed("tool")
        code, seconds = self.process.poll(), (fr.now_ms() - row["begun"]) / 1000
        if code is None:
            if seconds > SECONDS + 15:
                raise Failed("timeout")
            if not row["tell"]:
                # It is alive a round after its start, so it may be said that it draws.
                self._set(row["page_id"], told=0, tell=1)
            return
        if code not in (0, 1):
            self.say(f"page not drawn: exit {code} after {seconds:.0f} s")
            raise Failed("invalid" if code == 2 else "timeout" if code == 3 or seconds >= SECONDS else "tool")
        png, answer = drawing_in(self.folder)
        self.say(f"page drawn in {seconds:.0f} s, {len(png) // 1024} KB")
        self._set(row["page_id"], state="sending", answer=json.dumps(answer, ensure_ascii=False))
        self.process = None
        self.job = self.pool.submit(self.client.upload, "page.png", "image/png", png)

    def _end(self, why: str, answer: Mapping[str, Any] | None = None) -> None:
        # Written first: when that fails, the next round comes here again.
        if why:
            self._fail(self.page_id, why)
        else:
            self._set(self.page_id, state="done", answer=json.dumps(answer, ensure_ascii=False), request="", ended=fr.now_ms(), told=0, tell=1)
        self.page_id, self.job = "", None
        if self.process is not None:
            if self.process.poll() is None:
                self.stop()
            self.process = None
        if self.folder != self.parent:
            shutil.rmtree(self.folder, ignore_errors=True)
            self.folder = self.parent

    def _fail(self, page_id: str, why: str) -> None:
        self._set(page_id, state="failed", answer=json.dumps({"why": why}), request="", ended=fr.now_ms(), told=0, tell=1)

    def _set(self, page_id: str, **values: Any) -> None:
        with self.db:
            self.db.execute(f"UPDATE pages SET {', '.join(f'{key}=?' for key in values)} WHERE page_id=?", (*values.values(), page_id))

    def _writer(self, room_id: str, event_id: str) -> str:
        """In the other thread: who wrote the message, when it is a person's own and recent."""
        try:
            said = fi.said_in(self.client, room_id, event_id)
        except fi.Refused:
            raise Failed("invalid") from None
        sent = said.get("origin_server_ts")
        if (said.get("type") != "m.room.message" or said["sender"] in self.ignored or not isinstance(sent, int)
                or fr.now_ms() - sent > MESSAGE_AGE):
            raise Failed("invalid")
        return fi.writer_of(said)

    def _tell(self, row: Mapping[str, Any]) -> str:
        """In a thread of its own, since the other may be uploading and the chat server may take its time: what went wrong, or nothing."""
        state = row["state"] if row["state"] in ENDS else "drawing"
        content = {"event_id": row["event_id"], "page_id": row["page_id"], "state": state, **(json.loads(row["answer"]) if state in ENDS else {})}
        path = f"/_matrix/client/v3/rooms/{urllib.parse.quote(row['room_id'], safe='')}/send/{fr.PAGE_STATE_TYPE}/{uuid.uuid4().hex}"
        try:
            status, _ = self.client.request("PUT", path, data=json.dumps(content).encode(), content_type="application/json", timeout=3.0)
        except Exception as error:
            return type(error).__name__
        return f"HTTP {status}" if status >= 400 else ""

    def _told(self, page_id: str, ended: bool, sent: concurrent.futures.Future[str]) -> None:
        row = self.db.execute("SELECT * FROM pages WHERE page_id=?", (page_id,)).fetchone()
        trouble = type(error).__name__ if (error := sent.exception()) else sent.result()
        if trouble:
            self.say(f"page state not sent: {trouble}")
        if (row["state"] in ENDS) != ended:
            return  # It ended while its beginning was being told, so the end is still to tell.
        late = fr.now_ms() - max(row["begun"], row["ended"], row["asked"]) > TELL_FOR
        self._set(page_id, **({"tell": fr.now_ms() + 3_000} if trouble and not late else {"told": 1}))


def _stop_unit() -> None:
    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
        subprocess.run(["systemctl", "--user", "stop", f"{UNIT}.service"], capture_output=True, timeout=10, check=False)
