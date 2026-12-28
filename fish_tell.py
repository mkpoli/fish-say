"""Private messages of the chat bot to the owner, sent through the owner's message hub.

The key of the hub opens more than sending, so it stays on this computer. The bot leaves each matter in the private data of its
account, and reads there whether it was sent. What the matter says is held in memory alone: no log and no table of this program has it."""

from __future__ import annotations

import concurrent.futures
import dataclasses
import json
import re
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import fish_replies as fr

TELL_KEY, TOLD_KEY = "io.github.mkpoli.fish_say.tell", "io.github.mkpoli.fish_say.told"
SOURCE = "fish"
MINUTE = 60_000
PAUSES = (1, 5, 15, 60)  # minutes after each failure, and then the last one again
KEEP = 30 * 86_400_000
OPEN = 14 * 86_400  # seconds the hub keeps a matter together
MAX_BODY = 1900  # the hub cuts at 2000
LINK_RE = re.compile(r"https://([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)((?:/[^\s\\]*)?)")
ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{3,63}")


@dataclasses.dataclass(frozen=True)
class Settings:
    url: str
    token_file: Path
    link_hosts: tuple[str, ...] = ("matrix.to", "github.com")
    quiet: tuple[int, int] = (0, 8)  # hours of this computer's clock in which a message makes no sound

    @classmethod
    def load(cls, raw: Mapping[str, Any] | None) -> Settings | None:
        if raw is None:
            return None
        url, file, hosts = raw.get("url"), raw.get("token_file"), raw.get("link_hosts", list(cls.link_hosts))
        if (set(raw) - {"url", "token_file", "link_hosts"} or not isinstance(url, str) or not url.startswith("https://") or not isinstance(file, str)
                or not file or not isinstance(hosts, list)):
            raise ValueError("[tell] takes url (https), token_file and link_hosts")
        return cls(url, Path(file).expanduser(), tuple(str(host).lower() for host in hosts))


class _Stay(urllib.request.HTTPRedirectHandler):
    """The key goes to the address in the settings and to no other."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def post(settings: Settings, payload: Mapping[str, Any]) -> Any:
    """The hub's answer. OSError when there is none; its text never holds a part of the message."""
    request = urllib.request.Request(settings.url, json.dumps(payload).encode(), {
        "content-type": "application/json", "authorization": f"Bearer {settings.token_file.read_text().strip()}", "user-agent": "fish-say"})
    try:
        with urllib.request.build_opener(_Stay).open(request, timeout=30) as answer:
            return json.loads(answer.read(100_000))
    except urllib.error.HTTPError as error:
        raise OSError(f"HTTP {error.code}") from None
    except ValueError:
        raise OSError("no JSON") from None


def arrived(answer: Any, key: str) -> bool:
    return isinstance(answer, dict) and any(isinstance(answer.get(name), list) and key in answer[name] for name in ("sent", "updated", "skipped"))


def _size(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2  # as the hub counts


def message(item: Mapping[str, Any], settings: Settings, hour: int) -> dict[str, Any]:
    """One matter as the hub takes it. ValueError when it is not whole."""
    text = lambda key, limit: fr.clean_text(item[key])[:limit].strip() if isinstance(item.get(key), str) else ""
    line = lambda key: fr.clean_line(text(key, 80), 80)
    room_id, event_id = item.get("room_id"), item.get("event_id")
    what, wanted = text("what", 600), text("wanted", 200)
    if not what or not isinstance(room_id, str) or not fr.ROOM_ID_RE.fullmatch(room_id) or not isinstance(event_id, str) or not fr.EVENT_ID_RE.fullmatch(event_id):
        raise ValueError("it is not whole")
    body = what + (f"\n希望：{wanted}" if wanted else "")
    notes = [fr.clean_line(note, 200) for note in item.get("notes") or [] if isinstance(note, str) and note.strip()] if isinstance(item.get("notes"), list) else []
    left = len(notes)
    for note in reversed(notes):  # The newest first, since what does not fit is left out at the end.
        if _size(f"{body}\n・{note}") > MAX_BODY - 40:
            break
        body, left = f"{body}\n・{note}", left - 1
    more = item.get("more")
    left += more if isinstance(more, int) and not isinstance(more, bool) and 0 < more < 100_000 else 0
    links = []
    for link in (item.get("links") if isinstance(item.get("links"), list) else [])[:4]:
        found = LINK_RE.fullmatch(link) if isinstance(link, str) and len(link) <= 500 else None
        host = found[1].lower() if found else ""
        if found and any(host == own or host.endswith("." + own) for own in settings.link_hosts):
            links.append({"label": host + found[2][-24:] if len(found[2]) > 1 else host, "url": link})
    start, end = settings.quiet
    return {
        "key": item["id"], "title": f"大肥魚：{line('who') or '成員'}在{line('room') or '聊天室'}", "body": body + (f"\n另有{left}條" if left else ""),
        "url": f"https://matrix.to/#/{room_id}/{event_id}", "priority": "low" if start <= hour < end else "normal",
        **({"links": [{**link, "label": link["label"][:40]} for link in links]} if links else {}),
    }


class Tell:
    """The listener's part. Whatever asks a server runs in a thread of its own, which never touches the store."""

    KEY = TELL_KEY

    def __init__(self, store: fr.Store, client: Any, settings: Settings, *, bot_id: str, send: Callable[..., Any] = post, pool: Any = None,
                 say: Callable[[str], None] = lambda line: print(line, flush=True)) -> None:
        self.db, self.client, self.settings, self.bot_id, self.send, self.say = store.db, client, settings, bot_id, send, say
        self.pool = pool or concurrent.futures.ThreadPoolExecutor(1)
        self.task: tuple[Callable[[Any], None], concurrent.futures.Future[Any]] | None = None
        self.items: dict[str, dict[str, Any]] = {}
        self.at = -1
        self.read = False  # whether the list was read since the start
        self.wait = 0  # until when the chat server is left alone after a failure
        self.told = ""
        fr.make_tables(self.db, """
            CREATE TABLE IF NOT EXISTS tells(id TEXT PRIMARY KEY, version INTEGER NOT NULL, sent INTEGER NOT NULL DEFAULT 0,
                state TEXT NOT NULL DEFAULT 'new', tries INTEGER NOT NULL DEFAULT 0, next INTEGER NOT NULL DEFAULT 0, at INTEGER NOT NULL);
        """)

    @property
    def busy(self) -> bool:
        return self.task is not None or bool(self._due(fr.now_ms()))

    def hear(self, content: Any) -> None:
        """The list as the bot has it now."""
        if not isinstance(content, dict) or not isinstance(content.get("items"), list):
            return
        at = content.get("at")
        if not isinstance(at, int) or at < self.at:  # An answer that was on its way when a newer list came.
            return
        self.at, self.items, now = at, {}, fr.now_ms()
        with self.db:
            for item in content["items"]:
                if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not ID_RE.fullmatch(item["id"]):
                    continue
                version = item.get("version")
                if not isinstance(version, int) or isinstance(version, bool) or not 0 < version < 1 << 31:
                    continue
                if version > self.items.get(item["id"], {"version": 0})["version"]:
                    self.items[item["id"]] = item
                self.db.execute("INSERT INTO tells(id,version,at) VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET version=excluded.version, state='new', tries=0, "
                                "next=0, at=excluded.at WHERE excluded.version>version", (item["id"], version, now))
            for row in self.db.execute("SELECT id FROM tells WHERE at<?", (now - KEEP,)).fetchall():
                if row["id"] not in self.items:
                    self.db.execute("DELETE FROM tells WHERE id=?", (row["id"],))

    def _due(self, now: int) -> list[sqlite3.Row]:
        rows = self.db.execute("SELECT * FROM tells WHERE sent<version AND next<=? ORDER BY next, at", (now,)).fetchall()
        return [row for row in rows if self.items.get(row["id"], {}).get("version") == row["version"]]

    def tick(self) -> None:
        now = fr.now_ms()
        if self.task and self.task[1].done():
            (then, done), self.task = self.task, None
            then(done)
        if self.task:
            return
        if now >= self.wait:
            if not self.read:
                self._begin(self._listed, self._get)
                return
            state = json.dumps({row["id"]: {"version": row["version"], "state": row["state"], "at": row["at"]}
                                for row in self.db.execute("SELECT * FROM tells WHERE state<>'new' ORDER BY id") if row["id"] in self.items})
            if state != self.told:
                self._begin(lambda done: self._noted(state, done), self._put, {"at": now, "items": json.loads(state)})
                return
        for row in self._due(now)[:1]:
            self._begin(lambda done: self._sent(row, done), self._send, dict(self.items[row["id"]]), row["id"], time.localtime().tm_hour)

    def _begin(self, then: Callable[[Any], None], work: Callable[..., Any], *args: Any) -> None:
        self.task = then, self.pool.submit(work, *args)

    def _path(self, key: str) -> str:
        return f"/_matrix/client/v3/user/{urllib.parse.quote(self.bot_id, safe='')}/account_data/{key}"

    def _get(self) -> Any:
        status, data = self.client.request("GET", self._path(TELL_KEY), timeout=10.0)
        if status == 404:
            return None
        if status >= 400:
            raise OSError(f"HTTP {status}")
        return json.loads(data)

    def _put(self, content: Mapping[str, Any]) -> None:
        status, _ = self.client.request("PUT", self._path(TOLD_KEY), data=json.dumps(content).encode(), content_type="application/json", timeout=10.0)
        if status >= 400:
            raise OSError(f"HTTP {status}")

    def _send(self, item: dict[str, Any], key: str, hour: int) -> bool:
        # One matter for each request: the hub makes a mere list of titles out of several.
        return arrived(self.send(self.settings, {"source": SOURCE, "ttl": OPEN, "items": [message(item, self.settings, hour)]}), key)

    def _why(self, error: BaseException) -> str:
        return str(error) if type(error) is OSError else type(error).__name__

    def _listed(self, done: concurrent.futures.Future[Any]) -> None:
        if error := done.exception():
            self.wait = fr.now_ms() + MINUTE
            self.say(f"tell: list not read: {self._why(error)}")
            return
        self.read = True
        self.hear(done.result())

    def _noted(self, state: str, done: concurrent.futures.Future[Any]) -> None:
        if error := done.exception():
            self.wait = fr.now_ms() + MINUTE
            self.say(f"tell: result not written: {self._why(error)}")
        else:
            self.told = state

    def _sent(self, row: sqlite3.Row, done: concurrent.futures.Future[bool]) -> None:
        error, now = done.exception(), fr.now_ms()
        good = not error and done.result()
        with self.db:
            if good:
                # A version that came meanwhile stays to be sent.
                self.db.execute("UPDATE tells SET sent=?, at=?, tries=0, state=CASE version WHEN ? THEN 'sent' ELSE state END WHERE id=?",
                                (row["version"], now, row["version"], row["id"]))
            else:
                pause = PAUSES[min(row["tries"], len(PAUSES) - 1)] * MINUTE
                self.db.execute("UPDATE tells SET state='failed', tries=tries+1, next=?, at=? WHERE id=? AND version=?",
                                (now + pause, now, row["id"], row["version"]))
        self.say(f"tell: {row['id']} version {row['version']}: {'sent' if good else 'failed, ' + (self._why(error) if error else 'the hub does not name it')}")
