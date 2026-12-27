"""Issues the chat bot promises to members, opened in the repository they belong to.

The bot can write to one repository only. For any other it sends a room event with the repository, title and
text. The listener opens the issue here with `gh` and answers with its number. A text is checked first, and
nothing is ever opened in another repository in place of the right one.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
import sqlite3
import subprocess
import urllib.parse
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import fish_replies as fr

DAY = 86_400_000
MAX_AGE = 7 * DAY
MAX_TITLE, MAX_BODY = 200, 12_000
PER_HOUR, PER_DAY = 10, 40
MAX_TRIES = 5

_REPO_RE = re.compile(r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+")
_CODE_RE = re.compile(r"(```.*?(?:```|\Z)|`[^`\n]*`)", re.DOTALL)
_MENTION_RE = re.compile(r"(?<![\w./])@(?=[A-Za-z0-9])")


class GhError(Exception):
    """GitHub gave no clear answer; it is asked again later."""


@dataclasses.dataclass(frozen=True)
class Settings:
    repos: frozenset[str]

    @classmethod
    def load(cls, raw: Mapping[str, Any] | None) -> Settings | None:
        if raw is None:
            return None
        repos = raw.get("repos")
        if set(raw) - {"repos"} or not isinstance(repos, list) or not repos or any(
                not isinstance(repo, str) or not _REPO_RE.fullmatch(repo) for repo in repos):
            raise ValueError("[issues] takes repos, a list of owner/name")
        return cls(frozenset(repos))


class GitHub:
    def __init__(self, run: Callable[..., Any] = subprocess.run) -> None:
        self._run = run

    def _call(self, *args: str, text: str | None = None) -> str:
        try:
            # From this folder, since the account in use can depend on the folder.
            done = self._run(["gh", *args], input=text if text is not None else "", capture_output=True, text=True, timeout=30,
                             cwd=Path(__file__).resolve().parent)
        except (OSError, subprocess.SubprocessError) as error:
            raise GhError(type(error).__name__) from None
        if done.returncode:
            raise GhError((done.stderr or "failed").strip()[-200:])
        return done.stdout

    def find(self, repo: str, mark: str) -> int:
        """The newest issue holding this mark, or 0. Read from the list, since the search lags behind."""
        try:
            found = json.loads(self._call("api", f"repos/{repo}/issues?state=all&sort=created&direction=desc&per_page=100"))
            return next((int(item["number"]) for item in found if mark in (item.get("body") or "")), 0)
        except (ValueError, TypeError, KeyError, AttributeError):
            raise GhError("unreadable answer") from None

    def open(self, repo: str, title: str, body: str) -> int:
        answer = self._call("issue", "create", "-R", repo, f"--title={title}", "--body-file", "-", text=body)
        found = re.search(r"/issues/(\d+)\s*$", answer.strip())
        if not found:
            raise GhError("unreadable answer")
        return int(found[1])


def plain_mentions(text: str) -> str:
    """The text without the @ that would call a stranger of that name on GitHub. Code is left as it is."""
    return "".join(part if at % 2 else _MENTION_RE.sub("", part) for at, part in enumerate(_CODE_RE.split(text)))


def make_tables(db: sqlite3.Connection) -> None:
    fr.make_tables(db, """
        CREATE TABLE IF NOT EXISTS issues(
            id INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL, repo TEXT NOT NULL, room_id TEXT NOT NULL,
            title TEXT NOT NULL, body TEXT NOT NULL, asked INTEGER NOT NULL, state TEXT NOT NULL,
            number INTEGER NOT NULL DEFAULT 0, why TEXT NOT NULL DEFAULT '', tries INTEGER NOT NULL DEFAULT 0,
            opened INTEGER NOT NULL DEFAULT 0, next INTEGER NOT NULL DEFAULT 0, told INTEGER NOT NULL DEFAULT 0,
            UNIQUE(event_id, repo));
    """)


class Issues:
    """The listener's part."""

    def __init__(self, store: fr.Store, settings: Settings, client: Any, *, bot_id: str, github: Any = None,
                 excluded: re.Pattern[str] | None = None, name: Callable[[str, str], str] | None = None,
                 say: Callable[[str], None] = lambda line: print(line, flush=True)) -> None:
        self.db, self.settings, self.client, self.bot_id = store.db, settings, client, bot_id
        self.github, self.excluded, self.say = github or GitHub(), excluded, say
        self.name = name or self._name
        make_tables(self.db)

    def hear(self, room_id: str, event: Mapping[str, Any]) -> None:
        content, sent = event.get("content"), event.get("origin_server_ts")
        if event.get("sender") != self.bot_id or not isinstance(content, dict) or not isinstance(sent, int):
            return
        event_id, repo, title, body = (content.get(key) for key in ("event_id", "repo", "title", "body"))
        if (not all(isinstance(value, str) for value in (event_id, repo, title, body)) or not fr.EVENT_ID_RE.fullmatch(event_id)
                or not _REPO_RE.fullmatch(repo) or fr.now_ms() - sent > MAX_AGE):
            return
        title = fr.clean_line(title, MAX_TITLE + 1)
        body = "\n".join(fr.clean_text(line, MAX_BODY) if line.strip() else "" for line in body[:MAX_BODY + 1].splitlines())
        with self.db:
            # A refused text may come again in better words. One that is taken only has its answer repeated.
            self.db.execute("INSERT INTO issues(event_id,repo,room_id,title,body,asked,state) VALUES(?,?,?,?,?,?,'new') "
                            "ON CONFLICT(event_id,repo) DO UPDATE SET told=0, "
                            "title=CASE state WHEN 'refused' THEN excluded.title ELSE title END, "
                            "body=CASE state WHEN 'refused' THEN excluded.body ELSE body END, "
                            "state=CASE state WHEN 'refused' THEN 'new' ELSE state END",
                            (event_id, repo, room_id, title, body, fr.now_ms()))

    def tick(self) -> None:
        for row in self.db.execute("SELECT * FROM issues WHERE state IN ('new','opening') AND next<=? ORDER BY id LIMIT 3",
                                   (fr.now_ms(),)).fetchall():
            self._open(row)
        for row in self.db.execute("SELECT * FROM issues WHERE told=0 AND state IN ('opened','refused','failed') ORDER BY id").fetchall():
            if not self._tell(row):
                return

    def _open(self, row: sqlite3.Row) -> None:
        mark = "<!-- from-chat " + hashlib.sha256(f"{row['event_id']}\0{row['repo']}".encode()).hexdigest()[:20] + " -->"
        if row["state"] == "new":
            why = self._refusal(row)
            if why:
                self._set(row, state="refused", why=why, told=0)
                return
            # Written down first: after a stop in the middle, the mark shows whether the issue exists.
            self._set(row, state="opening")
        try:
            number = self.github.find(row["repo"], mark) if row["state"] == "opening" else 0
            number = number or self.github.open(row["repo"], plain_mentions(row["title"]), f"{plain_mentions(row['body'])}\n\n{mark}\n")
        except GhError as error:
            tries = row["tries"] + 1
            self.say(f"issue for {row['repo']} not opened: {error}")
            self._set(row, tries=tries, next=fr.now_ms() + 20_000 * 3 ** tries,
                      **({"state": "failed", "why": "GitHub did not take it"} if tries >= MAX_TRIES else {}))
            return
        self._set(row, state="opened", number=number, opened=fr.now_ms(), why="", told=0)
        self.say(f"opened {row['repo']}#{number}")

    def _refusal(self, row: sqlite3.Row) -> str:
        text = f"{row['title']}\n{row['body']}"
        if row["repo"] not in self.settings.repos:
            return "this repository is not on the list"
        if not row["title"].strip() or not row["body"].strip():
            return "a title and a text are needed"
        if len(row["title"]) > MAX_TITLE or len(row["body"]) > MAX_BODY:
            return "the text is too long"
        found = fr.private_text(text)
        if found:
            return f"the text holds {found}"
        if self.excluded and self.excluded.search(text):
            return "the text names a project that is kept apart"
        try:
            name = self.name(row["room_id"], row["event_id"])
        except (OSError, ValueError, GhError):
            name = ""
        if len(name) > 1 and re.search(rf"(?<!\w){re.escape(name)}(?!\w)" if name.isascii() else re.escape(name), text, re.IGNORECASE):
            return "the text names the member; write 'a member'"
        now = fr.now_ms()
        for span, limit in ((3_600_000, PER_HOUR), (DAY, PER_DAY)):
            if self.db.execute("SELECT count(*) FROM issues WHERE opened>?", (now - span,)).fetchone()[0] >= limit:
                return "too many issues were opened just now; send it again later"
        return ""

    def _set(self, row: sqlite3.Row, **values: Any) -> None:
        with self.db:
            self.db.execute(f"UPDATE issues SET {', '.join(f'{key}=?' for key in values)} WHERE id=?", (*values.values(), row["id"]))

    def _get(self, path: str) -> dict[str, Any]:
        try:
            status, raw = self.client.request("GET", path, timeout=5.0)
            found = json.loads(raw) if status < 400 else {}
        except Exception as error:  # http.client raises its own family
            raise GhError(type(error).__name__) from None
        return found if isinstance(found, dict) else {}

    def _name(self, room_id: str, event_id: str) -> str:
        """The display name of who wrote the message."""
        room = f"/_matrix/client/v3/rooms/{urllib.parse.quote(room_id, safe='')}"
        said = self._get(f"{room}/event/{urllib.parse.quote(event_id, safe='')}")
        content = said.get("content") if isinstance(said.get("content"), dict) else {}
        profile = content.get("com.beeper.per_message_profile")
        if isinstance(profile, dict) and profile.get("displayname"):
            return fr.clean_line(str(profile["displayname"]))
        if not isinstance(said.get("sender"), str):
            return ""
        return fr.clean_line(str(self._get(f"{room}/state/m.room.member/{urllib.parse.quote(said['sender'], safe='')}").get("displayname") or ""))

    def _tell(self, row: sqlite3.Row) -> bool:
        content = {"event_id": row["event_id"], "repo": row["repo"], "state": row["state"], "at": fr.now_ms()}
        if row["number"]:
            content |= {"number": row["number"], "url": f"https://github.com/{row['repo']}/issues/{row['number']}"}
        if row["why"]:
            content["why"] = row["why"]
        path = f"/_matrix/client/v3/rooms/{urllib.parse.quote(row['room_id'], safe='')}/send/{fr.ISSUE_STATE_TYPE}/{uuid.uuid4().hex}"
        try:
            status, _ = self.client.request("PUT", path, data=json.dumps(content).encode(), content_type="application/json", timeout=5.0)
        except Exception as error:
            self.say(f"issue state not sent: {type(error).__name__}")
            return False
        if status >= 400:
            self.say(f"issue state not sent: HTTP {status}")
            return False
        self._set(row, told=1)
        return True
