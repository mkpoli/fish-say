"""Issues the chat bot promises to members, opened in the repository they belong to.

The bot can write to one repository only. For any other it sends a room event with the repository, title and
text. The listener opens the issue here with `gh` and answers with its number. For `owner/name#number` it writes
a comment on that issue and answers with its link. A text is checked first, and
nothing is ever opened in another repository in place of the right one.
"""

from __future__ import annotations

import concurrent.futures
import dataclasses
import datetime
import hashlib
import json
import re
import sqlite3
import subprocess
import unicodedata
import urllib.parse
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import fish_replies as fr

DAY = 86_400_000
MAX_AGE = 7 * DAY
MAX_TITLE, MAX_BODY = 200, 12_000
HOUR = 3_600_000
PER_HOUR, PER_DAY = 30, 100
MEMBER_HOUR, MEMBER_DAY = 10, 40  # of that room, so that one member cannot fill it for all
TELL_AT = 80
MAX_TRIES = 5
FULL = "many issues were opened just now; this one is opened by itself as soon as there is room"

_REPO_RE = re.compile(r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+")
# A repository for a new issue, or an issue for a comment.
_PLACE_RE = re.compile(rf"{_REPO_RE.pattern}(?:#[1-9][0-9]{{0,6}})?")
_CODE_RE = re.compile(r"((?:^|(?<=\n))```[^`\n]*\n.*?(?:\n```|\Z)|(?<![\\`])`[^`\n]+`(?!`))", re.DOTALL)
_COMMENT_RE = re.compile(r"<!--.*?(?:-->|\Z)", re.DOTALL)
_AT_RE = re.compile(r"&(?:#0*64|#[xX]0*40|commat);?")
# A name of one character is also an everyday word, so it counts only where it stands for a person.
_PERSON = r"\s?(?:老師|老师|先生|さん|氏|님|(?:asked|reported|said|wrote|wants|found|noticed)\b|說|说|提[出到議议]|報告|报告|反映)"
_BY = r"(?:(?<![A-Za-z])(?:by|from|for|member|user|thanks to)\s|[由應应]\s?|[來来]自\s?|成員\s?|成员\s?|群友\s?)"
_MENTION_RE = re.compile(r"(?<![\w./])@(?=[A-Za-z0-9])")


class Refused(Exception):
    """Why a text is not published."""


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

    def find(self, repo: str, mark: str, since: int) -> int:
        """The issue or comment holding this mark, or 0. Read from the list, since the search lags behind."""
        day = datetime.datetime.fromtimestamp(since / 1000 - 3600, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        repo, _, on = repo.partition("#")
        path, key = (f"issues/{on}/comments?", "id") if on else ("issues?state=all&", "number")
        try:
            pages = json.loads(self._call("api", "--paginate", "--slurp", f"repos/{repo}/{path}since={day}&per_page=100"))
            return next((int(item[key]) for page in pages for item in page if mark in (item.get("body") or "")), 0)
        except (ValueError, TypeError, KeyError, AttributeError):
            raise GhError("unreadable answer") from None

    def comment(self, place: str, body: str) -> int:
        """Write a comment on an issue and give its ID."""
        repo, _, on = place.partition("#")
        try:
            issue = json.loads(self._call("api", f"repos/{repo}/issues/{on}"))
        except GhError as error:
            if "HTTP 404" in str(error) or "HTTP 410" in str(error):
                raise Refused(f"there is no issue {place}") from None
            raise
        except ValueError:
            raise GhError("unreadable answer") from None
        if not isinstance(issue, dict) or "pull_request" in issue or issue.get("locked") or issue.get("state") == "closed":
            raise Refused(f"{place} is closed, locked or a pull request")
        # GitHub answers for an issue that was moved with the one in its new repository, which may not be on the list.
        if str(issue.get("html_url")).casefold() != f"https://github.com/{repo}/issues/{on}".casefold():
            raise Refused(f"{place} was moved to another repository")
        try:
            return int(json.loads(self._call("api", "--method", "POST", f"repos/{repo}/issues/{on}/comments", "--input", "-",
                                             text=json.dumps({"body": body})))["id"])
        except (ValueError, TypeError, KeyError):
            raise GhError("unreadable answer") from None

    def open(self, repo: str, title: str, body: str) -> int:
        answer = self._call("issue", "create", "-R", repo, f"--title={title}", "--body-file", "-", text=body)
        found = re.search(r"/issues/(\d+)\s*$", answer.strip())
        if not found:
            raise GhError("unreadable answer")
        return int(found[1])


def plain_mentions(text: str) -> str:
    """The text without the @ that would call a stranger of that name on GitHub. Code is left as it is."""
    text = _AT_RE.sub("@", text)
    return "".join(part if at % 2 else _MENTION_RE.sub("", part) for at, part in enumerate(_CODE_RE.split(text)))


def names(name: str, text: str) -> bool:
    """Whether a text names this person, however it is written."""
    for wanted in dict.fromkeys(unicodedata.normalize("NFKC", part).strip() for part in (name, re.sub(r"\s*[(\[（【].*$", "", name))):
        if not wanted:
            continue
        found = re.escape(wanted)
        if len(wanted) == 1:
            found = rf"@{found}|{found}{_PERSON}|{_BY}[\"'「]?{found}(?!\w)"
        else:
            # Letters of the same script right before or after make it another word; Chinese has no such border.
            found = (r"(?<![A-Za-z0-9])" if wanted[0].isascii() else "") + found + (r"(?![A-Za-z0-9])" if wanted[-1].isascii() else "")
        if any(re.search(found, read, re.IGNORECASE) for read in fr.readings(text)):
            return True
    return False


def ask_server(client: Any, path: str) -> dict[str, Any] | None:
    """What the chat server says, or None when it knows no such thing."""
    try:
        status, raw = client.request("GET", path, timeout=10.0)
        found = json.loads(raw) if status < 400 else {}
    except Exception as error:  # http.client raises its own family
        raise GhError(f"chat server: {type(error).__name__}") from None
    if status in (403, 404):
        return None
    if status >= 400 or not isinstance(found, dict):
        raise GhError(f"chat server: HTTP {status}")
    return found


def said_in(client: Any, room_id: str, event_id: str) -> dict[str, Any]:
    """The message itself, which must stand in this room."""
    said = ask_server(client, f"/_matrix/client/v3/rooms/{urllib.parse.quote(room_id, safe='')}/event/{urllib.parse.quote(event_id, safe='')}")
    if said is None or not isinstance(said.get("sender"), str):
        raise Refused("the member's message is not in this room")
    return said


def writer_of(said: Mapping[str, Any]) -> str:
    """The account that wrote the message. A bridge that posts for many people under one account gives each an ID.
    A display name alone is not used, since its owner can change it."""
    content = said.get("content") if isinstance(said.get("content"), dict) else {}
    profile = content.get("com.beeper.per_message_profile")
    person = profile.get("id") if isinstance(profile, dict) else ""
    if not isinstance(person, str) or not person:
        return said["sender"]
    return f"{said['sender']} {person if len(person) <= 200 else hashlib.sha256(person.encode(errors='replace')).hexdigest()}"


def make_tables(db: sqlite3.Connection) -> None:
    fr.make_tables(db, """
        CREATE TABLE IF NOT EXISTS issues(
            id INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL, repo TEXT NOT NULL, room_id TEXT NOT NULL,
            title TEXT NOT NULL, body TEXT NOT NULL, mark TEXT NOT NULL, asked INTEGER NOT NULL, state TEXT NOT NULL,
            number INTEGER NOT NULL DEFAULT 0, why TEXT NOT NULL DEFAULT '', tries INTEGER NOT NULL DEFAULT 0,
            opened INTEGER NOT NULL DEFAULT 0, next INTEGER NOT NULL DEFAULT 0, told INTEGER NOT NULL DEFAULT 0,
            tell INTEGER NOT NULL DEFAULT 0,
            UNIQUE(event_id, repo));
        CREATE TABLE IF NOT EXISTS issue_writers(issue INTEGER PRIMARY KEY, person TEXT NOT NULL);
        -- When the member and when the coordinator (`who`) was last told of a limit. `person` is empty for one that holds all.
        CREATE TABLE IF NOT EXISTS issue_limits(who TEXT NOT NULL, person TEXT NOT NULL, kind TEXT NOT NULL, told INTEGER NOT NULL,
            PRIMARY KEY(who, person, kind));
    """)


class Issues:
    """The listener's part."""

    def __init__(self, store: fr.Store, settings: Settings, client: Any, *, bot_id: str, github: Any = None,
                 excluded: re.Pattern[str] | None = None, name: Callable[[str, str], str] | None = None,
                 writer: Callable[[str, str], str] | None = None, pool: Any = None,
                 say: Callable[[str], None] = lambda line: print(line, flush=True)) -> None:
        self.store, self.db, self.settings, self.client, self.bot_id = store, store.db, settings, client, bot_id
        self.github, self.excluded, self.say = github or GitHub(), excluded, say
        self.name = name or self._name
        self.writer = writer or (lambda room_id, event_id: writer_of(said_in(client, room_id, event_id)))
        # GitHub can take half a minute, and the listener must hear replies and votes meanwhile.
        self.pool = pool or concurrent.futures.ThreadPoolExecutor(1)
        self.job: tuple[int, concurrent.futures.Future[Any]] | None = None
        self.looking = False  # whether the job only asks who wrote the message
        make_tables(self.db)
        with self.db:
            # The limits may be others than when these were told to wait, so their time is worked out again.
            self.db.execute("UPDATE issues SET next=0 WHERE state='late' AND tries=0")

    def hear(self, room_id: str, event: Mapping[str, Any]) -> None:
        content, sent = event.get("content"), event.get("origin_server_ts")
        if event.get("sender") != self.bot_id or not isinstance(content, dict) or not isinstance(sent, int):
            return
        event_id, repo, title, body = (content.get(key) for key in ("event_id", "repo", "title", "body"))
        if (not all(isinstance(value, str) for value in (event_id, repo, title, body)) or not fr.EVENT_ID_RE.fullmatch(event_id)
                or not _PLACE_RE.fullmatch(repo) or fr.now_ms() - sent > MAX_AGE):
            return
        title = fr.clean_line(title, MAX_TITLE + 1)
        body = "\n".join(fr.clean_text(line, MAX_BODY) if line.strip() else "" for line in _COMMENT_RE.sub("", body[:MAX_BODY + 1]).splitlines())
        with self.db:
            # A refused text may come again in better words. One that is taken only has its answer repeated.
            self.db.execute("INSERT INTO issues(event_id,repo,room_id,title,body,mark,asked,state) VALUES(?,?,?,?,?,?,?,'new') "
                            "ON CONFLICT(event_id,repo) DO UPDATE SET told=0, "
                            "title=CASE state WHEN 'refused' THEN excluded.title ELSE title END, "
                            "body=CASE state WHEN 'refused' THEN excluded.body ELSE body END, "
                            "tries=CASE state WHEN 'refused' THEN min(tries,1) ELSE tries END, "
                            "state=CASE state WHEN 'refused' THEN 'new' ELSE state END",
                            (event_id, repo, room_id, title, body, uuid.uuid4().hex, fr.now_ms()))

    @property
    def busy(self) -> bool:
        return self.job is not None

    def tick(self) -> None:
        if self.job and self.job[1].done():
            number, done = self.job
            self.job = None
            (self._know if self.looking else self._finish)(number, done)
        if not self.job:
            # Who waited for room goes first, in the order of asking.
            row = self.db.execute("SELECT * FROM issues WHERE state IN ('new','opening','late') AND next<=? "
                                  "ORDER BY NOT (state='late' AND tries=0), CASE tries WHEN 0 THEN 0 ELSE next END, id LIMIT 1",
                                  (fr.now_ms(),)).fetchone()
            if row:
                self._begin(row)
        row = self.db.execute("SELECT * FROM issues WHERE told=0 AND state IN ('opened','refused','failed','late') AND tell<=? ORDER BY tell, id LIMIT 1",
                              (fr.now_ms(),)).fetchone()
        if row:
            self._tell(row)

    def finish(self) -> None:
        """For a single pass: wait for the issues under way and send their answers."""
        while self.job and concurrent.futures.wait([self.job[1]], timeout=90).done:
            self.tick()

    def _begin(self, row: sqlite3.Row) -> None:
        why = self._refusal(row)
        if why:
            self._set(row, state="refused", why=why, told=0, next=0)
            return
        person = self.db.execute("SELECT person FROM issue_writers WHERE issue=?", (row["id"],)).fetchone()
        if person is None and not row["tries"]:
            self.looking = True
            self.job = row["id"], self.pool.submit(self.writer, row["room_id"], row["event_id"])
            return
        if person and row["state"] == "new" and self.db.execute(
                "SELECT count(*) FROM issues i JOIN issue_writers w ON w.issue=i.id WHERE i.state='late' AND i.tries=0 AND w.person=?",
                (person[0],)).fetchone()[0] >= MEMBER_DAY:
            self._set(row, state="refused", why="too many issues of this member are waiting; send it again tomorrow", told=0, next=0)
            return
        room, kind = self._room_at(row, person[0] if person else "")
        if room:
            if row["state"] == "new":
                self._limited(person[0] if person else "", kind, room)
            # Said once; it is opened by itself when there is room.
            self._set(row, state="late", why=FULL, next=room, told=row["told"] if row["state"] == "late" else 0)
            return
        # Written down before anything is sent: after a stop in the middle, the mark shows whether the issue exists.
        self._set(row, state="opening", tries=row["tries"] + 1)
        self.looking = False
        self.job = row["id"], self.pool.submit(self._work, dict(row), f"<!-- from-chat {row['mark']} -->")

    def _work(self, row: Mapping[str, Any], mark: str) -> int:
        """In the other thread: no access to the store. The number of the issue, or 0 when it is given up."""
        if row["tries"]:
            number = self.github.find(row["repo"], mark, row["asked"])
            if number or row["tries"] >= MAX_TRIES:
                return number
        named = self.name(row["room_id"], row["event_id"])
        if names(named, f"{row['title']}\n{row['body']}"):
            raise Refused("the text names the member; write 'a member'")
        body = f"{plain_mentions(row['body'])}\n\n{mark}\n"
        return self.github.comment(row["repo"], body) if "#" in row["repo"] else self.github.open(row["repo"], plain_mentions(row["title"]), body)

    def _know(self, number: int, done: concurrent.futures.Future[str]) -> None:
        """Keep who wrote the message; the issue itself is begun after that."""
        row = self.db.execute("SELECT * FROM issues WHERE id=?", (number,)).fetchone()
        try:
            person = done.result()
        except Refused as error:
            self._set(row, state="refused", why=str(error), told=0, next=0)
        except Exception as error:
            self.say(f"issue for {row['repo']} waits: {error if isinstance(error, GhError) else type(error).__name__}")
            self._set(row, next=fr.now_ms() + 60_000)
        else:
            with self.db:
                self.db.execute("INSERT OR REPLACE INTO issue_writers VALUES(?,?)", (number, person))

    def _finish(self, number: int, done: concurrent.futures.Future[int]) -> None:
        row = self.db.execute("SELECT * FROM issues WHERE id=?", (number,)).fetchone()
        try:
            opened = done.result()
        except Refused as error:
            self._set(row, state="refused", why=str(error), told=0, next=0)
        except Exception as error:  # Whatever happened there, the listener goes on and looks again later.
            self.say(f"issue for {row['repo']} not opened: {error if isinstance(error, GhError) else type(error).__name__}")
            late = {"state": "late", "why": "GitHub cannot be asked now; it is tried again every hour", "told": row["told"] if row["tries"] > MAX_TRIES else 0}
            self._set(row, next=fr.now_ms() + min(HOUR, 10_000 * 3 ** min(row["tries"], 9)), **(late if row["tries"] >= MAX_TRIES else {}))
        else:
            if opened:
                self._set(row, state="opened", number=opened, opened=fr.now_ms(), why="", told=0, next=0)
                self.say(f"commented on {row['repo']}" if "#" in row["repo"] else f"opened {row['repo']}#{opened}")
                self._count()
            else:
                self._set(row, state="failed", why="GitHub did not take it", told=0, next=0)

    def _count(self) -> None:
        """Tell the coordinator once a day when most of the day's room is used."""
        now = fr.now_ms()
        used = self.db.execute("SELECT count(*) FROM issues WHERE opened>?", (now - DAY,)).fetchone()[0]
        if used >= TELL_AT and now - int(self.store.setting("issues_told") or 0) >= DAY:
            self.store.set(issues_told=str(now))
            self.store.tell_coordinator("issues", f"{used} of {PER_DAY} issues and comments for members were written on GitHub in the last 24 hours. "
                                                  "Beyond that they wait until there is room.")

    def _refusal(self, row: sqlite3.Row) -> str:
        text = f"{row['title']}\n{row['body']}"
        if row["repo"].partition("#")[0] not in self.settings.repos:
            return "this repository is not on the list"
        if not row["title"].strip() or not row["body"].strip():
            return "a title and a text are needed"
        if len(row["title"]) > MAX_TITLE or len(row["body"]) > MAX_BODY:
            return "the text is too long"
        found = fr.private_text(text)
        if found:
            return f"the text holds {found}"
        if self.excluded and any(self.excluded.search(read) for read in fr.readings(text)):
            return "the text names a project that is kept apart"
        if not row["tries"] and row["state"] == "new" and self.db.execute(
                "SELECT count(*) FROM issues WHERE state='late' AND tries=0").fetchone()[0] >= PER_DAY:
            return "too many issues are waiting; send it again tomorrow"
        return ""

    def _room_at(self, row: sqlite3.Row, person: str) -> tuple[int, str]:
        """When the next issue may be opened for this member and which limit holds it, or 0 for now."""
        if row["tries"]:
            return 0, ""
        now, found = fr.now_ms(), (0, "")
        for kind, span, limit, whose in (("hour", HOUR, PER_HOUR, ""), ("day", DAY, PER_DAY, ""),
                                         ("member-hour", HOUR, MEMBER_HOUR, person), ("member-day", DAY, MEMBER_DAY, person)):
            if kind.startswith("member") and not whose:
                continue
            last = self.db.execute("SELECT opened FROM issues i LEFT JOIN issue_writers w ON w.issue=i.id WHERE opened>? AND (?='' OR w.person=?) "
                                   "ORDER BY opened DESC LIMIT 1 OFFSET ?", (now - span, whose, whose, limit - 1)).fetchone()
            if last:
                found = max(found, (last[0] + span, kind))
        return found

    def _news(self, who: str, person: str, kind: str) -> bool:
        """Whether the member or the coordinator has not heard of this limit within its hour or day. Room comes back piece by
        piece, so the end of a limit is no measure."""
        last = self.db.execute("SELECT told FROM issue_limits WHERE who=? AND person=? AND kind=?", (who, person, kind)).fetchone()
        return last is None or fr.now_ms() - last[0] >= (HOUR if kind.endswith("hour") else DAY)

    def _heard(self, who: str, person: str, kind: str) -> None:
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO issue_limits VALUES(?,?,?,?)", (who, person, kind, fr.now_ms()))

    def _limited(self, person: str, kind: str, until: int) -> None:
        """Tell the coordinator of a limit, without the member's account."""
        whose = person if kind.startswith("member") else ""
        if self._news("coordinator", whose, kind):
            limit = {"hour": f"{PER_HOUR} an hour", "day": f"{PER_DAY} a day", "member-hour": f"{MEMBER_HOUR} an hour for one member",
                     "member-day": f"{MEMBER_DAY} a day for one member"}[kind]
            at = datetime.datetime.fromtimestamp(until / 1000).strftime("%m-%d %H:%M")
            self.store.tell_coordinator(f"limit-{kind}", f"The limit of {limit} for issues and comments on GitHub is reached. Further ones wait "
                                                         f"and are written by themselves from {at} on.")
            # Afterwards, so that a stop in between repeats the line and does not lose it.
            self._heard("coordinator", whose, kind)

    def _set(self, row: sqlite3.Row, **values: Any) -> None:
        with self.db:
            self.db.execute(f"UPDATE issues SET {', '.join(f'{key}=?' for key in values)} WHERE id=?", (*values.values(), row["id"]))

    def _name(self, room_id: str, event_id: str) -> str:
        """The display name of who wrote the message."""
        said = said_in(self.client, room_id, event_id)
        room = f"/_matrix/client/v3/rooms/{urllib.parse.quote(room_id, safe='')}"
        content = said.get("content") if isinstance(said.get("content"), dict) else {}
        profile = content.get("com.beeper.per_message_profile")
        if isinstance(profile, dict) and profile.get("displayname"):
            return fr.clean_line(str(profile["displayname"]))
        member = ask_server(self.client, f"{room}/state/m.room.member/{urllib.parse.quote(said['sender'], safe='')}") or {}
        return fr.clean_line(str(member.get("displayname") or said["sender"][1:].split(":")[0]))

    def _tell(self, row: sqlite3.Row) -> None:
        content = {"event_id": row["event_id"], "repo": row["repo"], "state": "failed" if row["state"] == "late" else row["state"], "at": fr.now_ms()}
        if row["number"]:
            repo, _, on = row["repo"].partition("#")
            content |= {"number": int(on), "url": f"https://github.com/{repo}/issues/{on}#issuecomment-{row['number']}"} if on else {
                "number": row["number"], "url": f"https://github.com/{repo}/issues/{row['number']}"}
        if row["why"]:
            content["why"] = row["why"]
        kind = ""
        if row["state"] == "late" and not row["tries"]:
            person = self.db.execute("SELECT person FROM issue_writers WHERE issue=?", (row["id"],)).fetchone()
            who = person[0] if person else ""
            until, kind = self._room_at(row, who)
            # `first` marks the one answer in which the member reads of the limit.
            content |= {"waits": True, "until": until or fr.now_ms(), "limit": kind, "first": bool(kind) and self._news("member", who, kind)}
        path = f"/_matrix/client/v3/rooms/{urllib.parse.quote(row['room_id'], safe='')}/send/{fr.ISSUE_STATE_TYPE}/{uuid.uuid4().hex}"
        try:
            status, _ = self.client.request("PUT", path, data=json.dumps(content).encode(), content_type="application/json", timeout=3.0)
            trouble = f"HTTP {status}" if status >= 400 else ""
        except Exception as error:
            trouble = type(error).__name__
        if trouble:
            # Behind the others, so that one closed room does not keep their answers.
            self.say(f"issue state not sent: {trouble}")
            self._set(row, tell=fr.now_ms() + 60_000)
            return
        self._set(row, told=1)
        if kind and content["first"]:
            self._heard("member", who, kind)
