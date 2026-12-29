"""Changes the chat bot asks for in issues that stand already: title, text and labels, closing and opening again, and its own comments.

The bot says where and what. Who wrote a text is read on GitHub each time, and the text of somebody else is never changed. Every
change can be made twice without harm, so whatever ends in the middle is simply done again."""

from __future__ import annotations

import concurrent.futures
import fnmatch
import hashlib
import json
import re
import sqlite3
import urllib.parse
import uuid
from collections.abc import Callable, Mapping
from typing import Any

import fish_issues as fi
import fish_replies as fr

ACTS = {"edit": {"title", "body", "add_labels", "remove_labels"}, "close": {"reason"}, "reopen": set(), "edit_comment": {"comment", "body"}}
REASONS = ("completed", "not_planned")
MAX_LABELS = 20
# These start a program or hold one back, so a chat does not touch them.
KEPT_LABELS = ("fish-pr*", "bookget*", "book scan*", "live-ops", "needs-spec", "wrong-repo")
WAITS = "GitHub takes nothing just now; this is done by itself as soon as it does"
_CHANGE_RE = re.compile(r"[0-9a-f]{40}")
_ISSUE_RE = re.compile(rf"({fi._REPO_RE.pattern})#([1-9][0-9]{{0,6}})")
_FOOT = r"(?:---\n)?From the Matrix discussion in \[#[^\n]*\d{4}-\d\d-\d\d\.[^\n]*"
_MARK = r"<!-- from-chat (?:[0-9a-f]+ )?-->"
# What stands under a text of the bot. Older ones have no mark.
_FOOT_RE = re.compile(rf"(?:^|(?<=\n))((?:{_FOOT}(?:\n+{_MARK})?|{_MARK}))\s*\Z")
# The line a text of the bot opens with. A second one shows that the old text was left in beside the new.
_OPENING_RE = re.compile(r"^[ \t]*\*\*From 大肥魚, the bot of the chat\b", re.M)
_REFUSES_RE = re.compile(r"HTTP 4(?:00|04|10|22)\b")


def foot(item: Mapping[str, Any]) -> str:
    """The block under a text of the bot. Refused when it is not the bot's."""
    found = _FOOT_RE.search(str(item.get("body") or "").replace("\r\n", "\n"))
    if not found or item.get("author_association") != "OWNER":
        raise fi.Refused("written by somebody else")
    return found[1]


def print_of(text: str) -> str:
    """Spaces count: at the end of a line they are a line break, at its start they make it code."""
    return hashlib.sha256(text.replace("\r\n", "\n").rstrip().encode(errors="replace")).hexdigest()


def _cleaned(text: str) -> str:
    return "\n".join(fr.clean_text(line, fi.MAX_BODY) if line.strip() else "" for line in fi._COMMENT_RE.sub("", text[:fi.MAX_BODY + 1]).splitlines())


class GitHub(fi.GitHub):
    def _write(self, method: str, path: str, content: Mapping[str, Any]) -> Any:
        try:
            return self._api(path, content, method)
        except fi.Limited:
            raise
        except fi.GhError as error:
            if _REFUSES_RE.search(str(error)):
                raise fi.Refused("GitHub does not take it") from None
            raise

    def _read(self, path: str, missing: str) -> dict[str, Any]:
        try:
            found = self._api(path)
        except fi.GhError as error:
            if "HTTP 404" in str(error) or "HTTP 410" in str(error):
                raise fi.Refused(missing) from None
            raise
        if not isinstance(found, dict):
            raise fi.GhError("unreadable answer")
        return found

    def _untouched(self, item: Mapping[str, Any], key: str, new: str, ours: Mapping[str, str]) -> None:
        """Refused when somebody changed the bot's title or text by hand. What stands there is the bot's own when it is what the bot wrote
        last, or what it is about to write, which an earlier try has done then."""
        if print_of(str(item.get(key) or "")) in (ours.get(key), print_of(new)):
            return
        found = self._api("graphql", {"query": "query($id:ID!){node(id:$id){... on Comment{lastEditedAt} ... on Issue{"
                                               "timelineItems(last:1,itemTypes:RENAMED_TITLE_EVENT){totalCount}}}}", "variables": {"id": item.get("node_id")}})
        try:
            node = found["data"]["node"]
            touched = node["lastEditedAt"] if key == "body" else node["timelineItems"]["totalCount"]
        except (KeyError, TypeError):
            raise fi.GhError("unreadable answer") from None
        if touched:
            raise fi.Refused("changed by hand since; write a comment")

    def labels(self, repo: str) -> list[str]:
        found: list[str] = []
        for page in range(1, 21):
            items = self._api(f"repos/{repo}/labels?per_page=100&page={page}")
            if not isinstance(items, list):
                raise fi.GhError("unreadable answer")
            found += [str(item["name"]) for item in items if isinstance(item, dict) and "name" in item]
            if len(items) < 100:
                break
        return found

    def change(self, place: str, act: str, wanted: Mapping[str, Any], ours: Mapping[str, str], wrote: Callable[[str, str], None]) -> str:
        """Do it and give the link. `ours` holds the prints of what the bot wrote here last, and `wrote` hears of each new one."""
        repo, _, on = place.partition("#")
        path = f"repos/{repo}/issues/{on}"
        issue = self._read(path, f"there is no issue {place}")
        pull = "pull_request" in issue
        link = f"https://github.com/{repo}/{'pull' if pull else 'issues'}/{on}"
        if str(issue.get("html_url")).casefold() != link.casefold():
            raise fi.Refused(f"{place} was moved to another repository")
        if issue.get("locked"):
            raise fi.Refused(f"{place} is locked")
        if act == "edit_comment":
            gone = f"there is no comment {wanted['comment']} on {place}"
            comment = self._read(f"repos/{repo}/issues/comments/{wanted['comment']}", gone)
            if str(comment.get("issue_url") or "").casefold() != f"https://api.github.com/{path}".casefold():
                raise fi.Refused(gone)
            body = f"{fi.plain_mentions(wanted['body'])}\n\n{foot(comment)}"
            self._untouched(comment, "body", body, ours)
            self._write("PATCH", f"repos/{repo}/issues/comments/{wanted['comment']}", {"body": body})
            wrote("body", print_of(body))
            return f"{link}#issuecomment-{wanted['comment']}"
        if pull:
            raise fi.Refused(f"{place} is a pull request")
        new: dict[str, Any] = {}
        add, remove = [], []
        if act == "close":
            new = {"state": "closed", "state_reason": wanted.get("reason") or "completed"}
        elif act == "reopen":
            new = {"state": "open"}
        else:
            if "title" in wanted or "body" in wanted:
                under = foot(issue)
                if "title" in wanted:
                    new["title"] = fi.plain_mentions(wanted["title"])
                    self._untouched(issue, "title", new["title"], ours)
                if "body" in wanted:
                    new["body"] = f"{fi.plain_mentions(wanted['body'])}\n\n{under}"
                    self._untouched(issue, "body", new["body"], ours)
            if wanted.get("add_labels") or wanted.get("remove_labels"):
                add, remove = self._known(repo, wanted.get("add_labels") or [], wanted.get("remove_labels") or [])
        if new:
            self._write("PATCH", path, new)
            for key in new.keys() & {"title", "body"}:
                wrote(key, print_of(new[key]))
        # One by one, since a whole list would undo what somebody changes in the same moment.
        if add:
            self._write("POST", f"{path}/labels", {"labels": add})
        has = {str(label.get("name") if isinstance(label, dict) else label) for label in issue.get("labels") or []}
        for name in remove:
            if name in has:
                try:
                    self._api(f"{path}/labels/{urllib.parse.quote(name, safe='')}", {}, "DELETE")
                except fi.GhError as error:
                    if "HTTP 404" not in str(error):  # Somebody else took it off.
                        raise
        return link

    def _known(self, repo: str, add: list[str], remove: list[str]) -> tuple[list[str], list[str]]:
        """The labels as the repository writes them."""
        known = {name.casefold(): name for name in self.labels(repo)}
        unknown = [name for name in (*add, *remove) if name.casefold() not in known]
        if unknown:
            raise fi.Refused(f"{repo} has no label {', '.join(unknown)}")
        return [known[name.casefold()] for name in add], [known[name.casefold()] for name in remove]


class Changes:
    """The listener's part, beside the one that opens issues, whose rules for a text and whose waiting for GitHub it shares."""

    def __init__(self, issues: fi.Issues, *, github: Any = None, pool: Any = None) -> None:
        self.issues, self.store, self.db, self.client, self.say = issues, issues.store, issues.db, issues.client, issues.say
        self.github = github or GitHub()
        self.pool = pool or concurrent.futures.ThreadPoolExecutor(1)
        self.job: tuple[int, concurrent.futures.Future[str]] | None = None
        self.written: dict[str, str] = {}  # by the change under way
        fr.make_tables(self.db, """
            CREATE TABLE IF NOT EXISTS issue_changes(
                id INTEGER PRIMARY KEY AUTOINCREMENT, change_id TEXT NOT NULL UNIQUE, event_id TEXT NOT NULL, room_id TEXT NOT NULL,
                place TEXT NOT NULL, act TEXT NOT NULL, wanted TEXT NOT NULL, asked INTEGER NOT NULL, state TEXT NOT NULL DEFAULT 'new', times INTEGER NOT NULL DEFAULT 1,
                url TEXT NOT NULL DEFAULT '', why TEXT NOT NULL DEFAULT '', tries INTEGER NOT NULL DEFAULT 0, next INTEGER NOT NULL DEFAULT 0,
                waits INTEGER NOT NULL DEFAULT 0, told INTEGER NOT NULL DEFAULT 1, tell INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS issue_texts(item TEXT NOT NULL, key TEXT NOT NULL, print TEXT NOT NULL, PRIMARY KEY(item, key));
            CREATE TABLE IF NOT EXISTS issue_change_events(event_id TEXT PRIMARY KEY);
        """)

    @property
    def busy(self) -> bool:
        return self.job is not None

    def hear(self, room_id: str, event: Mapping[str, Any]) -> None:
        content, sent = event.get("content"), event.get("origin_server_ts")
        if event.get("sender") != self.issues.bot_id or not isinstance(content, dict) or not isinstance(sent, int):
            return
        event_id, change_id, place, act = (content.get(key) for key in ("event_id", "change_id", "place", "act"))
        if (not all(isinstance(value, str) for value in (event_id, change_id, place, act)) or not fr.EVENT_ID_RE.fullmatch(event_id)
                or not _CHANGE_RE.fullmatch(change_id)):
            return
        wanted = {key: value for key, value in content.items() if key not in ("event_id", "change_id", "place", "act")}
        # After a gap the same event is read again. Only a new one asks for the answer once more.
        request = str(event.get("event_id") or uuid.uuid4().hex)
        if self.db.execute("SELECT 1 FROM issue_change_events WHERE event_id=?", (request,)).fetchone():
            return
        known = self.db.execute("SELECT 1 FROM issue_changes WHERE change_id=?", (change_id,)).fetchone()
        why = "" if known else self._refusal(event_id, place, act, wanted)
        if not why and not known:
            wanted = {key: fr.clean_line(value, fi.MAX_TITLE) if key == "title" else _cleaned(value) if key == "body" else value for key, value in wanted.items()}
        with self.db:
            self.db.execute("INSERT INTO issue_change_events VALUES(?)", (request,))
            # One that was asked for already only has its answer repeated.
            self.db.execute("INSERT INTO issue_changes(change_id,event_id,room_id,place,act,wanted,asked,state,why,told) VALUES(?,?,?,?,?,?,?,?,?,?) "
                            "ON CONFLICT(change_id) DO UPDATE SET times=times+1, told=CASE WHEN state='new' AND waits=0 THEN 1 ELSE 0 END, tell=0",
                            (change_id, event_id, room_id, place[:200], act[:20], "{}" if why else json.dumps(wanted, ensure_ascii=False), min(sent, fr.now_ms()),
                             "refused" if why else "new", why, 0 if why else 1))

    def _refusal(self, event_id: str, place: str, act: str, wanted: Mapping[str, Any]) -> str:
        found = _ISSUE_RE.fullmatch(place)
        if not found or found[1] not in self.issues.settings.repos:
            return "this repository is not on the list"
        if act not in ACTS or set(wanted) - ACTS[act]:
            return "this change is not known"
        if act == "edit" and not wanted or act == "edit_comment" and set(wanted) != ACTS[act]:
            return "it does not say what to change"
        labels = [wanted.get(key, []) for key in ("add_labels", "remove_labels")]
        if any(not isinstance(names, list) or len(names) > MAX_LABELS or any(not isinstance(name, str) or not name.strip() or len(name) > 100 for name in names)
               for names in labels):
            return "labels are a list of names"
        if act == "edit" and not (set(wanted) & {"title", "body"} or any(labels)):
            return "it does not say what to change"
        if {name.strip().casefold() for name in labels[0]} & {name.strip().casefold() for name in labels[1]}:
            return "a label is added and removed at once"
        kept = [name for names in labels for name in names if any(fnmatch.fnmatchcase(name.casefold(), one) for one in KEPT_LABELS)]
        if kept:
            return f"the label {fr.clean_line(', '.join(kept), 80)} is not changed from the chat"
        if act == "close" and wanted.get("reason", "completed") not in REASONS:
            return "the reason is completed or not_planned"
        if act == "edit_comment" and (not isinstance(wanted["comment"], int) or isinstance(wanted["comment"], bool) or wanted["comment"] < 1):
            return "a comment is named by its number"
        for key, limit in (("title", fi.MAX_TITLE), ("body", fi.MAX_BODY)):
            if key in wanted and (not isinstance(wanted[key], str) or not (fr.clean_line(wanted[key], 9) if key == "title" else _cleaned(wanted[key]).strip())):
                return f"the {'title' if key == 'title' else 'text'} is empty"
            if key in wanted and len(wanted[key]) > limit:
                return "the text is too long"
        if len(_OPENING_RE.findall(_cleaned(str(wanted.get("body", ""))))) > 1:
            return "the text opens twice; send the whole new text once, without the old one"
        if why := self._private(wanted):
            return why
        if self.db.execute("SELECT count(*) FROM issue_changes WHERE event_id=? AND state<>'refused'", (event_id,)).fetchone()[0] >= fi.LOOP:
            if self.store.setting("change_loop") != event_id:
                self.store.set(change_loop=event_id)
                self.store.tell_coordinator("change-loop", f"The chat bot asked for more than {fi.LOOP} changes of issues for one message. The rest is stopped.")
            return f"more than {fi.LOOP} requests for one message"
        return ""

    def _private(self, wanted: Mapping[str, Any]) -> str:
        """What in the texts keeps them here. Also read as they will be written: cleaned, parts of a name can come together."""
        title, body = str(wanted.get("title", "")), str(wanted.get("body", ""))
        text = "\n".join((title, fr.clean_line(title, fi.MAX_TITLE), body, _cleaned(body)))
        if found := fr.private_text(text):
            return f"the text holds {found}"
        if self.issues.excluded and any(self.issues.excluded.search(read) for read in fr.readings(text)):
            return "the text names a project that is kept apart"
        return ""

    def finish(self) -> None:
        """For a single pass: wait for the change under way and send its answer."""
        while self.job and concurrent.futures.wait([self.job[1]], timeout=90).done:
            self.tick()

    def tick(self) -> None:
        now = fr.now_ms()
        if self.job and self.job[1].done():
            number, done = self.job
            self._finish(self.db.execute("SELECT * FROM issue_changes WHERE id=?", (number,)).fetchone(), done)
            self.job = None  # Only now, so that a result the store did not take is taken in the next round.
        if not self.job and now >= self.issues.closed_until:
            # In the order of asking, also between rooms; a later change of the same issue waits for the one before it.
            row = self.db.execute("SELECT * FROM issue_changes AS one WHERE state='new' AND next<=? AND NOT EXISTS("
                                  "SELECT 1 FROM issue_changes WHERE state='new' AND place=one.place COLLATE NOCASE AND (asked,id)<(one.asked,one.id)) ORDER BY asked, id LIMIT 1", (now,)).fetchone()
            if row:
                # The settings may have changed while it waited.
                why = ("this repository is not on the list" if row["place"].partition("#")[0] not in self.issues.settings.repos
                       else self._private(json.loads(row["wanted"])))
                if why:
                    self._set(row, state="refused", why=why, waits=0, told=0, tell=0)
                else:
                    ours = {found["key"]: found["print"] for found in self.db.execute("SELECT * FROM issue_texts WHERE item=?", (self._item(row),))}
                    self.written = {}
                    self.job = row["id"], self.pool.submit(self._work, dict(row), ours, self.written.__setitem__)
        row = self.db.execute("SELECT * FROM issue_changes WHERE told=0 AND tell<=? ORDER BY tell, id LIMIT 1", (now,)).fetchone()
        if row:
            self._tell(row)

    def _work(self, row: Mapping[str, Any], ours: Mapping[str, str], wrote: Callable[[str, str], None]) -> str:
        """In the other thread: no access to the store. The message must stand in the room of the request."""
        wanted = json.loads(row["wanted"])
        if fi.names(self.issues.name(row["room_id"], row["event_id"]), f"{wanted.get('title', '')}\n{wanted.get('body', '')}"):
            raise fi.Refused("the text names the member; write 'a member'")
        return self.github.change(row["place"], row["act"], wanted, ours, wrote)

    @staticmethod
    def _item(row: Mapping[str, Any]) -> str:
        """The issue or the comment that a change is about."""
        return f"{row['place'].casefold()} {json.loads(row['wanted']).get('comment', '')}".strip()

    def _finish(self, row: sqlite3.Row, done: concurrent.futures.Future[str]) -> None:
        with self.db:  # Also when a later step failed: this much is written.
            self.db.executemany("INSERT OR REPLACE INTO issue_texts VALUES(?,?,?)", [(self._item(row), *one) for one in self.written.items()])
        try:
            url = done.result()
        except fi.Refused as error:
            self._set(row, state="refused", why=str(error), waits=0, told=0, tell=0)
        except fi.ChatDown as error:
            # The name of the member could not be looked up, so this was no try.
            self.say(f"change of {row['place']} waits: {error}")
            self._set(row, next=fr.now_ms() + fi.MINUTE)
        except fi.Limited as limit:
            self.issues._close(limit.wait)
            self._set(row, next=self.issues.closed_until, **self._late(row))
        except Exception as error:  # Whatever happened there, the listener goes on and does it again later.
            tries = row["tries"] + 1
            self.say(f"change of {row['place']} not made: {error if isinstance(error, fi.GhError) else type(error).__name__}")
            if tries == fi.MAX_TRIES:
                self.store.tell_coordinator(f"change-{row['id']}", f"A change of {row['place']} could not be made {tries} times. It is tried again every hour.")
            self._set(row, tries=tries, next=fr.now_ms() + min(fi.HOUR, 10_000 * 3 ** min(tries - 1, 9)), **(self._late(row) if tries >= 3 else {}))
        else:
            self.issues._taken()
            self._set(row, state="done", url=url, why="", waits=0, told=0, tell=0)
            self.say(f"{row['act']} of {row['place']}")

    @staticmethod
    def _late(row: sqlite3.Row) -> dict[str, Any]:
        """The room hears once that it waits."""
        return {} if row["waits"] else {"waits": 1, "why": WAITS, "told": 0, "tell": 0}

    def _set(self, row: sqlite3.Row, **values: Any) -> None:
        with self.db:
            self.db.execute(f"UPDATE issue_changes SET {', '.join(f'{key}=?' for key in values)} WHERE id=?", (*values.values(), row["id"]))

    def _tell(self, row: sqlite3.Row) -> None:
        content = {"event_id": row["event_id"], "change_id": row["change_id"], "state": "failed" if row["state"] == "new" else row["state"], "at": fr.now_ms(),
                   **({"url": row["url"]} if row["url"] else {}), **({"why": row["why"]} if row["why"] else {}), **({"waits": True} if row["waits"] else {})}
        # The same answer sent again has the same number, so that the chat server keeps one.
        number = f"{row['change_id']}-{content['state']}-{row['times']}"
        path = f"/_matrix/client/v3/rooms/{urllib.parse.quote(row['room_id'], safe='')}/send/{fr.CHANGE_STATE_TYPE}/{number}"
        try:
            status, _ = self.client.request("PUT", path, data=json.dumps(content).encode(), content_type="application/json", timeout=3.0)
            trouble = f"HTTP {status}" if status >= 400 else ""
        except Exception as error:
            trouble = type(error).__name__
        if trouble:
            self.say(f"change state not sent: {trouble}")
        self._set(row, **({"tell": fr.now_ms() + fi.MINUTE} if trouble else {"told": 1}))
