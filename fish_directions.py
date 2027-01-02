"""Apply what a member said about a matter of data once nobody has objected for a while.

A tab that asked a room about something other than a merge writes down which answer gives the direction. When enough
active hours have passed since then (`fish_votes.active_hours`), the listener tells the tab, which reads what else was
said, and applies the direction unless somebody objects. Nothing is judged or applied here.
"""

from __future__ import annotations

import datetime
import json
import os
import sqlite3
import sys
import urllib.parse
from collections.abc import Callable
from typing import Any

import fish_replies as fr
import fish_votes as fv

STATES = ("waiting", "told", "done", "dropped")


class Directions:
    def __init__(self, db: sqlite3.Connection) -> None:
        self.db = db
        fr.make_tables(db, """
            CREATE TABLE IF NOT EXISTS directions(
                id INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL UNIQUE, room_id TEXT NOT NULL, what TEXT NOT NULL,
                pane TEXT NOT NULL, session TEXT NOT NULL, tab TEXT NOT NULL, since INTEGER NOT NULL, state TEXT NOT NULL DEFAULT 'waiting',
                changed INTEGER NOT NULL);
        """)

    def add(self, event_id: str, room_id: str, since: int, what: str, origin: fr.Origin) -> int:
        with self.db:
            return int(self.db.execute("INSERT INTO directions(event_id, room_id, what, pane, session, tab, since, changed) VALUES(?,?,?,?,?,?,?,?)", (
                event_id, room_id, fr.clean_line(what, 200), origin.pane, origin.session, fr.clean_line(origin.tab), since, fr.now_ms())).lastrowid or 0)

    def get(self, number: int) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM directions WHERE id=?", (number,)).fetchone()

    def rows(self, *states: str) -> list[sqlite3.Row]:
        return self.db.execute(f"SELECT * FROM directions WHERE state IN ({','.join('?' * len(states))}) ORDER BY id", states).fetchall()

    def close(self, row: sqlite3.Row, state: str) -> None:
        """Only as it was looked at: another answer may have changed it meanwhile."""
        with self.db:
            if not self.db.execute("UPDATE directions SET state=?, changed=? WHERE id=? AND state=? AND event_id=? AND since=?",
                                   (state, fr.now_ms(), row["id"], row["state"], row["event_id"], row["since"])).rowcount:
                sys.exit(f"not closed: direction {row['id']} changed meanwhile, look at it again")

    def again(self, row: sqlite3.Row, event_id: str, since: int, what: str) -> None:
        """A later answer gave another direction, so the time runs from that one."""
        with self.db:
            if not self.db.execute("UPDATE directions SET event_id=?, since=?, what=CASE ? WHEN '' THEN what ELSE ? END, state='waiting', changed=? "
                                   "WHERE id=? AND event_id=? AND since=? AND state IN ('waiting','told')",
                                   (event_id, since, what, fr.clean_line(what, 200), fr.now_ms(), row["id"], row["event_id"], row["since"])).rowcount:
                sys.exit(f"not changed: direction {row['id']} changed meanwhile, look at it again")


def tick(store: fr.Store, settings: fv.Settings) -> None:
    """Run by the listener after each read of the rooms: tell each tab whose time is over, once."""
    if not settings.consent_hours:
        return
    found = Directions(store.db)
    for row in found.rows("waiting"):
        if fv.active_hours(store.db, row["room_id"], row["since"], fr.now_ms(), settings) < settings.consent_hours:
            continue
        # The mark and the notice are kept together, by the end of `tell_tab`, and only for the answer whose time was counted.
        if not store.db.execute("UPDATE directions SET state='told', changed=? WHERE id=? AND state='waiting' AND event_id=? AND since=?",
                                (fr.now_ms(), row["id"], row["event_id"], row["since"])).rowcount:
            store.db.commit()
            continue
        store.tell_tab(fr.Origin(row["pane"], row["session"], row["tab"]), f"direction {row['id']}",
                       f"The waiting time of direction {row['id']} is over. Read what was said since: fish-say direction {row['id']} . If nobody objects, "
                       f"apply it, report it, and close it: fish-say direction {row['id']} --done . Answer an objection with evidence first.")


def _place(client: Any, own: str, event_id: str, room: str) -> tuple[str, int]:
    """The room and time of a member's message."""
    status, raw = client.request("GET", f"/_matrix/client/v3/rooms/{urllib.parse.quote(room, safe='')}/event/{urllib.parse.quote(event_id, safe='')}")
    event = json.loads(raw) if status < 400 else {}
    if event.get("type") != "m.room.message" or not isinstance(event.get("origin_server_ts"), int):
        sys.exit("no such message in that room")
    if event.get("sender") == own:
        sys.exit("a direction comes from a member, and this is a post of the bot's account")
    return room, min(event["origin_server_ts"], fr.now_ms())


def cmd_direction(args: Any, cfg: Any, client: Callable[[], Any], room: Callable[[Any, str], str]) -> None:
    settings = fv.Settings.load()
    if settings is None or not settings.consent_hours:
        sys.exit("the waiting time is off: set consent_hours in votes.toml")
    store = fr.Store(fr.state_dir() / "replies.db")
    fv.talk_table(store.db)
    found = Directions(store.db)

    def clock(ms: int) -> str:
        return datetime.datetime.fromtimestamp(ms / 1000, cfg.tz).strftime("%m-%d %H:%M")

    def line(row: sqlite3.Row) -> str:
        passed = fv.active_hours(store.db, row["room_id"], row["since"], fr.now_ms(), settings)
        return f"{row['id']:>3}  {row['state']:<8} {min(passed, settings.consent_hours):.1f} of {settings.consent_hours:g} active hours since {clock(row['since'])}  {row['what']}"
    if args.direction is None and not args.event:
        for row in found.rows(*(STATES if args.all else STATES[:2])):
            print(line(row))
        return
    at = None
    if args.event:
        if not args.room:
            sys.exit("--room is needed with --event")
        talk = client()
        at = _place(talk, cfg.bot_user_id, args.event, room(talk, args.room))
        if old := found.db.execute("SELECT id FROM directions WHERE event_id=?", (args.event,)).fetchone():
            sys.exit(f"this answer is direction {old[0]} already")
    if args.direction is None:
        if at is None or not args.what:
            sys.exit("say in a few words what will be done: --what \"...\"")
        try:
            origin = fr.origin_of(os.environ, fr.Herdr(), args.notify_tab or "")
        except ValueError as error:
            sys.exit(str(error))
        if origin is None:
            sys.exit("no tab to tell: run this in a herdr tab or pass --notify-tab")
        number = found.add(args.event, at[0], at[1], args.what, origin)
        print(line(found.get(number)))
        return
    row = found.get(args.direction)
    if row is None:
        sys.exit(f"no direction {args.direction}")
    if (at is not None or args.done or args.drop) and row["state"] in STATES[2:]:
        sys.exit(f"direction {row['id']} is closed: {row['state']}")
    if at is not None:
        if at[0] != row["room_id"]:
            sys.exit("the later answer stands in another room")
        found.again(row, args.event, at[1], args.what or "")
    elif args.done:
        if row["state"] != "told":
            sys.exit("not closed: the waiting time is not over. If the owner has decided meanwhile, close it with --drop and apply the decision")
        found.close(row, "done")
    elif args.drop:
        found.close(row, "dropped")
    print(line(found.get(row["id"])))
    row = found.get(row["id"])
    later = store.db.execute("SELECT DISTINCT r.id FROM replies r JOIN links l ON l.post_id=r.post_id WHERE l.event_id=? AND r.ts>=? AND r.event_id<>? ORDER BY r.id",
                             (row["event_id"], row["since"], row["event_id"])).fetchall()
    print(f"Answer: https://matrix.to/#/{row['room_id']}/{row['event_id']}")
    print("Later answers in the same thread: " + (f"fish-say inbox {' '.join(str(item[0]) for item in later)}" if later else "none recorded"))
    print(f"All that was said since: fish-say find '{row['room_id']}' --since '{datetime.datetime.fromtimestamp(row['since'] / 1000, cfg.tz):%Y-%m-%d %H:%M}' -v")
