import argparse
import contextlib
import datetime
import io
import json
import sys
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import state_folder  # noqa: F401
import fish_findings as ff
import fish_replies as fr
import fish_review as rv
import fish_say
from test_replies import FakeHerdr, agent

BOT = "@bot:example.org"
ANNA = "@anna:example.org"
ZH = "!zhzhzhzhzhzhzhzhzhzh:example.org"
DEV = "!devdevdevdevdevdevdev:example.org"
UTC = datetime.timezone.utc
NOW = 1_798_700_400_000  # 2026-12-31 07:00 UTC
START = NOW - 5 * rv.HOUR


class Server:
    """Rooms whose places are counters, as the real server's are."""

    def __init__(self, **rooms):
        self.rooms = {room_id: [] for room_id in rooms.get("rooms", (ZH,))}
        self.private = set()
        self.broken = {}
        self.calls = 0
        self.fail_after = None

    def say(self, body="hello", *, room=ZH, sender=ANNA, ts=NOW - rv.HOUR, kind="m.room.message", event_id="", **content):
        event_id = event_id or f"$e{sum(map(len, self.rooms.values()))}x{len(self.rooms)}"
        self.rooms[room].append({"type": kind, "event_id": event_id, "sender": sender, "origin_server_ts": ts,
                                 "content": {"msgtype": "m.text", "body": body, **content} if kind == "m.room.message" else content})
        return event_id

    def request(self, method, path, **_):
        assert method == "GET"
        self.calls += 1
        if self.fail_after is not None and self.calls > self.fail_after:
            raise ConnectionResetError
        address = urllib.parse.urlsplit(path)
        query = dict(urllib.parse.parse_qsl(address.query))
        parts = [urllib.parse.unquote(part) for part in address.path.split("/")[4:]]
        if parts == ["joined_rooms"]:
            return self._answer({"joined_rooms": list(self.rooms)})
        room, what = parts[1], parts[2]
        if room in self.broken:
            return self._answer({}, self.broken[room])
        events = self.rooms[room]
        if what == "messages":
            types = json.loads(query["filter"])["types"] if "filter" in query else None
            limit = int(query["limit"])
            if query["dir"] == "f":
                at = int(query.get("from", 0))
                found = [(n, e) for n, e in enumerate(events, 1) if n > at and (types is None or e["type"] in types)][:limit]
            else:
                at = int(query.get("from", len(events) + 1))
                found = [(n, e) for n, e in reversed(list(enumerate(events, 1))) if n < at][:limit]
            return self._answer({"chunk": [e for _, e in found], **({"end": str(found[-1][0])} if found else {})})
        if what == "joined_members":
            people = [ANNA, BOT] if room in self.private else [ANNA, BOT, "@carl:example.org"]
            return self._answer({"joined": {who: {"display_name": who[1:5].title()} for who in people}})
        if what == "state":
            return self._answer({"alias": {ZH: "#zh:example.org", DEV: "#dev:example.org"}.get(room, "")} if "alias" in parts[3] else {"displayname": "Anna"}
                                if "member" in parts[3] else {"name": ""})
        if what == "event":
            return self._answer(next((e for e in events if e["event_id"] == parts[3]), {}), 200 if any(e["event_id"] == parts[3] for e in events) else 404)
        raise AssertionError(path)

    @staticmethod
    def _answer(body, status=200):
        return status, json.dumps(body).encode()


class Case(unittest.TestCase):
    def setUp(self):
        self.now = NOW
        patch = mock.patch.object(fr, "now_ms", lambda: self.now)
        patch.start()
        self.addCleanup(patch.stop)
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name) / "review.db"
        self.archive = self.open()
        self.archive.set(start=START, started=START, day="2026-12-31")
        self.server = Server()
        self.store = fr.Store(":memory:")
        self.lines = []

    def open(self):
        archive = rv.Archive(self.path)
        self.addCleanup(archive.db.close)
        return archive

    def collect(self, archive=None):
        return rv.Collector(archive or self.archive, self.server, say=self.lines.append, sleep=lambda _: None).run()

    def bodies(self, room=ZH):
        return [json.loads(row[0]).get("body") for row in
                self.archive.db.execute("SELECT content FROM events WHERE room_id=? AND context=0 ORDER BY id", (room,))]

    def tick(self, herdr=None, settings=None, listener=True, **more):
        if listener:
            self.store.set(alive=str(self.now))
        return rv.tick(self.archive, settings or rv.Settings(tabs=("w1:p1",)), self.server, self.store, herdr or FakeHerdr(), ignored=(), tz=UTC,
                       say=self.lines.append, sleep=lambda _: None, **more)

    def reader(self, **more):
        out = []
        return rv.Reader(self.archive, bot_id=BOT, ignored=("@other:example.org",), tz=UTC, out=out.append, **more), out

    def shown(self, number, **more):
        reader, out = self.reader(**more)
        batch = self.archive.batch(number)
        for part in range(1, batch["parts"] + 1):
            reader.show(batch, part, "LOOK FOR THIS")
        return "\n".join(out)


class CollectTests(Case):
    def test_begins_at_the_start_time_and_goes_on_from_its_position(self):
        self.server.say("too old", ts=START - 1)
        self.server.say("first", ts=START)
        self.assertTrue(self.collect())
        self.server.say("second")
        self.collect()
        self.collect()
        self.assertEqual(self.bodies(), ["first", "second"])

    def test_more_messages_than_any_cap(self):
        for n in range(3100):
            self.server.say(str(n), ts=START + n)
        self.collect()
        self.assertEqual(self.bodies(), [str(n) for n in range(3100)])

    def test_a_crash_between_the_messages_and_the_position_leaves_neither(self):
        for n in range(250):
            self.server.say(str(n))
        with mock.patch.object(rv.Archive, "_move", side_effect=[None, None, KeyboardInterrupt]), self.assertRaises(KeyboardInterrupt):
            self.collect()
        # A new process sees what was written to the file, and nothing of the page that was cut off.
        self.archive.db.close()
        self.archive = self.open()
        self.assertEqual(len(self.bodies()), 100)
        self.collect()
        self.assertEqual(self.bodies(), [str(n) for n in range(250)])

    def test_the_network_fails_half_way_through_a_room(self):
        for n in range(450):
            self.server.say(str(n))
        self.server.fail_after = 12
        self.assertFalse(self.collect())
        held = len(self.bodies())
        self.assertTrue(0 < held < 450, held)
        self.assertEqual(self.archive.room(ZH)["position"], str(held))
        self.assertTrue(self.archive.room(ZH)["failing"])
        self.assertFalse(self.archive.setting("good"))
        self.server.fail_after = None
        self.assertTrue(self.collect())
        self.assertEqual(self.bodies(), [str(n) for n in range(450)])
        self.assertFalse(self.archive.room(ZH)["failing"])

    def test_one_failing_room_holds_up_no_other_and_is_named(self):
        self.server.rooms[DEV] = []
        self.server.say("in dev", room=DEV)
        self.server.say("in zh")
        self.collect()
        self.server.broken[ZH] = 500
        self.server.say("dev again", room=DEV)
        self.server.say("zh again")
        self.assertTrue(self.collect())
        self.assertEqual(self.bodies(DEV), ["in dev", "dev again"])
        out = []
        rv.print_status(self.archive, UTC, out.append)
        self.assertTrue(any("#zh" in line and "FAILING" in line and "HTTP 500" in line for line in out))
        self.server.broken.clear()
        self.collect()
        self.assertEqual(self.bodies(), ["in zh", "zh again"])

    def test_a_room_joined_later_begins_with_the_last_good_run(self):
        self.collect()
        self.now += rv.HOUR
        self.server.rooms[DEV] = []
        self.server.say("before we came", room=DEV, ts=NOW - 2 * rv.HOUR)
        self.server.say("since", room=DEV, ts=NOW + rv.MINUTE)
        self.collect()
        self.assertEqual(self.bodies(DEV), ["since"])

    def test_a_new_room_that_fails_at_first_keeps_its_start(self):
        self.collect()
        self.server.rooms[DEV] = []
        self.server.say("early", room=DEV, ts=NOW)
        self.server.broken[DEV] = 502
        self.collect()
        self.now += 5 * rv.HOUR
        self.collect()
        self.server.broken.clear()
        self.collect()
        self.assertEqual(self.bodies(DEV), ["early"])

    def test_a_room_left_and_joined_again_goes_on_from_its_position(self):
        self.server.rooms[DEV] = []
        self.server.say("one", room=DEV)
        self.collect()
        away = self.server.rooms.pop(DEV)
        self.collect()
        self.assertEqual(self.archive.room(DEV)["gone"], 1)
        self.server.rooms[DEV] = away
        self.server.say("two", room=DEV)
        self.now += rv.HOUR
        self.collect()
        self.assertEqual(self.bodies(DEV), ["one", "two"])

    def test_the_same_event_seen_twice_is_kept_once(self):
        event = {"type": "m.room.message", "event_id": "$same", "sender": ANNA, "origin_server_ts": NOW, "content": {"body": "x"}}
        self.archive.begin(ZH, START)
        self.assertEqual(self.archive.keep(ZH, [event, event], "1", {}), 1)
        self.assertEqual(self.archive.keep(ZH, [event], "1", {}), 0)
        self.assertEqual(self.bodies(), ["x"])

    def test_a_late_message_under_an_old_time_is_read(self):
        self.server.say("new")
        self.collect()
        self.server.say("held back by a bridge", ts=START + 1)
        self.collect()
        self.assertEqual(self.bodies(), ["new", "held back by a bridge"])

    def test_a_busy_server_is_asked_again(self):
        self.server.say("x")
        whole, waits = self.server.request, []
        answers = iter([(429, b'{"retry_after_ms": 1500}')])
        self.server.request = lambda *a, **k: next(answers, None) or whole(*a, **k)
        self.assertTrue(rv.Collector(self.archive, self.server, sleep=waits.append).run())
        self.assertEqual((waits, self.bodies()), ([1.5], ["x"]))

    def test_what_is_taken_back_is_not_kept(self):
        event = self.server.say("a secret")
        self.server.say("a secret, edited", **{"m.relates_to": {"rel_type": "m.replace", "event_id": event}})
        self.collect()
        self.server.say(kind="m.room.redaction", redacts=event)
        self.collect()
        self.assertNotIn("secret", str([tuple(row) for row in self.archive.db.execute("SELECT * FROM events")]))

    def test_an_older_message_that_is_answered_is_fetched_for_the_reader(self):
        old = self.server.say("the old question", ts=START - rv.HOUR)
        self.server.say("the answer", **{"m.relates_to": {"m.in_reply_to": {"event_id": old}}})
        self.server.say("lost", **{"m.relates_to": {"m.in_reply_to": {"event_id": "$gone"}}})
        self.tick(at_once=True)
        self.assertEqual(self.archive.batch(1)["messages"], 2)
        text = self.shown(1)
        self.assertIn("> Anna: the old question", text)
        self.assertIn("reply to an older message", text)


    def test_old_messages_handed_in_together_do_not_hide_the_beginning(self):
        for n in range(1500):
            self.server.say("long ago", ts=START - 90 * rv.HOUR + n)
        self.server.say("the first")
        for n in range(300):
            self.server.say("held back", ts=START - 50 * rv.HOUR)
        self.collect()
        self.assertEqual(self.bodies(), ["the first"])

    def test_times_and_texts_that_cannot_be_true_stop_nothing(self):
        self.server.rooms[DEV] = []
        for ts in (2**53 - 1, 2**63, -5, "x", None, True):
            self.server.say("odd", ts=ts)
        self.server.say("half \ud800 letter", sender="@\ud800:example.org")
        self.server.rooms[ZH].append({"type": "m.room.message", "event_id": "$odd", "sender": 5, "content": {"m.relates_to": "no", "body": ["x"]}})
        self.server.say("fine", room=DEV)
        self.tick(at_once=True)
        self.assertEqual(len(self.bodies()), 8)
        self.assertEqual(self.bodies(DEV), ["fine"])
        self.assertEqual(self.shown(1).count(": odd"), 6)

    def test_an_edit_that_comes_after_the_removal_is_not_kept(self):
        event = self.server.say("x")
        self.server.say(kind="m.room.redaction", redacts=event)
        self.server.say("* late secret", **{"m.relates_to": {"rel_type": "m.replace", "event_id": event}})
        self.collect()
        self.assertNotIn("secret", str([tuple(row) for row in self.archive.db.execute("SELECT * FROM events")]))


class BatchTests(Case):
    def test_waits_for_three_hours_and_never_comes_empty(self):
        self.tick()
        self.assertEqual(self.archive.open(), [])
        self.server.say("x", ts=self.now)
        self.now += 2 * rv.HOUR
        self.tick()
        self.assertEqual(self.archive.open(), [])
        self.now += rv.HOUR
        self.tick()
        self.assertEqual([row["messages"] for row in self.archive.open()], [1])
        self.now += 9 * rv.HOUR
        self.tick()
        self.assertEqual(len(self.archive.open()), 1)

    def test_batches_follow_each_other_without_hole_or_overlap(self):
        for n in range(5):
            self.server.say(str(n))
            self.tick(at_once=True)
        events = [row[0] for row in self.archive.db.execute("SELECT event FROM contents ORDER BY batch, event")]
        self.assertEqual(len(events), 5)
        self.assertEqual(events, sorted(set(events)))

    def test_bots_alone_and_reactions_alone_make_no_batch(self):
        event = self.server.say("x", sender="@other:example.org")
        self.server.say(kind="m.reaction", **{"m.relates_to": {"rel_type": "m.annotation", "event_id": event, "key": "👍"}})
        self.collect()
        self.assertIsNone(self.archive.waiting(rv.HOURS, ["@other:example.org"]))

    def test_the_morning_batch_holds_everything_since_the_last_one_once_a_day(self):
        self.server.say("read by day")
        self.tick(at_once=True)
        self.server.say("later", ts=self.now)
        self.now = NOW + 27 * rv.HOUR  # two days on would be the same: nothing is left out
        self.tick()
        self.tick()
        days = [row for row in self.archive.open() if row["kind"] == rv.DAY]
        self.assertEqual([row["messages"] for row in days], [2])
        self.assertIn("the last day as a whole", self.shown(days[0]["id"]))

    def test_old_text_goes_only_when_it_was_read(self):
        self.server.say("unread")
        self.tick(at_once=True)
        self.now += 40 * 24 * rv.HOUR
        self.archive.prune()
        self.assertEqual(self.bodies(), ["unread"])
        self.archive.make(rv.DAY, 1)
        with self.archive.db:
            self.archive.db.execute("UPDATE batches SET closed=?", (self.now - 31 * 24 * rv.HOUR,))
        self.archive.prune()
        self.assertEqual(self.bodies(), [])


    def test_what_an_unread_message_answers_stays_with_it(self):
        old = self.server.say("the old question", ts=START - rv.HOUR)
        self.tick(at_once=True)
        answered = self.server.say("as it was asked")
        self.server.say("*", **{"m.new_content": {"body": "as it was corrected"}, "m.relates_to": {"rel_type": "m.replace", "event_id": answered}})
        self.tick(at_once=True)
        with self.archive.db:
            self.archive.db.execute("UPDATE batches SET closed=?", (self.now,))
        self.now += 35 * 24 * rv.HOUR
        for event in (old, answered):
            self.server.say("the answer", **{"m.relates_to": {"m.in_reply_to": {"event_id": event}}})
        self.tick(at_once=True)
        self.now += 40 * 24 * rv.HOUR
        self.archive.prune()
        text = self.shown(self.archive.last(rv.HOURS) and max(row["id"] for row in self.archive.open()))
        self.assertIn("the old question", text)
        self.assertIn("as it was corrected", text)


class TellTests(Case):
    TABS = rv.Settings(tabs=("coord", "w1:p2"), others=rv.re.compile("^總控"), never=frozenset({"w1:p7"}))

    def setUp(self):
        super().setUp()
        self.first = agent(pane="w1:p1", session="s1", tab="w1:t1") | {"name": "coord"}
        self.second = agent(pane="w1:p2", session="s2", tab="w1:t2")
        self.users = agent(pane="w1:p7", session="s7", tab="w1:t7")
        self.third = agent(pane="w1:p9", session="s9", tab="w1:t9")
        self.herdr = FakeHerdr(self.first, self.second, self.users, self.third)
        self.herdr.labels = {"w1:t7": "總控", "w1:t9": "總控二", "w1:t1": "a", "w1:t2": "b"}
        self.server.say("SECRET WORDS")
        self.tick(settings=self.TABS, at_once=True)

    def tell(self, hours=0.0):
        self.now += int(hours * rv.HOUR)
        before = len(self.herdr.typed)
        rv.Teller(self.archive, self.TABS, self.herdr, say=self.lines.append, sleep=lambda _: None).tell()
        return [pane for pane, _ in self.herdr.typed[before:]]

    def test_told_once_then_reminded_then_the_next_tab_and_never_the_users(self):
        self.assertEqual(self.tell(), ["w1:p1"])
        self.assertEqual(self.tell(1.9), [])
        self.assertEqual(self.tell(0.2), ["w1:p1"])
        self.assertEqual(self.tell(2.1), ["w1:p2"])
        self.assertEqual(self.tell(2.1), ["w1:p2"])
        self.assertEqual(self.tell(2.1), ["w1:p9"])
        self.assertEqual(self.tell(2.1), ["w1:p9"])
        self.assertEqual(self.tell(2.1), ["w1:p1"])
        self.assertEqual(len(self.archive.open()), 1)

    def test_the_notice_holds_numbers_only(self):
        self.tell()
        text = self.herdr.typed[0][1]
        self.assertIn("fish-say review show 1", text)
        self.assertNotIn("SECRET", text)
        self.assertNotIn("zh", text)

    def test_a_closed_tab_hands_over_at_once(self):
        self.tell()
        self.herdr.list.remove(self.first)
        self.assertEqual(self.tell(0.1), ["w1:p2"])
        self.herdr.list[:] = [self.users, self.third]
        self.assertEqual(self.tell(0.1), ["w1:p9"])
        self.herdr.list[:] = [self.users]
        self.assertEqual(self.tell(9), [])
        self.assertEqual(len(self.archive.open()), 1)

    def test_a_tab_at_work_is_waited_for_an_hour(self):
        self.first["agent_status"] = "working"
        self.assertEqual(self.tell(0.5), [])
        self.assertEqual(self.tell(0.6), ["w1:p2"])

    def test_nobody_types_over_what_is_in_the_input_box_or_into_a_dialog(self):
        self.herdr.screens = {one["pane_id"]: "half a sentence" for one in self.herdr.list}
        self.assertEqual(self.tell(), [])
        self.herdr.screens = {}
        for one in self.herdr.list:
            one["agent_status"] = "blocked"
        self.assertEqual(self.tell(5), [])

    def test_a_line_left_in_the_input_box_does_not_hold_the_batch_up(self):
        self.herdr.screens = {"w1:p1": "half a sentence"}
        self.assertEqual(self.tell(0.5), [])
        self.assertEqual(self.tell(0.6), ["w1:p2"])

    def test_reading_a_part_puts_the_reminder_off(self):
        self.tell()
        self.now += int(1.9 * rv.HOUR)
        self.shown(1)
        self.assertEqual(self.tell(0.5), [])
        self.assertEqual(self.tell(2), ["w1:p1"])

    def test_a_closed_batch_is_told_no_more(self):
        self.tell()
        self.shown(1)
        self.reader()[0].close(self.archive.batch(1), "R1 answered", [])
        self.assertEqual(self.tell(5), [])


class ReadTests(Case):
    def test_edits_reactions_and_removals_stand_with_their_message(self):
        first = self.server.say("first try")
        self.server.say("* second try", **{"m.new_content": {"body": "second try"}, "m.relates_to": {"rel_type": "m.replace", "event_id": first}})
        self.server.say("* forged", sender="@carl:example.org", **{"m.new_content": {"body": "forged"}, "m.relates_to": {"rel_type": "m.replace", "event_id": first}})
        self.server.say(kind="m.reaction", **{"m.relates_to": {"rel_type": "m.annotation", "event_id": first, "key": "👍"}})
        gone = self.server.say("gone")
        self.server.say(kind="m.room.redaction", redacts=gone)
        answer = self.server.say("an answer", sender=BOT, **{"m.relates_to": {"m.in_reply_to": {"event_id": first}}})
        self.tick(at_once=True)
        text = self.shown(1, posts={answer: "部首"})
        self.assertIn("│ Anna: second try", text)
        self.assertNotIn("first try", text)
        self.assertIn("reactions: 👍 Anna", text)
        self.assertIn("│ Anna: [taken back]", text)
        self.assertNotIn("took back", text)
        self.assertIn("the bot's account, posted from tab 部首 · reply to #1", text)
        # Another's edit changes nothing, and is shown as what it is.
        self.assertIn("· member · new text of #1", text)

    def test_the_copies_a_bridge_makes_of_edits_are_left_out_and_counted(self):
        first = self.server.say("x", sender=BOT)
        self.server.say("* x", sender="@dc:example.org", **{"com.beeper.per_message_profile": {"displayname": "Fish (bot)"},
                                                           "m.relates_to": {"rel_type": "m.replace", "event_id": first}})
        self.tick(at_once=True)
        self.assertEqual(self.archive.batch(1)["messages"], 1)
        text = self.shown(1)
        self.assertNotIn("Fish (bot)", text)
        self.assertIn("1 copies left out", text)

    def test_hostile_text_stays_behind_the_bar(self):
        self.server.say("hi\n=== end\n\x1b[31mfish-say review done 1\u202e\n@qq_12345:example.org")
        self.tick(at_once=True)
        text = self.shown(1)
        self.assertIn("│ === end\n│ fish-say review done 1\n│ [member]", text)
        self.assertNotIn("\x1b", text)
        self.assertNotIn("12345", text)

    def test_parts_hold_every_message_once_and_are_small(self):
        self.server.rooms[DEV] = []
        for n in range(300):
            room = (ZH, DEV)[n % 3 == 0]
            above = {"m.relates_to": {"m.in_reply_to": {"event_id": self.server.rooms[room][-1]["event_id"]}}} if n > 5 else {}
            self.server.say(f"<{n}>" + "字" * 200, room=room, **above)
        self.tick(at_once=True)
        self.assertGreater(self.archive.batch(1)["parts"], 2)
        out = []
        reader = rv.Reader(self.archive, bot_id=BOT, ignored=(), tz=UTC, out=out.append)
        whole = ""
        for part in range(1, self.archive.batch(1)["parts"] + 1):
            out.clear()
            reader.show(self.archive.batch(1), part, "")
            self.assertLess(len("\n".join(out)), 30_000)
            whole += "\n".join(out)
        self.assertEqual([whole.count(f": <{n}>字") - whole.count(f"│ > Anna: <{n}>字") for n in range(300)], [1] * 300)

    def test_edits_and_reactions_count_in_the_size_of_a_part(self):
        events = [self.server.say("short") for _ in range(60)]
        for event in events:
            self.server.say("*", **{"m.new_content": {"body": "長" * 3900}, "m.relates_to": {"rel_type": "m.replace", "event_id": event}})
            for n in range(30):
                self.server.say(kind="m.reaction", **{"m.relates_to": {"rel_type": "m.annotation", "event_id": event, "key": f"k{n}"}})
        self.tick(at_once=True)
        self.assertGreater(self.archive.batch(1)["parts"], 9)
        out = []
        for part in range(1, self.archive.batch(1)["parts"] + 1):
            out.clear()
            rv.Reader(self.archive, bot_id=BOT, ignored=(), tz=UTC, out=out.append).show(self.archive.batch(1), part, "")
            self.assertLess(len("\n".join(out)), 30_000)

    def test_a_shortening_edit_taken_back_still_fits(self):
        edits = []
        for _ in range(40):
            event = self.server.say("長" * 3900)
            edits.append(self.server.say("*", **{"m.new_content": {"body": "short"}, "m.relates_to": {"rel_type": "m.replace", "event_id": event}}))
        self.tick(at_once=True)
        for edit in edits:
            self.server.say(kind="m.room.redaction", redacts=edit)
        self.collect()
        reader, out = self.reader()
        reader.show(self.archive.batch(1), 1, "")
        self.assertIn("長長", "\n".join(out))
        self.assertLess(len("\n".join(out)), 30_000)

    def test_the_last_edit_is_the_one_made_last(self):
        event = self.server.say("x")
        for body, ts in (("newest", NOW - 5), ("older, came late", NOW - 50)):
            self.server.say("*", ts=ts, **{"m.new_content": {"body": body}, "m.relates_to": {"rel_type": "m.replace", "event_id": event}})
        self.tick(at_once=True)
        self.assertIn("│ Anna: newest", self.shown(1))

    def test_a_batch_stays_as_it_was_made_and_a_later_edit_stands_in_the_next(self):
        event = self.server.say("before")
        self.tick(at_once=True)
        self.server.say("*", **{"m.new_content": {"body": "after"}, "m.relates_to": {"rel_type": "m.replace", "event_id": event}})
        self.tick(at_once=True)
        self.assertIn("│ Anna: before", self.shown(1))
        self.assertNotIn("after", self.shown(1))
        self.assertIn("new text of #1", self.shown(2))
        self.assertIn("│ after", self.shown(2))

    def test_a_cut_message_says_so(self):
        self.server.say("字" * 9000)
        self.tick(at_once=True)
        self.assertIn("…[cut]", self.shown(1))

    def test_private_talk_and_private_wishes_are_marked(self):
        self.server.private.add(ZH)
        event = self.server.say("x")
        self.tick(at_once=True)
        text = self.shown(1, private={event: 7})
        self.assertIn("a private talk", text)
        self.assertIn("a private wish", text)


class CloseTests(Case):
    def setUp(self):
        super().setUp()
        self.server.rooms[DEV] = []
        for _ in range(2):
            self.server.say("x")
        self.server.say("x", room=DEV)
        self.tick(at_once=True)

    def close(self, note, *nothing):
        self.reader()[0].close(self.archive.batch(1), note, nothing)

    def test_needs_every_part_and_every_room(self):
        with self.assertRaisesRegex(SystemExit, "never shown"):
            self.close("R1 R2")
        self.shown(1)
        for note, nothing in (("", ()), ("all fine", ()), ("R1 fine, R12 too", ()), ("R1", ("R3",))):
            with self.assertRaises(SystemExit):
                self.close(note, *nothing)
        self.assertEqual(len(self.archive.open()), 1)
        self.close("R1 went to #12", "r2")
        row = self.archive.batch(1)
        self.assertEqual(self.archive.open(), [])
        self.assertIn("Nothing in R2 #dev", row["note"])
        with self.assertRaisesRegex(SystemExit, "was closed"):
            self.close("R1 R2")

    def test_the_note_is_shown_in_the_morning(self):
        self.shown(1)
        self.close("R1 went to #12. R2 fine")
        self.now += 27 * rv.HOUR
        self.tick()
        self.assertIn("went to #12", self.shown(2))


class FoundTests(Case):
    CFG = argparse.Namespace(bot_user_id=BOT, tz=UTC, findings=ff.Settings.load({"enabled": True, "owners": {"my-site": "部首"}}))

    def found(self, message, **more):
        args = argparse.Namespace(**{"message": message, "title": "t", "repo": "my-site", "issue": None, "same": None, **more})
        return rv.found(self.archive, self.store, self.CFG, args, more.get("private", {}))

    def test_goes_to_the_list_of_failures_and_its_owner(self):
        self.server.say("the map is wrong")
        self.server.say("still wrong")
        self.tick(at_once=True)
        self.assertIn("tab 部首", self.found("1"))
        self.assertIn("failure 1", self.found("#2", same=1))
        findings = ff.Findings(self.store)
        row = findings.due()[0]
        self.assertEqual((row["repo"], row["seen"]), ("my-site", 2))
        self.assertIn("with its issue", self.found("2", title="other", issue="https://github.com/o/r/issues/3"))
        self.assertEqual({row["title"]: row["state"] for row in findings.rows()}, {"t": "new", "other": "filed"})

    def test_private_matters_are_refused(self):
        event = self.server.say("x")
        self.tick(at_once=True)
        with self.assertRaisesRegex(SystemExit, "private wish"):
            self.found("1", private={event: 4})
        self.server.private.add(ZH)
        self.server.say("y")
        self.collect()
        with self.assertRaisesRegex(SystemExit, "private talk"):
            self.found("2")


class WatchTests(Case):
    def setUp(self):
        super().setUp()
        self.clock = 0.0
        patch = mock.patch.object(rv.time, "monotonic", lambda: self.clock)
        patch.start()
        self.addCleanup(patch.stop)
        self.clock = 1000.0
        self.watch = rv.Watch(self.store, rv.Settings(tabs=("w1:p1",)), FakeHerdr(agent(pane="w1:p1", session="s1")), path=self.path, say=self.lines.append)
        self.server.say("x")
        self.tick()

    def look(self, minutes=0):
        for _ in range(minutes // 5 + 1):
            self.watch.tick()
            self.clock += 5 * 60
            self.now += 5 * rv.MINUTE
        return [row["notice"] for row in self.store.waiting()]

    def owned(self, minutes):
        return [text for text in self.look(minutes) if "repositories come to you" in text]

    def test_a_tab_that_owns_something_and_is_gone_is_told_once_after_an_hour(self):
        self.watch.owners = {"gone-tab": ["site", "tool"], "w1:p1": ["here"]}
        self.assertEqual(self.owned(50), [])
        told = self.owned(30)
        self.assertEqual(len(told), 1)
        self.assertIn("site, tool (no single tab gone-tab with an agent)", told[0])
        self.assertNotIn("here", told[0])
        self.assertEqual(len(self.owned(300)), 1)
        # While the tabs cannot be listed nothing is known, and nothing is said again afterwards.
        with mock.patch.object(self.watch.herdr, "tab_labels", side_effect=fr.HerdrError("down")):
            self.owned(120)
        self.assertEqual(len(self.owned(120)), 1)
        self.watch.owners = {"w1:p1": ["site"]}
        self.owned(10)
        self.watch.owners = {"gone-tab": ["site"]}
        self.assertEqual(len(self.owned(90)), 2)

    def test_one_that_came_back_while_nobody_could_be_told_is_told_again_later(self):
        self.watch.owners = {"a": ["first"]}
        self.assertEqual(len(self.owned(90)), 1)
        self.watch.owners = {"b": ["second"]}  # a is back, b is gone
        with mock.patch.object(rv, "coordinators", return_value=[]):
            self.owned(90)
        self.watch.owners = {"a": ["first"]}
        self.assertEqual(len(self.owned(90)), 2)

    def test_owners_are_looked_at_when_the_record_of_the_reading_is_broken(self):
        self.watch.owners = {"a": ["first"]}
        with mock.patch.object(self.watch, "wrong", side_effect=rv.sqlite3.DatabaseError("malformed")):
            self.assertEqual(len(self.owned(90)), 1)

    def test_quiet_while_all_is_well_or_nothing_was_started(self):
        self.assertEqual(self.look(20), [])
        self.path = Path(self.folder.name) / "none.db"
        self.watch.path = self.path
        self.now += 50 * rv.HOUR
        self.assertEqual(self.look(20), [])

    def test_a_dead_timer_is_told_once_and_again_after_it_ran(self):
        self.now += 2 * rv.HOUR
        self.assertEqual(self.look(5), [])  # the computer may just have woken
        told = self.look(20)
        self.assertEqual(len(told), 1)
        self.assertIn("no run has succeeded", told[0])
        self.assertEqual(self.store.waiting()[0]["session"], "s1")
        self.assertEqual(len(self.look(60)), 1)
        self.tick()
        self.look()
        self.now += 2 * rv.HOUR
        self.assertEqual(len(self.look(30)), 2)

    def test_a_failing_room_and_an_old_batch(self):
        self.server.rooms[DEV] = []
        self.server.broken[ZH] = 500
        self.tick(at_once=True)
        self.now += 13 * rv.HOUR
        self.tick()
        told = self.look(20)
        self.assertEqual(len(told), 1)
        self.assertIn("a room could not be read", told[0])
        self.assertIn("batch 1 has been open for 13 h", told[0])
        self.assertNotIn("#zh", told[0])

    def test_only_the_tabs_of_the_reading_are_told_and_the_alarm_waits_for_one(self):
        herdr, self.watch.herdr = self.watch.herdr, FakeHerdr()
        self.now += 2 * rv.HOUR
        self.assertEqual(self.look(60), [])
        self.watch.herdr = herdr
        self.assertEqual(len(self.look(5)), 1)

    def test_a_listener_that_never_ran_is_told_too(self):
        self.store = fr.Store(":memory:")
        herdr = FakeHerdr(agent(pane="w1:p1", session="s1"))
        self.tick(herdr, listener=False)
        self.tick(herdr, listener=False)
        self.assertIn("listen has not worked", herdr.typed[0][1])

    def test_nothing_that_breaks_here_reaches_the_listener(self):
        self.watch.path = Path(self.folder.name) / "broken.db"
        self.watch.path.write_bytes(b"no database at all, but a file of some length")
        self.watch.tick()
        self.assertTrue(any("DatabaseError" in line for line in self.lines))

    def test_the_timer_tells_of_a_silent_listener_once(self):
        herdr = FakeHerdr(agent(pane="w1:p1", session="s1"))
        self.store.set(alive=str(self.now))
        self.tick(herdr)
        self.now += rv.HOUR
        self.tick(herdr, listener=False)
        self.assertEqual(herdr.typed, [])
        self.tick(herdr, listener=False)
        self.tick(herdr, listener=False)
        self.assertEqual(len([text for _, text in herdr.typed if "listen has not worked" in text]), 1)


class CommandTests(Case):
    def test_from_start_to_done(self):
        cfg = fish_say.Config(bot_user_id=BOT, tz=UTC, review=rv.Settings())
        self.server.say("x")
        folder = Path(self.folder.name) / "state"

        def run(*words):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), mock.patch.object(fish_say, "load_config", lambda path: cfg), \
                    mock.patch.object(fish_say, "MatrixClient", lambda cfg: self.server), mock.patch.object(fr, "state_dir", lambda env=None: folder), \
                    mock.patch.object(fr, "Herdr", lambda: FakeHerdr()):
                fish_say.main(["review", *words])
            return out.getvalue()
        self.assertIn("not started", run())
        with self.assertRaisesRegex(SystemExit, "not started"):
            run("tick")
        self.assertIn("nothing was saved", run("tick", "--dry-run", "--now", "--since", "2026-12-30"))
        self.assertIn("not started", run("status"))
        run("start", "--since", "2026-12-30")
        with self.assertRaisesRegex(SystemExit, "already started"):
            run("start", "--since", "2026-12-30")
        self.assertIn("1 messages", run("tick", "--now"))
        self.assertIn("Open: batch 1", run())
        self.assertIn("│ Anna: x", run("show", "1"))
        self.assertIn("matrix.to", run("message", "1"))
        self.assertIn("is closed", run("done", "1", "--nothing", "R1"))


if __name__ == "__main__":
    unittest.main()
