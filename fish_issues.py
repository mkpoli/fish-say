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
import itertools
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
MINUTE = 60_000
# A request that waits longer than this is mentioned to the room.
QUIET = 10 * MINUTE
# One message of a member leads to a few requests at most. So many are a program that goes round in a circle.
LOOP = 20
MAX_TRIES = 5
FULL = "GitHub takes nothing more just now; this one is written by itself as soon as it does"

_REPO_RE = re.compile(r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+")
# A repository for a new issue, or an issue for a comment.
_PLACE_RE = re.compile(rf"{_REPO_RE.pattern}(?:#[1-9][0-9]{{0,6}})?")
_CODE_RE = re.compile(r"((?:^|(?<=\n))```[^`\n]*\n.*?(?:\n```|\Z)|(?<![\\`])`[^`\n]+`(?!`))", re.DOTALL)
# How GitHub words a refusal that ends by itself.
_LIMIT_RE = re.compile(r"rate limit|HTTP 429|submitted too quickly|abuse detection", re.IGNORECASE)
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


class ChatDown(GhError):
    """The chat server gave no answer, so nothing was sent to GitHub."""


class Limited(GhError):
    """GitHub takes no more for now and has written nothing. `wait` is its own time in seconds, or 0 when it names none."""

    def __init__(self, wait: int = 0) -> None:
        super().__init__("GitHub takes nothing more just now")
        self.wait = wait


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

    def _api(self, path: str, content: Mapping[str, Any] | None = None, method: str = "POST") -> Any:
        """Read something, or write `content`. The headers are read as well, since a refusal names its end there."""
        try:
            # From this folder, since the account in use can depend on the folder.
            done = self._run(["gh", "api", "--include", path, *(["--method", method, "--input", "-"] if content is not None else [])],
                             input=json.dumps(content) if content is not None else "", capture_output=True, text=True, timeout=30, cwd=Path(__file__).resolve().parent)
        except (OSError, subprocess.SubprocessError) as error:
            raise GhError(type(error).__name__) from None
        head, _, body = (done.stdout or "").replace("\r\n", "\n").partition("\n\n")
        if done.returncode:
            said = dict(re.findall(r"(?m)^([\w-]+):[ \t]*(\d+)[ \t]*$", head.lower()))
            used_up = said.get("x-ratelimit-remaining") == "0"
            if (re.match(r"HTTP/\S+ (?:403|429)\b", head) and ("retry-after" in said or used_up or _LIMIT_RE.search(body))
                    or _LIMIT_RE.search(done.stderr or "")):
                until = int(said.get("x-ratelimit-reset", 0)) - fr.now_ms() // 1000 if used_up else 0
                raise Limited(int(said.get("retry-after") or max(until, 0)))
            raise GhError((done.stderr or "failed").strip()[-200:])
        try:
            return json.loads(body)
        except ValueError:
            raise GhError("unreadable answer") from None

    def _post(self, path: str, content: Mapping[str, str], key: str) -> int:
        """Write something and give its number."""
        try:
            return int(self._api(path, content)[key])
        except (ValueError, TypeError, KeyError):
            raise GhError("unreadable answer") from None

    def find(self, repo: str, mark: str, since: int) -> int:
        """The issue or comment holding this mark, or 0. Read from the list, since the search lags behind."""
        day = datetime.datetime.fromtimestamp(since / 1000 - 3600, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        repo, _, on = repo.partition("#")
        path, key = (f"issues/{on}/comments?", "id") if on else ("issues?state=all&", "number")
        try:
            for page in itertools.count(1):
                items = self._api(f"repos/{repo}/{path}since={day}&per_page=100&page={page}")
                number = next((int(item[key]) for item in items if mark in (item.get("body") or "")), 0)
                if number or len(items) < 100:
                    return number
        except (ValueError, TypeError, KeyError, AttributeError):
            raise GhError("unreadable answer") from None

    def comment(self, place: str, body: str) -> int:
        """Write a comment on an issue or a pull request, open or closed, and give its ID."""
        repo, _, on = place.partition("#")
        try:
            issue = self._api(f"repos/{repo}/issues/{on}")
        except GhError as error:
            if "HTTP 404" in str(error) or "HTTP 410" in str(error):
                raise Refused(f"there is no issue {place}") from None
            raise
        if not isinstance(issue, dict) or issue.get("locked"):
            raise Refused(f"{place} is locked")
        # GitHub answers for an issue that was moved with the one in its new repository, which may not be on the list.
        if str(issue.get("html_url")).casefold() != f"https://github.com/{repo}/{'pull' if 'pull_request' in issue else 'issues'}/{on}".casefold():
            raise Refused(f"{place} was moved to another repository")
        return self._post(f"repos/{repo}/issues/{on}/comments", {"body": body}, "id")

    def open(self, repo: str, title: str, body: str) -> int:
        return self._post(f"repos/{repo}/issues", {"title": title, "body": body}, "number")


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
        raise ChatDown(f"chat server: {type(error).__name__}") from None
    if status in (403, 404):
        return None
    if status >= 400 or not isinstance(found, dict):
        raise ChatDown(f"chat server: HTTP {status}")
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
    """)


class Issues:
    """The listener's part."""

    def __init__(self, store: fr.Store, settings: Settings, client: Any, *, bot_id: str, github: Any = None,
                 excluded: re.Pattern[str] | None = None, name: Callable[[str, str], str] | None = None,
                 pool: Any = None,
                 say: Callable[[str], None] = lambda line: print(line, flush=True)) -> None:
        self.store, self.db, self.settings, self.client, self.bot_id = store, store.db, settings, client, bot_id
        self.github, self.excluded, self.say = github or GitHub(), excluded, say
        self.name = name or self._name
        # GitHub can take half a minute, and the listener must hear replies and votes meanwhile.
        self.pool = pool or concurrent.futures.ThreadPoolExecutor(1)
        self.job: tuple[int, concurrent.futures.Future[Any]] | None = None
        # GitHub takes nothing before this, and how often in a row it said so. Both outlast a restart.
        self.closed_until, self.closed_times = (int(store.setting(name) or 0) for name in ("github_closed_until", "github_closed_times"))
        make_tables(self.db)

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
            self._finish(number, done)
            self.job = None  # Only now, so that a result the store did not take is taken in the next round.
        if fr.now_ms() < self.closed_until:
            with self.db:
                self.db.execute("UPDATE issues SET state='late', why=?, told=0, tell=0 WHERE state='new' AND asked<=?", (FULL, fr.now_ms() - QUIET))
        elif not self.job:
            # What waited goes first, in the order of asking.
            row = self.db.execute("SELECT * FROM issues WHERE state IN ('new','opening','late') AND next<=? "
                                  "ORDER BY NOT (state='late' AND why=?), CASE WHEN tries=0 OR why=? THEN 0 ELSE next END, id LIMIT 1",
                                  (fr.now_ms(), FULL, FULL)).fetchone()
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
        twin = None if row["tries"] else self.db.execute(
            "SELECT * FROM issues WHERE repo=? AND (title=? OR repo LIKE '%#%') AND body=? AND id<>? AND (state='opened' OR id<? AND state IN ('new','opening','late')) "
            "ORDER BY state<>'opened', id LIMIT 1", (row["repo"], row["title"], row["body"], row["id"], row["id"])).fetchone()
        if twin:
            # The same text in the same place is written once, and the second request gets the number of the first.
            self._set(row, **({"state": "opened", "number": twin["number"], "opened": twin["opened"], "why": "", "told": 0, "tell": 0, "next": 0}
                              if twin["state"] == "opened" else {"next": max(twin["next"], fr.now_ms() + 10_000)}))
            return
        # Written down before anything is sent: after a stop in the middle, the mark shows whether the issue exists.
        self._set(row, state="opening", why="", tries=row["tries"] + 1)
        self.job = row["id"], self.pool.submit(self._work, dict(row), f"{fr.CHAT_MARK} {row['mark']} -->")

    def _work(self, row: Mapping[str, Any], mark: str) -> int:
        """In the other thread: no access to the store. The number of the issue or comment."""
        if row["tries"]:
            number = self.github.find(row["repo"], mark, row["asked"])
            if number:
                return number
        named = self.name(row["room_id"], row["event_id"])
        if names(named, f"{row['title']}\n{row['body']}"):
            raise Refused("the text names the member; write 'a member'")
        body = f"{plain_mentions(row['body'])}\n\n{mark}\n"
        return self.github.comment(row["repo"], body) if "#" in row["repo"] else self.github.open(row["repo"], plain_mentions(row["title"]), body)

    def _finish(self, number: int, done: concurrent.futures.Future[int]) -> None:
        row = self.db.execute("SELECT * FROM issues WHERE id=?", (number,)).fetchone()
        try:
            opened = done.result()
        except Refused as error:
            # Nothing was written, now or in an earlier try, which is looked for first. Better words begin anew.
            self._set(row, state="refused", why=str(error), tries=0, told=0, next=0)
        except ChatDown as error:
            # The name of the member could not be looked up, so this was no try either.
            self.say(f"issue for {row['repo']} waits: {error}")
            self._set(row, state="new", tries=row["tries"] - 1, next=fr.now_ms() + MINUTE)
        except Limited as limit:
            # Nothing was written, so this was no try. It waits as long as it takes.
            self._close(limit.wait)
            self._set(row, state="late", why=FULL, tries=row["tries"] - 1, next=self.closed_until, tell=max(fr.now_ms(), row["asked"] + QUIET))
        except Exception as error:  # Whatever happened there, the listener goes on and looks again later.
            self.say(f"issue for {row['repo']} not opened: {error if isinstance(error, GhError) else type(error).__name__}")
            late = {"state": "late", "why": "GitHub cannot be asked now; it is tried again every hour", "told": row["told"] if row["tries"] > MAX_TRIES else 0}
            if row["tries"] == MAX_TRIES:
                self.store.tell_coordinator(f"issue-{row['id']}", f"An issue or a comment for {row['repo']} could not be written {MAX_TRIES} times. It is tried again every hour.")
            self._set(row, next=fr.now_ms() + min(HOUR, 10_000 * 3 ** min(row["tries"], 9)), **(late if row["tries"] >= MAX_TRIES else {}))
        else:
            self._taken()
            self._set(row, state="opened", number=opened, opened=fr.now_ms(), why="", told=0, tell=0, next=0)
            self.say(f"commented on {row['repo']}" if "#" in row["repo"] else f"opened {row['repo']}#{opened}")

    def _close(self, wait: int) -> None:
        """Ask nothing of GitHub for the time it named, or for a minute that doubles with every refusal in a row."""
        now = fr.now_ms()
        if not self.closed_times:
            self.store.tell_coordinator("github-limit", "GitHub takes no more issues and comments just now. They wait and are written by themselves.")
        until = now + (wait * 1000 if wait else min(HOUR, MINUTE * 2 ** min(self.closed_times, 6)))
        self._remember(max(until, self.closed_until), self.closed_times + 1)
        self.say(f"GitHub takes nothing more for {(self.closed_until - now) // 1000} s")

    def _taken(self) -> None:
        """GitHub took something, so the next refusal is a first one again. Something else may have been refused while this was on its way."""
        if self.closed_times and fr.now_ms() >= self.closed_until:
            self._remember(0, 0)

    def _remember(self, until: int, times: int) -> None:
        self.closed_until, self.closed_times = until, times
        self.store.set(github_closed_until=str(until), github_closed_times=str(times))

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
        if not row["tries"] and self.db.execute("SELECT count(*) FROM issues WHERE event_id=? AND (state='opened' OR id<? AND state<>'refused')",
                                                (row["event_id"], row["id"])).fetchone()[0] >= LOOP:
            if self.store.setting("issue_loop") != row["event_id"]:
                self.store.set(issue_loop=row["event_id"])
                self.store.tell_coordinator("issue-loop", f"The chat bot asked for more than {LOOP} issues and comments for one message. "
                                                          "The rest is stopped.")
            return f"more than {LOOP} requests for one message"
        return ""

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
        waits = row["state"] == "late" and row["why"] == FULL
        if waits:
            # `first` marks the one answer in an hour in which the room reads that GitHub takes nothing.
            content |= {"waits": True, "until": max(self.closed_until, fr.now_ms()), "limit": "github",
                        "first": fr.now_ms() - int(self.store.setting(f"github_said {row['room_id']}") or 0) >= HOUR}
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
        if waits and content["first"]:
            self.store.set(**{f"github_said {row['room_id']}": str(fr.now_ms())})
