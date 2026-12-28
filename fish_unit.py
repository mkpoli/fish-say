"""One piece of work the chat bot asks for, done by a fixed program in a systemd user unit of its own.

The bot sends a room event that names the member's message. The message is read from the server, the program runs with a clean
environment, a hidden home folder and limits on time and memory, and the answer goes back as a room event. One piece is done at
a time, beside the listener's loop, and no error of it ever stops the listener.
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import tempfile
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import fish_issues as fi
import fish_replies as fr

MAX_AGE = 60_000  # of a request; nothing is done after a stop for a turn that is over
MESSAGE_AGE = 600_000
WAIT_AGE = 600_000  # of a request that waits in line; a stop can lie in between
TELL_FOR = 90_000  # the bot has stopped waiting after that
ENDS = ("done", "failed")
# One message leads to a few pieces of work. So many are a program that goes round in a circle.
LOOP = 40
_ID_RE = re.compile(r"[0-9a-f]{40}")


class Failed(Exception):
    """Why there is no answer, in one of the words limit, new, invalid, timeout, tool and upload."""


def folder_path(value: Any) -> Path:
    """An absolute path as a unit can bind it. Links are followed here, since a link out of a folder ends nowhere inside the unit."""
    found = Path(value).expanduser() if isinstance(value, str) else Path()
    if not found.is_absolute() or re.search(r"[:\s]", str(found := found.resolve())):
        raise ValueError(f"{value!r} is no absolute path without spaces and colons")
    return found


def unit_line(name: str, what: str, folder: Path, program: Sequence[str], *, seconds: int, memory: str, tasks: int, reads: Sequence[Path] = (),
              writes: Sequence[Path] = (), network: bool = False, awaited: bool = False) -> list[str]:
    """The whole call: a unit without home folder, keys or sockets of the session that may write into the named folders only.
    Work that a member waits for, `awaited`, stays out of the slice of long jobs, which gets little of a busy processor."""
    names = Path("/etc/resolv.conf").resolve()
    if network and names.is_relative_to("/mnt"):
        # Under WSL the address of the name server is kept there.
        reads = (*reads, names)
    limits = {
        **({} if network else {"PrivateNetwork": "yes"}), "RestrictAddressFamilies": "AF_INET AF_INET6 AF_UNIX AF_NETLINK" if network else "AF_NETLINK",
        "NoNewPrivileges": "yes", "ProtectSystem": "strict", "ProtectHome": "tmpfs", "PrivateTmp": "yes",
        "TemporaryFileSystem": "/mnt:ro", "InaccessiblePaths": "-/run/docker.sock -/run/dbus -/run/WSL -/run/tailscale -/run/podman -/run/containerd", "MemoryMax": memory, "MemorySwapMax": "0", "TasksMax": str(tasks),
        "RuntimeMaxSec": str(seconds), "TimeoutStopSec": "2", **({"CPUQuota": "400%"} if awaited else {}), "WorkingDirectory": str(folder),
    }
    return ["systemd-run", "--user", "--quiet", "--collect", "--wait", "--pipe", "--expand-environment=no", f"--unit={name}", f"--description={what}",
            f"--slice={'app' if awaited else 'batch'}.slice", *(f"--property={key}={value}" for key, value in limits.items()),
            *(f"--property=BindPaths={path}" for path in (folder, *writes)), *(f"--property=BindReadOnlyPaths={path}" for path in reads), "--",
            "/usr/bin/env", "-i", "PATH=/usr/local/bin:/usr/bin:/bin", f"HOME={folder}", "LANG=C.UTF-8", *program]


def read_file(path: Path, limit: int) -> bytes:
    """A plain file that is not longer than the limit."""
    with contextlib.suppress(OSError), os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
        data = file.read(limit + 1) if stat.S_ISREG(os.fstat(file.fileno()).st_mode) else b""
        if data and len(data) <= limit:
            return data
    raise Failed("tool")


class Work:
    """The listener's part, one piece at a time. States: waiting, asked, doing, sending, and at the end done or failed. A kind of work names the first fields and
    fills in the methods down to `answer_in`."""

    kind = ""  # also the name of its table
    key = ""  # the field of the request that holds its number
    state_type = ""
    doing = "doing"  # how the room event calls the state
    seconds = 60
    good_codes: tuple[int, ...] = (0,)

    def request_of(self, content: Mapping[str, Any]) -> dict[str, Any] | None:
        """What is asked for, or None when a field is not as agreed."""
        raise NotImplementedError

    def command_line(self, request: Mapping[str, Any], folder: Path) -> list[str]:
        raise NotImplementedError

    def input_of(self, request: Mapping[str, Any]) -> bytes:
        """What the program reads: shorter than what a pipe holds, so that writing it never waits."""
        return b""

    def answer_in(self, request: Mapping[str, Any], folder: Path) -> tuple[dict[str, Any], tuple[str, str, bytes] | None]:
        """The fields of the answer, and a file to upload as (name, type, bytes)."""
        raise NotImplementedError

    def look_at(self, said: Mapping[str, Any]) -> None:
        """Refuse a member's message, in the other thread, by raising Failed."""

    def __init__(self, store: fr.Store, client: Any, *, bot_id: str, folder: Path, ignored: frozenset[str] = frozenset(),
                 start: Callable[..., Any] = subprocess.Popen, stop: Callable[[], None] | None = None, pool: Any = None, once: bool = False,
                 say: Callable[[str], None] = lambda line: print(line, flush=True)) -> None:
        self.store, self.db, self.client, self.bot_id = store, store.db, client, bot_id
        self.ignored, self.start, self.stop, self.say = ignored | {bot_id}, start, stop or self._stop_unit, say
        # The chat server can be slow, and the listener must hear replies and votes meanwhile. These threads never touch the store.
        self.pool = pool or concurrent.futures.ThreadPoolExecutor(1)
        self.teller = pool or concurrent.futures.ThreadPoolExecutor(1)
        self.telling: tuple[str, str, concurrent.futures.Future[str]] | None = None
        self.once = once  # a single pass is over before a piece of work would be
        self.now = ""
        self.job: concurrent.futures.Future[Any] | None = None
        self.process: Any = None
        self.parent, self.folder = folder, folder
        fr.make_tables(self.db, f"""
            CREATE TABLE IF NOT EXISTS {self.kind}(
                id TEXT PRIMARY KEY, event_id TEXT NOT NULL, room_id TEXT NOT NULL, request TEXT NOT NULL, asked INTEGER NOT NULL,
                state TEXT NOT NULL, answer TEXT NOT NULL DEFAULT '{{}}', person TEXT NOT NULL DEFAULT '', begun INTEGER NOT NULL DEFAULT 0,
                ended INTEGER NOT NULL DEFAULT 0, told INTEGER NOT NULL DEFAULT 1, tell INTEGER NOT NULL DEFAULT 0);
        """)
        cut = self.db.execute(f"SELECT * FROM {self.kind} WHERE state NOT IN ('done','failed') AND (state<>'waiting' OR asked<=?)", (fr.now_ms() - (0 if once else WAIT_AGE),)).fetchall()
        if cut:
            self.stop()
        for row in cut:
            self._fail(row["id"], "tool")
        shutil.rmtree(self.parent, ignore_errors=True)

    def unit_name(self, folder: Path) -> str:
        """A name for each run, since a unit keeps its name for a moment after its program has ended."""
        return f"fish-say-{self.kind}-{folder.name}"

    @property
    def busy(self) -> bool:
        return bool(self.now or self.telling)

    def hear(self, room_id: str, event: Mapping[str, Any]) -> None:
        content, sent = event.get("content"), event.get("origin_server_ts")
        if event.get("sender") != self.bot_id or not isinstance(content, dict) or not isinstance(sent, int) or fr.now_ms() - sent > MAX_AGE:
            return
        number, event_id = content.get(self.key), content.get("event_id")
        if (not isinstance(number, str) or not _ID_RE.fullmatch(number) or not isinstance(event_id, str) or not fr.EVENT_ID_RE.fullmatch(event_id)
                or self.db.execute(f"SELECT 1 FROM {self.kind} WHERE id=?", (number,)).fetchone()):
            return
        request = self.request_of({name: value for name, value in content.items() if name not in (self.key, "event_id")})
        with self.db:
            self.db.execute(f"INSERT INTO {self.kind}(id,event_id,room_id,request,asked,state) VALUES(?,?,?,?,?,'waiting')",
                            (number, event_id, room_id, json.dumps(request, ensure_ascii=False) if request else "", fr.now_ms()))
        if request is None:
            self._fail(number, "invalid")
        elif self.once:
            self._fail(number, "tool")
        else:
            # The bot hears that its request has arrived, and how many are before it.
            self._set(number, told=0, tell=1)
            if not self.now:
                self._next()

    def _next(self) -> None:
        row = self.db.execute(f"SELECT * FROM {self.kind} WHERE state='waiting' ORDER BY asked, rowid LIMIT 1").fetchone()
        if row:
            self._set(row["id"], state="asked", told=1, tell=0)
            self.now = row["id"]
            self.job = self.pool.submit(self._writer, row["room_id"], row["event_id"], row["asked"])

    def tick(self) -> None:
        if self.now:
            try:
                self._go_on(self._row())
            except Failed as error:
                self._end(str(error))
        if not self.now and not self.once:
            self._next()
        for row in self.db.execute(f"SELECT id FROM {self.kind} WHERE state NOT IN ('waiting','done','failed') AND id<>?", (self.now,)).fetchall():
            # Left behind when the store could not be written.
            self._fail(row["id"], "tool")
        self._settle()
        if not self.telling:
            row = self.db.execute(f"SELECT * FROM {self.kind} WHERE told=0 AND tell<=? ORDER BY tell, asked LIMIT 1", (fr.now_ms(),)).fetchone()
            if row:
                ahead = self.db.execute(f"SELECT count(*) FROM {self.kind} WHERE state='waiting' AND (asked,rowid)<(SELECT asked,rowid FROM {self.kind} WHERE id=?)",
                                        (row["id"],)).fetchone()[0] + 1 if row["state"] == "waiting" else 0
                self.telling = row["id"], self._news(row), self.teller.submit(self._tell, dict(row), ahead)
                self._settle()

    def give_up(self, error: Exception) -> None:
        """After an error nobody thought of."""
        self.say(f"{self.kind}: {type(error).__name__}")
        if self.telling and self.telling[2].done():
            self.telling = None
        with contextlib.suppress(sqlite3.Error):
            if self.now:
                self._end("tool")

    def finish(self) -> None:
        """For a single pass: send the answers that are due."""
        for _ in range(2 * self.db.execute(f"SELECT count(*) FROM {self.kind} WHERE told=0 AND tell<=?", (fr.now_ms(),)).fetchone()[0]):
            self.tick()
            if self.telling:
                concurrent.futures.wait([self.telling[2]], timeout=10)

    def _row(self) -> sqlite3.Row:
        return self.db.execute(f"SELECT * FROM {self.kind} WHERE id=?", (self.now,)).fetchone()

    def _go_on(self, row: sqlite3.Row) -> None:
        if row["state"] == "asked" and self.job and self.job.done():
            try:
                person = self.job.result()
            except Failed:
                raise
            except Exception as error:
                self.say(f"{self.kind}: the member's message was not read: {type(error).__name__}")
                raise Failed("tool") from None
            self._begin(row, person)
        elif row["state"] == "doing":
            self._look(row)
        elif row["state"] == "sending" and self.job and self.job.done():
            try:
                url = self.job.result()
            except (Exception, SystemExit) as error:  # The client ends the program where a command would.
                self.say(f"{self.kind}: not uploaded: {type(error).__name__}")
                raise Failed("upload") from None
            if not isinstance(url, str) or not url.startswith("mxc://"):
                raise Failed("upload")
            self._end("", {**json.loads(row["answer"]), "url": url})

    def _begin(self, row: sqlite3.Row, person: str) -> None:
        if self.db.execute(f"SELECT count(*) FROM {self.kind} WHERE event_id=? AND begun>0", (row["event_id"],)).fetchone()[0] >= LOOP:
            if self.store.setting(f"{self.kind}_loop") != row["event_id"]:
                self.store.set(**{f"{self.kind}_loop": row["event_id"]})
                self.store.tell_coordinator(f"{self.kind}-loop", f"The chat bot asked for more than {LOOP} {self.kind} for one message. The rest is stopped.")
            raise Failed("limit")
        request = json.loads(row["request"])
        # Written before the start, so that a store that cannot be written never leads to a second start.
        self._set(row["id"], state="doing", person=person, begun=fr.now_ms(), told=1, tell=0)
        try:
            self.parent.mkdir(parents=True, exist_ok=True)
            self.folder = Path(tempfile.mkdtemp(prefix="work-", dir=self.parent))
            self.process = self.start(self.command_line(request, self.folder), stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            with contextlib.suppress(BrokenPipeError):
                self.process.stdin.write(self.input_of(request))
                self.process.stdin.close()
        except OSError as error:
            self.say(f"{self.kind}: not begun: {type(error).__name__}")
            raise Failed("tool") from None

    def _look(self, row: sqlite3.Row) -> None:
        if self.process is None:
            raise Failed("tool")
        code, seconds = self.process.poll(), (fr.now_ms() - row["begun"]) / 1000
        if code is None:
            if seconds > self.seconds + 15:
                raise Failed("timeout")
            if not row["tell"]:
                # It is alive a round after its start, so it may be said that it works.
                self._set(row["id"], told=0, tell=1)
            return
        if code not in self.good_codes:
            self.say(f"{self.kind}: exit {code} after {seconds:.0f} s")
            raise Failed("invalid" if code == 2 else "timeout" if code == 3 or seconds >= self.seconds else "tool")
        answer, file = self.answer_in(json.loads(row["request"]), self.folder)
        self.say(f"{self.kind}: done in {seconds:.0f} s")
        if file is None:
            self._end("", answer)
            return
        self._set(row["id"], state="sending", answer=json.dumps(answer, ensure_ascii=False))
        self.process = None
        self.job = self.pool.submit(self.client.upload, *file)

    def _end(self, why: str, answer: Mapping[str, Any] | None = None) -> None:
        # Written first: when that fails, the next round comes here again.
        if why:
            self._fail(self.now, why)
        else:
            self._set(self.now, state="done", answer=json.dumps(answer, ensure_ascii=False), request="", ended=fr.now_ms(), told=0, tell=1)
        self.now, self.job = "", None
        if self.process is not None:
            if self.process.poll() is None:
                self.stop()
                with contextlib.suppress(subprocess.TimeoutExpired):
                    self.process.wait(1)
            self.process = None
        if self.folder != self.parent:
            shutil.rmtree(self.folder, ignore_errors=True)
            self.folder = self.parent

    def _fail(self, number: str, why: str) -> None:
        self._set(number, state="failed", answer=json.dumps({"why": why}), request="", ended=fr.now_ms(), told=0, tell=1)

    def _set(self, number: str, **values: Any) -> None:
        with self.db:
            self.db.execute(f"UPDATE {self.kind} SET {', '.join(f'{name}=?' for name in values)} WHERE id=?", (*values.values(), number))

    def _writer(self, room_id: str, event_id: str, asked: int) -> str:
        """In the other thread: who wrote the message, when it is a person's own and was recent at the request."""
        try:
            said = fi.said_in(self.client, room_id, event_id)
        except fi.Refused:
            raise Failed("invalid") from None
        sent = said.get("origin_server_ts")
        if (said.get("type") != "m.room.message" or said["sender"] in self.ignored or not isinstance(sent, int)
                or asked - sent > MESSAGE_AGE):
            raise Failed("invalid")
        self.look_at(said)
        return fi.writer_of(said)

    @staticmethod
    def _news(row: Mapping[str, Any] | sqlite3.Row) -> str:
        return row["state"] if row["state"] in (*ENDS, "waiting") else "doing"

    def _tell(self, row: Mapping[str, Any], ahead: int) -> str:
        """In a thread of its own, since the other may be uploading and the chat server may take its time: what went wrong, or nothing."""
        state = row["state"] if row["state"] in ENDS else self.doing
        content = {"event_id": row["event_id"], self.key: row["id"], "state": state, **({"ahead": ahead} if ahead else {}), **(json.loads(row["answer"]) if state in ENDS else {})}
        data = json.dumps(content, ensure_ascii=False).encode()
        # The same news sent again after a lost answer has the same number, so that the chat server keeps one.
        path = f"/_matrix/client/v3/rooms/{urllib.parse.quote(row['room_id'], safe='')}/send/{self.state_type}/{hashlib.sha256(data).hexdigest()[:32]}"
        try:
            status, _ = self.client.request("PUT", path, data=data, content_type="application/json", timeout=5.0)
        except Exception as error:
            return type(error).__name__
        return f"HTTP {status}" if status >= 400 else ""

    def _settle(self) -> None:
        if self.telling and self.telling[2].done():
            self._told(*self.telling)
            self.telling = None

    def _told(self, number: str, news: str, sent: concurrent.futures.Future[str]) -> None:
        row = self.db.execute(f"SELECT * FROM {self.kind} WHERE id=?", (number,)).fetchone()
        trouble = type(error).__name__ if (error := sent.exception()) else sent.result()
        if trouble:
            self.say(f"{self.kind}: answer not sent: {trouble}")
        if self._news(row) != news:
            return  # It went on while the step before was being told, so the new one is still to tell.
        late = fr.now_ms() - max(row["begun"], row["ended"], row["asked"]) > TELL_FOR
        self._set(number, **({"tell": fr.now_ms() + 3_000} if trouble and not late else {"told": 1}))
        if news in ENDS and (late or not trouble):
            # What was answered stays in the room; here only that it was done.
            self._set(number, answer="{}")

    def _stop_unit(self) -> None:
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            subprocess.run(["systemctl", "--user", "stop", f"fish-say-{self.kind}-work-*.service"], capture_output=True, timeout=10, check=False)
