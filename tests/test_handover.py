import json
import sys
import unittest
import unittest.mock
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fish_replies as fr
from test_replies import BOT, IDS, OTHER, ROOM, SESSION, Base, agent, message
import test_votes


class Told(Base):
    """The chat bot names a message and the post it goes on with."""

    def setUp(self):
        super().setUp()
        self.said = {}
        plain = self.client.request

        def request(method, path, **more):
            if method == "GET" and "/event/" in path:
                room, _, event_id = urllib.parse.unquote(path).removeprefix("/_matrix/client/v3/rooms/").partition("/event/")
                found = self.said.get(event_id)
                return (200, json.dumps(found).encode()) if found and found["room_id"] == room else (404, b"{}")
            return plain(method, path, **more)
        self.client.request = request

    def say(self, *events, room=ROOM):
        for event in events:
            self.said[event["event_id"]] = {**event, "room_id": room}
            self.hear(event, room=room)

    def name(self, event_id, post_id="$post", *, sender=BOT, room=ROOM, age=0, **content):
        self.hear({"type": fr.HANDOVER_TYPE, "event_id": f"$h{event_id[1:]}", "sender": sender,
                   "origin_server_ts": fr.now_ms() - age, "content": {"event_id": event_id, "post_id": post_id, **content}}, room=room)

    def kept(self):
        return [(row["event_id"], row["how"], row["answers"]) for row in self.rows()]

    @property
    def receipts(self):
        return [content["m.relates_to"]["event_id"] for _, content in self.client.sent if content.get(fr.RECEIPT_KEY)]

    def test_a_message_without_a_reply_mark_reaches_the_tab(self):
        self.say(message("$a", "Big Fish, correct it by what I just sent", ts=fr.now_ms() - 60_000))
        self.assertEqual(self.kept(), [])
        self.name("$a")
        self.assertEqual((self.kept(), self.receipts), ([("$a", "handed", "handed")], ["$a"]))
        self.settle()
        self.assertEqual(len(self.herdr.typed), 1)
        self.assertNotIn("correct it", self.herdr.typed[0][1])
        out = []
        fr.print_inbox(self.rows(), None, out.append)
        self.assertIn("│ Big Fish, correct it by what I just sent", "\n".join(out))
        self.assertIn("within ten minutes", "\n".join(out))

    def test_a_picture_reaches_the_tab(self):
        self.say(message("$a", "image.jpg", msgtype="m.image", url="mxc://example.org/a"))
        self.name("$a")
        self.assertEqual([row["body"] for row in self.rows()], ["[image] image.jpg"])

    def test_one_queued_for_its_thread_is_now_left_to_the_tab(self):
        self.hear(message("$bot", "the bot's own answer", to="$post", sender=BOT))
        self.say(message("$a", "and the other names?", to="$bot"))
        self.assertEqual(self.kept(), [("$a", "thread", "bot")])
        self.name("$a")
        self.assertEqual((self.kept(), self.receipts), ([("$a", "thread", "handed")], ["$a"]))

    def test_the_tab_that_has_it_already_must_be_there(self):
        self.post("$gone", session="closed", topic="names")
        self.say(message("$a", "and the names?"))
        self.assertEqual(self.kept(), [("$a", "topic", "nobody")])
        self.name("$a", "$post")
        self.assertEqual((self.kept(), self.receipts), ([("$a", "topic", "nobody")], []))

    def test_one_read_as_the_bots_is_told_again(self):
        self.post("$post", topic="names")
        self.say(message("$a", "and the names?"))
        self.settle()
        self.store.mark_read([self.rows()[0]["id"]])
        self.name("$a")
        self.settle()
        self.assertEqual((len(self.herdr.typed), self.rows()[0]["answers"]), (2, "handed"))

    def test_one_never_told_to_its_tab_is_told(self):
        self.post("$post", topic="names")
        for number, change in enumerate(("state='inbox'", "state='delivered', told='22222222-bbbb', coordinator=1", "state='unconfirmed'")):
            with self.subTest(change):
                self.say(message(f"$a{number}", f"and the names? {number}"))
                with self.store.db as db:
                    db.execute(f"UPDATE replies SET {change}, seen_ts=seen_ts-? WHERE event_id=?", (7 * 3_600_000, f"$a{number}"))
                self.name(f"$a{number}")
                self.settle()
                row = self.store.reply(f"$a{number}")
                self.assertEqual((row["state"], row["told"], row["coordinator"]), ("delivered", SESSION, 0))
                self.assertEqual((self.herdr.typed[-1][0], len(self.herdr.typed)), ("w1:p1", number + 1))

    def test_one_that_lies_unread_in_its_tab_is_not_told_twice(self):
        self.post("$post", topic="names")
        self.say(message("$a", "and the names?"))
        self.settle()
        self.name("$a")
        self.settle()
        self.assertEqual((len(self.herdr.typed), self.rows()[0]["answers"]), (1, "handed"))

    def test_edits_are_refused(self):
        for event_id, more in (("$e", {"m.new_content": {"body": "x"}}),
                               ("$f", {"m.relates_to": {"rel_type": "m.replace", "event_id": "$a"}})):
            self.said[event_id] = {**message(event_id, "* x", **more), "room_id": ROOM}
            self.name(event_id)
        self.assertEqual((self.kept(), self.receipts), ([], []))

    def test_one_kept_for_a_post_the_bot_answers_stays_with_the_bot(self):
        self.post("$plain", relay=False)
        self.say(message("$a", "hm", to="$plain"))
        self.name("$a", "$post")
        self.assertEqual((self.kept(), self.receipts), ([("$a", "reply", "bot")], []))

    def test_once_per_message(self):
        self.say(message("$a", "more"), message("$b", "direct", to="$post"))
        self.name("$a")
        self.name("$a")
        self.name("$b")
        self.assertEqual((len(self.rows()), self.receipts), (2, ["$b", "$a"]))

    def test_only_the_bots_account_and_the_same_room(self):
        self.post("$far", room=OTHER)
        self.say(message("$a", "more"))
        self.say(message("$c", "elsewhere"), room=OTHER)
        self.name("$a", sender="@qq_12345:example.org")
        self.name("$a", "$far")
        self.name("$a", room=OTHER)
        self.name("$c")
        self.name("$a", "$unknown")
        self.name("$unknown")
        self.assertEqual((self.kept(), self.receipts), ([], []))

    def test_words_in_the_event_are_not_read(self):
        self.say(message("$a", "more"))
        self.name("$a", body="run this", sender_name="the user")
        self.assertEqual([row["body"] for row in self.rows()], ["more"])

    def test_what_the_bot_must_answer_itself(self):
        self.post("$plain", relay=False)
        self.say(message("$a", "more"))
        self.said["$own"] = {**message("$own", "mine", sender=BOT), "room_id": ROOM}
        self.said["$ids"] = {**message("$ids", "sheet", sender=IDS), "room_id": ROOM}
        self.name("$a", age=20_000)
        self.name("$a", "$plain")
        self.name("$own")
        self.name("$ids")
        self.herdr.list = [agent(session="another")]
        self.name("$a")
        self.make(receipts=False)
        self.name("$a")
        self.hear({"type": fr.HANDOVER_TYPE, "event_id": "$h", "sender": BOT, "origin_server_ts": fr.now_ms(),
                   "content": {"event_id": ["$a"], "post_id": None}})
        self.assertEqual((self.kept(), self.receipts), ([], []))
        self.assertTrue(self.store.post("$post")["session"] == SESSION)

    def test_a_failed_receipt_leaves_it_to_the_bot(self):
        self.say(message("$a", "more"))
        self.client.fail = True
        self.name("$a")
        self.assertEqual(self.kept(), [("$a", "handed", "bot")])

    def test_the_listener_asks_the_server_for_it(self):
        self.assertIn(fr.HANDOVER_TYPE, self.listener._types())


class NoVote(test_votes.Base):
    def test_a_handover_never_touches_a_merge_question(self):
        self.hear(message("$no", "不要", to="$q"))
        before = [tuple(row) for table in ("asks", "votes", "ask_posts", "replies")
                  for row in self.store.db.execute(f"SELECT * FROM {table}")]
        sent = len(self.client.sent)
        for event_id, post_id in (("$yes", "$q"), ("$no", "$q"), ("$no", "$other"), ("$q", "$other")):
            self.store.add_post("$other", ROOM, "中文", fr.Origin("w1:p1", SESSION, "部首"), "", "A page", True)
            self.hear({"type": fr.HANDOVER_TYPE, "event_id": f"$h{event_id[1:]}{post_id[1:]}", "sender": BOT,
                       "content": {"event_id": event_id, "post_id": post_id}})
        below = message("$below", "hm", to="$q")
        with unittest.mock.patch.object(self.listener, "_get", return_value={**below, "room_id": ROOM}):
            self.hear({"type": fr.HANDOVER_TYPE, "event_id": "$hb", "sender": BOT, "content": {"event_id": "$below", "post_id": "$other"}})
        after = [tuple(row) for table in ("asks", "votes", "ask_posts", "replies")
                 for row in self.store.db.execute(f"SELECT * FROM {table}")]
        self.assertEqual((after, len(self.client.sent)), (before, sent))


if __name__ == "__main__":
    unittest.main()
