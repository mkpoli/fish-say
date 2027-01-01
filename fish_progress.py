"""How far a job is: one line for each, written by the tab that does it, and the way of a question to that tab and back.

The chat bot reads all lines from the private data of its account, which no member can read, and answers members itself. For an
old line it asks here. The tab gets a question of this program's own words, never those of the member, and writes the line."""

from __future__ import annotations

import concurrent.futures
import datetime
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.parse
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import fish_replies as fr

BOARD_KEY = "io.github.mkpoli.fish_say.jobs"
STATES = ("waiting", "running", "ready", "sent", "stopped")
ENDED = ("sent", "stopped")
MINUTE = 60_000
DAY = 86_400_000
FRESH = 120 * MINUTE  # a younger line is answered from at once
SILENT = 10 * MINUTE
KEEP = 7 * DAY
LOOK_EVERY = 15 * MINUTE  # at an issue on GitHub
REF_BACKOFF_MAX = 120 * MINUTE  # max retry backoff after transient GitHub errors
MILESTONE_COOLDOWN = 30 * MINUTE  # min gap between proactive line-change updates for one job
RECENT_POST_WINDOW = 5 * MINUTE  # skip proactive milestone if tab already posted to the room
STALE_CLOSED_AGE = FRESH  # auto-retire open jobs whose GitHub issue is closed/merged after this age
SEND_EVERY = 6 * 60 * MINUTE  # of an unchanged board, so that its age says whether this program runs
MAX_LINE, MAX_TITLE, MAX_BOARD = 200, 100, 40_000
ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/#-]{0,99}")
REF_RE = re.compile(r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+#[1-9][0-9]{0,6}")
_MONEY_RE = re.compile(r"(?:[$€£¥￥]|\b(?:USD|JPY|EUR|CNY)\b)\s*\d|\d\s*(?:[$€£¥￥]|(?:USD|JPY|EUR|CNY)\b|美元|日圓|日元|dollars?\b)", re.IGNORECASE)
_PANE_RE = re.compile(r"\bw[0-9A-Za-z]{1,4}:[pt][0-9A-Za-z]{1,4}\b")
_CLOCK_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def _in_quiet_hours(now_ms: int, tz: datetime.tzinfo, quiet_from: str, quiet_until: str) -> bool:
    """Whether `now_ms` falls inside [quiet_from, quiet_until) in `tz`."""
    start, end = _CLOCK_RE.match(quiet_from or ""), _CLOCK_RE.match(quiet_until or "")
    if not start or not end:
        return False
    local = datetime.datetime.fromtimestamp(now_ms / 1000, tz)
    now_min = local.hour * 60 + local.minute
    s_min = int(start.group(1)) * 60 + int(start.group(2))
    e_min = int(end.group(1)) * 60 + int(end.group(2))
    if s_min == e_min:
        return False
    return s_min <= now_min < e_min if s_min < e_min else (now_min >= s_min or now_min < e_min)


def make_tables(db: sqlite3.Connection) -> None:
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='jobs'").fetchone():
        cols = {row[1] for row in db.execute("PRAGMA table_info(jobs)")}
        added_announced = "announced_state" not in cols
        with db:
            for col, ddl in (
                ("announced_state", "TEXT NOT NULL DEFAULT ''"),
                ("announced_line", "TEXT NOT NULL DEFAULT ''"),
                ("announced_at", "INTEGER NOT NULL DEFAULT 0"),
            ):
                if col not in cols:
                    db.execute(f"ALTER TABLE jobs ADD COLUMN {col} {ddl}")
            if added_announced:
                # Baseline existing rows on migration so historical completed jobs are not replayed.
                db.execute("UPDATE jobs SET announced_state=state, announced_line=line, announced_at=at WHERE at>0")
    fr.make_tables(db, """
        CREATE TABLE IF NOT EXISTS jobs(
            id TEXT PRIMARY KEY, title TEXT NOT NULL, state TEXT NOT NULL, line TEXT NOT NULL DEFAULT '', at INTEGER NOT NULL DEFAULT 0,
            made INTEGER NOT NULL, ref TEXT NOT NULL DEFAULT '', ref_state TEXT NOT NULL DEFAULT '', ref_at INTEGER NOT NULL DEFAULT 0,
            event_id TEXT NOT NULL DEFAULT '', room_id TEXT NOT NULL DEFAULT '', pane TEXT NOT NULL DEFAULT '',
            session TEXT NOT NULL DEFAULT '', tab TEXT NOT NULL DEFAULT '',
            announced_state TEXT NOT NULL DEFAULT '', announced_line TEXT NOT NULL DEFAULT '', announced_at INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS job_questions(
            event_id TEXT PRIMARY KEY, room_id TEXT NOT NULL, job TEXT NOT NULL, ref TEXT NOT NULL, asked INTEGER NOT NULL, state TEXT NOT NULL,
            seen INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS job_news(
            id INTEGER PRIMARY KEY AUTOINCREMENT, room_id TEXT NOT NULL, content TEXT NOT NULL, made INTEGER NOT NULL, next INTEGER NOT NULL DEFAULT 0);
    """)


def why_not(text: str, excluded: re.Pattern[str] | None = None) -> str:
    """What in a line must not be read out in a room, or nothing."""
    found = fr.private_text(text)
    if found:
        return found
    for read in fr.readings(text):
        if _MONEY_RE.search(read):
            return "an amount of money"
        if _PANE_RE.search(read):
            return "a tab of this computer"
        if excluded and excluded.search(read):
            return "a project that is kept apart"
    return ""


def write(db: sqlite3.Connection, job: str, line: str, *, origin: fr.Origin, repos: frozenset[str], state: str = "", title: str = "", ref: str = "",
          event_id: str = "", answers: str = "", excluded: re.Pattern[str] | None = None) -> None:
    """Write the line of a job. ValueError says why it is not taken."""
    make_tables(db)
    line, title = fr.clean_line(line, MAX_LINE + 1), fr.clean_line(title, MAX_TITLE)
    before = db.execute("SELECT * FROM jobs WHERE id=?", (job,)).fetchone()
    if not ID_RE.fullmatch(job):
        raise ValueError("a job is named with letters, digits and . _ / # -")
    if not line or len(line) > MAX_LINE:
        raise ValueError(f"the line has 1 to {MAX_LINE} characters")
    given, ref = ref, ref or (before["ref"] if before else job if REF_RE.fullmatch(job) else "")
    if ref and (not REF_RE.fullmatch(ref) or ref.partition("#")[0] not in repos):
        raise ValueError(f"{ref} is not in a repository of the list under [issues]")
    for event in (event_id, answers):
        if event and not fr.EVENT_ID_RE.fullmatch(event):
            raise ValueError(f"{event} is no event ID")
    if found := why_not(f"{job}\n{title}\n{line}\n{ref}", excluded):
        raise ValueError(f"it holds {found}, and it may be read out in the room")
    if answers and not db.execute("SELECT 1 FROM job_questions WHERE event_id=?", (answers,)).fetchone():
        raise ValueError(f"nobody asked with {answers}")
    room = db.execute("SELECT room_id FROM replies WHERE event_id=? UNION SELECT room_id FROM job_questions WHERE event_id=?", (event_id, event_id)).fetchone()
    now = fr.now_ms()
    with db:
        db.execute("BEGIN IMMEDIATE")
        if before and not given:  # Another tab may have named one meanwhile.
            ref = db.execute("SELECT ref FROM jobs WHERE id=?", (job,)).fetchone()[0]
        db.execute("INSERT OR IGNORE INTO jobs(id,title,state,made) VALUES(?,?,'running',?)", (job, job, now))
        db.execute("UPDATE jobs SET line=?, at=?, pane=?, session=?, tab=?, state=CASE WHEN ?<>'' THEN ? WHEN at=0 THEN 'running' ELSE state END, "
                   "title=CASE ? WHEN '' THEN title ELSE ? END, ref_state=CASE ref WHEN ? THEN ref_state ELSE '' END, "
                   "ref_at=CASE ref WHEN ? THEN ref_at ELSE 0 END, ref=?, event_id=CASE ? WHEN '' THEN event_id ELSE ? END, "
                   "room_id=CASE WHEN ?<>'' THEN ? ELSE room_id END WHERE id=?",
                   (line, now, origin.pane, origin.session, fr.clean_line(origin.tab), state, state, title, title, ref, ref, ref, event_id, event_id,
                    room[0] if room else "", room[0] if room else "", job))
        if answers:
            db.execute("UPDATE job_questions SET job=? WHERE event_id=?", (job, answers))


def ref_state(ref: str, run: Callable[..., Any] = subprocess.run, *, sleep: Callable[[float], None] = time.sleep) -> tuple[str, str]:
    """What GitHub says of an issue or a pull request: open, closed or merged, and its title. OSError when it cannot be asked."""
    repo, _, number = ref.partition("#")
    last_err = "GitHub gave no state"
    for attempt in range(2):
        try:
            done = run(["gh", "api", f"repos/{repo}/issues/{number}"], capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL,
                       cwd=Path(__file__).resolve().parent)
            found = json.loads(done.stdout) if done.returncode == 0 and done.stdout.strip() else None
        except (subprocess.SubprocessError, ValueError) as error:
            last_err = type(error).__name__
            found = None
        else:
            if isinstance(found, dict) and found.get("state") in ("open", "closed"):
                pull = found.get("pull_request")
                return "merged" if isinstance(pull, dict) and pull.get("merged_at") else found["state"], str(found.get("title") or "")
            stderr = fr.clean_line(str(getattr(done, "stderr", "") or ""), 120)
            if done.returncode != 0 and ("404" in stderr or "Not Found" in stderr):
                raise OSError(f"GitHub 404: {stderr}" if stderr else "GitHub 404")
            last_err = f"GitHub gave no state ({stderr})" if stderr else "GitHub gave no state"
        if attempt == 0:
            sleep(1.0)
    raise OSError(last_err)


class Progress:
    """The listener's part. Whatever asks a server runs in a thread of its own, which never touches the store."""

    def __init__(self, store: fr.Store, client: Any, herdr: fr.Herdr, *, bot_id: str, repos: frozenset[str], excluded: re.Pattern[str] | None = None,
                 owners: Mapping[str, str] | None = None, look: Callable[[str], tuple[str, str]] = ref_state, pool: Any = None,
                 say: Callable[[str], None] = lambda line: print(line, flush=True),
                 tz: datetime.tzinfo = datetime.timezone.utc, quiet_from: str = "", quiet_until: str = "") -> None:
        self.store, self.db, self.client, self.herdr, self.bot_id, self.repos = store, store.db, client, herdr, bot_id, repos
        self.excluded = excluded
        self.owners, self.look, self.say = owners or {}, look, say
        self.tz, self.quiet_from, self.quiet_until = tz, quiet_from, quiet_until
        self.pool = pool or concurrent.futures.ThreadPoolExecutor(1)
        self.task: tuple[Callable[[Any], None], concurrent.futures.Future[Any]] | None = None
        self.agents: list[dict[str, Any]] = []
        self.labels: dict[str, str] = {}
        self.known = self.fresh = False  # whether herdr has answered, and whether it did the last time
        self.tabs_at = -1e12
        self.looked = self.sent_at = -1e12
        self.sent = ""
        self.blocked: set[str] = set()  # jobs whose tab waits on a dialog, as the coordinator was told
        self.board_next = 0  # not before, after a failure
        self._ref_fails: dict[str, int] = {}
        self._ref_next: dict[str, int] = {}
        make_tables(self.db)

    @property
    def busy(self) -> bool:
        """Whether something waits to be sent, so that the listener does not sit in a long sync meanwhile."""
        return self.task is not None or self._news_due(fr.now_ms()) is not None

    # -- questions

    def hear(self, room_id: str, event: Mapping[str, Any]) -> None:
        content, at = event.get("content"), event.get("origin_server_ts")
        if event.get("sender") != self.bot_id or not isinstance(content, dict) or not isinstance(at, int) or fr.now_ms() - at > DAY:
            return
        event_id, name, ref = content.get("event_id"), content.get("job") or "", content.get("ref") or ""
        if (not isinstance(event_id, str) or not fr.EVENT_ID_RE.fullmatch(event_id) or not isinstance(name, str) or not isinstance(ref, str)
                or name and not ID_RE.fullmatch(name) or ref and (not REF_RE.fullmatch(ref) or ref.partition("#")[0] not in self.repos)
                or self.db.execute("SELECT 1 FROM job_questions WHERE event_id=?", (event_id,)).fetchone()):
            return
        with self.db:
            self.db.execute("INSERT INTO job_questions(event_id,room_id,job,ref,asked,state) VALUES(?,?,?,?,?,'new')", (event_id, room_id, name, ref, min(at, fr.now_ms())))

    def _route(self, question: sqlite3.Row) -> None:
        """Answer a new question or hand it on. Stopped in the middle, it is done again from the start."""
        event_id, room_id, name, ref = question["event_id"], question["room_id"], question["job"], question["ref"]
        row = (self.db.execute("SELECT * FROM jobs WHERE id=?", (name,)).fetchone()
               or self.db.execute("SELECT * FROM jobs WHERE ref=? AND ref<>'' ORDER BY at DESC LIMIT 1", (ref,)).fetchone()
               or (None if name or ref else self.db.execute("SELECT * FROM jobs WHERE event_id=? ORDER BY at DESC LIMIT 1", (event_id,)).fetchone()))
        job = row["id"] if row else name or ref
        first = not job or not self.db.execute("SELECT 1 FROM job_questions WHERE job=? AND state='open'", (job,)).fetchone()
        if row and row["at"] and (row["state"] in ENDED or fr.now_ms() - row["at"] < FRESH):
            self._answer(event_id, room_id, row)
            return
        self._look_at_tabs(5_000)
        owner = self._owner(row, ref)
        gone = self._gone(row)
        what = job if not row or not row["ref"] or row["ref"] == job else f"{job} ({row['ref']})"
        write_it = (f"Write its line, in plain Chinese as you would say it to the member, and post nothing yourself: fish-say job '{job}' \"what is done, what comes next\" "
                    f"--state {'|'.join(STATES)}")
        if not job:
            self.store.tell_coordinator(f"job-{event_id}", f"Somebody asks in the chat how far a job is, and no line fits: https://matrix.to/#/{room_id}/{event_id} . "
                                        f"The tab that does it writes, in plain Chinese as to the member: fish-say job NAME \"what is done, what comes next\" --state {'|'.join(STATES)} --answers '{event_id}'")
        elif first and owner is None and row and row["session"] and not self.fresh:
            # herdr does not answer. The notice waits for the tab that wrote the line.
            self.store.tell_tab(fr.Origin(row["pane"], row["session"], row["tab"]), f"job-{job}", f"How far is {what}? Somebody asks in the chat. {write_it}")
        elif first and owner is None:
            self.store.tell_coordinator(f"job-{job}", f"How far is {what}? Somebody asks in the chat, and {'its tab is closed' if gone else 'no tab has it'}. {write_it}")
        elif first:
            self.store.tell_tab(fr.Origin(str(owner.get("pane_id") or ""), fr._session_of(owner), self.labels.get(str(owner.get("tab_id")), "")),
                                f"job-{job}", f"How far is {what}? Somebody asks in the chat. {write_it}")
        with self.db:
            # Only a line written after this one answers the question.
            self.db.execute("UPDATE job_questions SET seen=? WHERE event_id=?", (row["at"] if row else 0, event_id))
        if gone:
            self._move(event_id, "silent", room_id, job, "gone")
            return
        status = str((owner or {}).get("agent_status") or "")
        self._move(event_id, "open", room_id, job, "asked", owner=status if status in ("working", "blocked") else "idle")

    def _owner(self, row: sqlite3.Row | None, ref: str) -> dict[str, Any] | None:
        """The live tab of a job; for one that no tab has written yet, the tab that looks after the repository."""
        if row and row["session"]:
            return next((agent for agent in self.agents if fr._session_of(agent) == row["session"]), None)
        tab = self.owners.get((row["ref"] if row else ref).partition("#")[0].partition("/")[2])
        found = fr.find_agent(tab, self.agents, lambda: self.labels) if tab else None
        return found if found and fr._session_of(found) else None

    def _gone(self, job: sqlite3.Row | None) -> bool:
        return bool(job and job["session"] and self.fresh and self._owner(job, "") is None)

    def _see_dialog(self, question: sqlite3.Row, job: sqlite3.Row | None) -> None:
        """Tell the coordinator once when the tab that was asked waits on a dialog, now or later."""
        name = question["job"]
        if not name or (self._owner(job, question["ref"] or name) or {}).get("agent_status") != "blocked":
            self.blocked.discard(name)
        elif name not in self.blocked:
            self.store.tell_coordinator(f"job-{name}-blocked", f"Somebody asks in the chat how far {name} is, and its tab waits on a dialog.")
            self.blocked.add(name)

    def _look_at_tabs(self, age: int) -> None:
        """Ask herdr, unless its answer is younger than this. After a failure it is left alone for a minute."""
        now = fr.now_ms()
        if now - self.tabs_at < (age if self.fresh else MINUTE):
            return
        self.tabs_at = now
        try:
            self.agents, self.labels = self.herdr.agents(), dict(self.herdr.tab_labels())
            self.known = self.fresh = True
        except fr.HerdrError as error:
            self.fresh = False
            self.say(f"jobs: herdr: {error}")

    def _move(self, event_id: str, state: str, room_id: str, job: str, news: str, **more: Any) -> None:
        """Take a question on and leave the news of it for the bot, both or neither."""
        content = {"event_id": event_id, **({"job": job} if job else {}), "state": news, **more}
        with self.db:
            self.db.execute("UPDATE job_questions SET state=?, job=? WHERE event_id=?", (state, job, event_id))
            self.db.execute("INSERT INTO job_news(room_id,content,made) VALUES(?,?,?)", (room_id, json.dumps(content, ensure_ascii=False), fr.now_ms()))

    def _answer(self, event_id: str, room_id: str, row: sqlite3.Row) -> None:
        self._move(event_id, "answered", room_id, row["id"], "answered", line=row["line"], at=row["at"], job_state=row["state"])
        if room_id == row["room_id"]:
            with self.db:
                self.db.execute("UPDATE jobs SET announced_state=?, announced_line=?, announced_at=? WHERE id=?",
                                (row["state"], row["line"], fr.now_ms(), row["id"]))

    def _tab_already_posted(self, row: sqlite3.Row) -> bool:
        """Whether the tab that owns this job already posted directly to this room via fish-say send."""
        if not row["session"]:
            return False
        since = max(int(row["at"]) - RECENT_POST_WINDOW, int(row["announced_at"]))
        return bool(self.db.execute(
            "SELECT 1 FROM posts WHERE room_id=? AND session=? AND ts>=? LIMIT 1",
            (row["room_id"], row["session"], since),
        ).fetchone())

    def _announce_milestones(self, now: int) -> None:
        """Proactively enqueue milestone job_news when a tracked job with a known room_id hits a real milestone."""
        if _in_quiet_hours(now, self.tz, self.quiet_from, self.quiet_until):
            return
        rows = self.db.execute(
            "SELECT * FROM jobs WHERE room_id<>'' AND at>0 AND state IN ('running','ready','sent','stopped') ORDER BY at, id"
        ).fetchall()
        for row in rows:
            if row["ref"] and row["ref"].partition("#")[0] not in self.repos:
                continue
            line = str(row["line"] or "").strip()
            if not line or why_not(line, self.excluded):
                continue
            state = str(row["state"])
            prev_state = str(row["announced_state"] or "")
            prev_line = str(row["announced_line"] or "").strip()
            prev_at = int(row["announced_at"] or 0)
            state_changed = state != prev_state
            line_changed = (
                state in ("running", "ready")
                and line != prev_line
                and prev_at > 0
                and now - prev_at >= MILESTONE_COOLDOWN
            )
            if not state_changed and not line_changed:
                continue
            if self._tab_already_posted(row):
                with self.db:
                    self.db.execute(
                        "UPDATE jobs SET announced_state=?, announced_line=?, announced_at=? WHERE id=?",
                        (state, row["line"], now, row["id"]),
                    )
                continue
            content: dict[str, Any] = {
                "news": "milestone",
                "job": row["id"],
                "state": state,
                "line": row["line"],
                "at": row["at"],
            }
            if row["ref"]:
                content["ref"] = row["ref"]
            if row["event_id"]:
                content["reply_to"] = row["event_id"]
            with self.db:
                self.db.execute(
                    "UPDATE jobs SET announced_state=?, announced_line=?, announced_at=? WHERE id=?",
                    (state, row["line"], now, row["id"]),
                )
                self.db.execute(
                    "INSERT INTO job_news(room_id,content,made) VALUES(?,?,?)",
                    (row["room_id"], json.dumps(content, ensure_ascii=False), now),
                )

    # -- rounds

    def tick(self) -> None:
        now = fr.now_ms()
        if now - self.looked >= MINUTE:
            self.looked = now
            self._gather()
            self._look_at_tabs(MINUTE)
        for row in self.db.execute("SELECT * FROM job_questions WHERE state='new' ORDER BY asked").fetchall():
            self._route(row)
        for row in self.db.execute("SELECT * FROM job_questions WHERE state IN ('open','silent')").fetchall():
            job = self.db.execute("SELECT * FROM jobs WHERE id=? OR ref<>'' AND ref IN (?,?) ORDER BY id<>?, at DESC LIMIT 1",
                                  (row["job"], row["job"], row["ref"], row["job"])).fetchone()
            if row["state"] == "open":
                self._see_dialog(row, job)
            if job and job["at"] > row["seen"]:
                self._answer(row["event_id"], row["room_id"], job)
            elif row["state"] == "silent" and now - row["asked"] > DAY:
                with self.db:
                    self.db.execute("UPDATE job_questions SET state='closed' WHERE event_id=?", (row["event_id"],))
            elif row["state"] == "open" and self._gone(job):
                self.store.tell_coordinator(f"job-{job['id']}-gone", f"Somebody asks in the chat how far {job['id']} is, and its tab was closed before it answered. "
                                            f"Its line can be written from another tab: fish-say job '{job['id']}' \"what is done, what comes next\"")
                self._move(row["event_id"], "silent", row["room_id"], row["job"], "gone")
            elif row["state"] == "open" and now - row["asked"] > SILENT:
                self._move(row["event_id"], "silent", row["room_id"], row["job"], "silent")
        self._announce_milestones(now)
        if self.task and self.task[1].done():
            (then, done), self.task = self.task, None
            then(done)
        if not self.task:
            self._next(now)

    def _gather(self) -> None:
        """A job begins with an issue that was opened for a member."""
        with self.db:
            if self.db.execute("SELECT 1 FROM sqlite_master WHERE name='issues'").fetchone():
                for row in self.db.execute("SELECT * FROM issues WHERE state='opened' AND number>0 AND repo NOT LIKE '%#%' AND opened>?", (fr.now_ms() - KEEP,)).fetchall():
                    ref = f"{row['repo']}#{row['number']}"
                    if row["repo"] not in self.repos or why_not(ref, self.excluded):
                        continue
                    title = fr.clean_line(row["title"], MAX_TITLE)
                    self.db.execute("INSERT INTO jobs(id,title,state,made,ref,event_id,room_id) SELECT ?,?,'waiting',?,?,?,? "
                                    "WHERE NOT EXISTS(SELECT 1 FROM jobs WHERE id=? OR ref=?)",
                                    (ref, ref if why_not(title, self.excluded) else title, row["opened"], ref, row["event_id"], row["room_id"], ref, ref))
            before = fr.now_ms() - fr.KEEP_DAYS * DAY
            self.db.execute("DELETE FROM jobs WHERE max(at,made)<? AND (at=0 OR state IN ('sent','stopped'))", (before,))
            self.db.execute("DELETE FROM job_questions WHERE asked<?", (before,))

    def shown(self) -> list[sqlite3.Row]:
        """The jobs of the board: open ones, and those of the last days. The ones with a line go first."""
        return self.db.execute("SELECT * FROM jobs WHERE max(at,made)>? OR at>0 AND state NOT IN ('sent','stopped') ORDER BY at=0, at DESC, made DESC",
                               (fr.now_ms() - KEEP,)).fetchall()

    def board(self) -> list[dict[str, Any]]:
        found, size = [], 100
        for row in self.shown():
            if row["ref"] and row["ref"].partition("#")[0] not in self.repos:
                continue
            entry = {**{key: row[key] for key in ("id", "title", "state", "line", "at", "ref", "ref_state", "event_id", "room_id")},
                     "owner": "here" if self._owner(row, "") else "gone"}
            size += len(json.dumps(entry, ensure_ascii=False).encode()) + 2
            if size > MAX_BOARD:
                break
            found.append(entry)
        return found

    def _news_due(self, now: int) -> sqlite3.Row | None:
        """The oldest news of a room, so that none overtakes another. Queued milestones wait out quiet hours."""
        if _in_quiet_hours(now, self.tz, self.quiet_from, self.quiet_until):
            return self.db.execute(
                "SELECT * FROM job_news WHERE next<=? AND COALESCE(json_extract(content,'$.news'),'')<>'milestone' "
                "AND id IN (SELECT min(id) FROM job_news GROUP BY room_id) ORDER BY next, id LIMIT 1",
                (now,),
            ).fetchone()
        return self.db.execute("SELECT * FROM job_news WHERE next<=? AND id IN (SELECT min(id) FROM job_news GROUP BY room_id) ORDER BY next, id LIMIT 1", (now,)).fetchone()

    def _next(self, now: int) -> None:
        news = self._news_due(now)
        if news:
            data = news["content"].encode()
            # The same news sent again has the same number, so that the chat server keeps one.
            number = hashlib.sha256(f"{news['id']} {news['made']}".encode()).hexdigest()[:32]
            path = f"/_matrix/client/v3/rooms/{urllib.parse.quote(news['room_id'], safe='')}/send/{fr.PROGRESS_STATE_TYPE}/{number}"
            self._begin(lambda done: self._told(news, done), self._put, path, data)
            return
        if self.known and now >= self.board_next:
            jobs = self.board()
            mark = hashlib.sha256(json.dumps(jobs, ensure_ascii=False).encode()).hexdigest()
            if mark != self.sent or now - self.sent_at > SEND_EVERY:
                path = f"/_matrix/client/v3/user/{urllib.parse.quote(self.bot_id, safe='')}/account_data/{BOARD_KEY}"
                self._begin(lambda done: self._given(mark, now, done), self._put, path, json.dumps({"at": now, "jobs": jobs}, ensure_ascii=False).encode())
                return
        row = next(
            (row for row in sorted(self.shown(), key=lambda row: row["ref_at"])
             if row["ref"] and now - row["ref_at"] >= LOOK_EVERY and now >= self._ref_next.get(row["ref"], 0)),
            None,
        )
        if row:
            with self.db:
                self.db.execute("UPDATE jobs SET ref_at=? WHERE id=?", (now, row["id"]))
            self._begin(lambda done: self._seen(row, done), self.look, row["ref"])

    def _begin(self, then: Callable[[Any], None], work: Callable[..., Any], *args: Any) -> None:
        self.task = then, self.pool.submit(work, *args)

    def _put(self, path: str, data: bytes) -> None:
        status, _ = self.client.request("PUT", path, data=data, content_type="application/json", timeout=10.0)
        if status >= 400:
            raise OSError(f"HTTP {status}")

    def _told(self, news: sqlite3.Row, done: concurrent.futures.Future[None]) -> None:
        error, late = done.exception(), fr.now_ms() - news["made"] > KEEP
        if error:
            self.say(f"jobs: news not sent: {error if isinstance(error, OSError) else type(error).__name__}")
        with self.db:
            if error and not late:
                self.db.execute("UPDATE job_news SET next=? WHERE id=?", (fr.now_ms() + min(5 * MINUTE, max(5_000, fr.now_ms() - news["made"])), news["id"]))
            else:
                self.db.execute("DELETE FROM job_news WHERE id=?", (news["id"],))

    def _given(self, mark: str, at: int, done: concurrent.futures.Future[None]) -> None:
        if error := done.exception():
            self.board_next = fr.now_ms() + MINUTE
            self.say(f"jobs: board not sent: {error if isinstance(error, OSError) else type(error).__name__}")
        else:
            self.sent, self.sent_at = mark, at

    def _seen(self, row: sqlite3.Row, done: concurrent.futures.Future[tuple[str, str]]) -> None:
        if error := done.exception():
            fails = self._ref_fails.get(row["ref"], 0) + 1
            self._ref_fails[row["ref"]] = fails
            backoff = min(REF_BACKOFF_MAX, LOOK_EVERY * (2 ** min(fails - 1, 3)))
            self._ref_next[row["ref"]] = fr.now_ms() + backoff
            self.say(f"jobs: {row['ref']}: {error if isinstance(error, OSError) else type(error).__name__}")
            return
        self._ref_fails.pop(row["ref"], None)
        self._ref_next.pop(row["ref"], None)
        state, title = done.result()
        title = fr.clean_line(title, MAX_TITLE)
        now = fr.now_ms()
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            current = self.db.execute("SELECT * FROM jobs WHERE id=? AND ref=?", (row["id"], row["ref"])).fetchone()
            if current is None:
                return
            next_state = ""
            if state in ("closed", "merged") and current["state"] not in ENDED:
                if current["at"] == 0 or now - int(current["at"]) >= STALE_CLOSED_AGE or self._gone(current):
                    next_state = "sent" if state == "merged" else "stopped"
            elif state == "open" and current["state"] in ENDED and current["ref_state"] in ("closed", "merged") and current["at"] == 0:
                next_state = "waiting"
            # A tab's own title stays. Auto-retired jobs also update announced_* so stale lines are not broadcast as completions.
            self.db.execute(
                "UPDATE jobs SET ref_state=?, title=CASE WHEN ?<>'' AND title IN (id,ref) THEN ? ELSE title END, "
                "state=CASE WHEN ?<>'' THEN ? ELSE state END, "
                "announced_state=CASE WHEN ? IN ('sent','stopped') THEN ? ELSE announced_state END, "
                "announced_line=CASE WHEN ? IN ('sent','stopped') THEN line ELSE announced_line END, "
                "announced_at=CASE WHEN ? IN ('sent','stopped') THEN ? ELSE announced_at END "
                "WHERE id=? AND ref=?",
                (state, "" if why_not(title, self.excluded) else title, title,
                 next_state, next_state, next_state, next_state, next_state, next_state, now,
                 row["id"], row["ref"]),
            )


# --- commands ------------------------------------------------------------------------------------


def cmd_job(args: Any, cfg: Any) -> None:
    try:
        origin = fr.origin_of(os.environ, fr.Herdr()) or fr.Origin()
        write(fr.Store(fr.state_dir() / "replies.db").db, args.job, args.line, origin=origin, repos=cfg.issues.repos if cfg.issues else frozenset(),
              state=args.state or "", title=args.title or "", ref=args.issue or "", event_id=args.reply_to or "", answers=args.answers or "",
              excluded=cfg.exclude_text_pattern)
    except ValueError as error:
        sys.exit(f"not written: {error}")
    print(f"{args.job}: written")


def cmd_jobs(args: Any, cfg: Any) -> None:
    db = fr.Store(fr.state_dir() / "replies.db").db
    make_tables(db)
    # A job that no tab wrote a line for ends with its issue.
    rows = db.execute("SELECT *, at=0 AND ref_state IN ('closed','merged') AS over FROM jobs WHERE ? OR state NOT IN ('sent','stopped') AND NOT over "
                      "ORDER BY at=0, at DESC, made DESC", (args.all,)).fetchall()
    if args.json:
        print(json.dumps([dict(row) for row in rows], ensure_ascii=False, indent=2))
        return
    for row in rows:
        when = time.strftime("%m-%d %H:%M", time.localtime(row["at"] / 1000)) if row["at"] else "no line yet"
        print(f"{row['id']} · {'closed' if row['over'] else row['state']}{' · GitHub: ' + row['ref_state'] if row['ref_state'] else ''} · {when} · {row['tab'] or 'no tab'}\n    {row['line'] or row['title']}")
