import argparse
import contextlib
import dataclasses
import datetime
import io
import types
from unittest import mock

from test_replies import BOT, IDS, ROOM, SESSION
from test_votes import MEMBER, OWNER, SECOND, Base, edit, message, reaction, removal
import fish_allow
import fish_directions as fd
import fish_replies as fr
import fish_votes as fv

HOUR = 60


class Opinions(Base):
    """A merge question in a room where the waiting time is on."""

    def setUp(self):
        super().setUp()
        self.make(consent_hours=4)

    def posts(self):
        return [path for path, _ in self.client.sent if "/send/m.room.message/" in path]

    def talk(self, hours, sender=SECOND):
        """Hours that pass with somebody speaking in each, about something else."""
        for number in range(hours):
            self.hear(message(f"$talk{self.now}{number}", "今天天氣", sender=sender))
            self.tick(HOUR)

    def test_an_opinion_in_favour_is_told_from_a_yes_and_from_thanks(self):
        for text in ("我覺得可以", "应该可以吧", "看起來不錯", "挺好", "很好", "感觉没问题", "比較合適", "looks good", "I think ok", "良さそう", "好看，谢谢"):
            self.assertEqual(fv.read_answer(text), "favour", text)
        for text in ("可以", "好的，謝謝", "ok", "👍"):
            self.assertEqual(fv.read_answer(text), "yes", text)
        for text in ("謝謝", "辛苦了 🎉", "Thank you!", "cảm ơn", "還謝謝", "這是什麼", "可以嗎", "我覺得可以嗎", "隨便", "準備加更多資料", "我看", "應該", "應該是", "我想好了", "我想好了，謝謝", "我看好了", "應該好了", "應該對", "好像是的"):
            self.assertEqual(fv.read_answer(text), "unclear", text)
        for text in ("我覺得不好", "看起來不行", "感覺還是不要"):
            self.assertEqual(fv.read_answer(text), "no", text)
        self.assertEqual(fv.read_answer("可以，但是顏色應該換"), "change")

    def test_it_decides_after_four_hours_of_talk_and_is_not_asked_back(self):
        self.hear(message("$a", "我覺得可以", to="$q"))
        self.assertEqual(self.posts(), [])
        self.talk(3)
        self.assertEqual(self.votes.ask(self.q)["state"], "open")
        self.talk(1)
        self.assertEqual(self.tick(1), "approved")
        self.assertIn("is approved", self.notices()[-1])

    def test_a_still_room_takes_four_times_as_long_and_the_night_counts_nothing(self):
        self.hear(message("$a", "我覺得可以", to="$q"))
        # The hour of the answer is one, the eleven to midnight a quarter each, the night nothing, and the hour from eight the last quarter.
        self.assertEqual(self.tick(12 * HOUR), "open")
        self.assertEqual(self.tick(8 * HOUR), "open")
        self.assertEqual(self.tick(HOUR - 5), "open")
        self.assertEqual(self.tick(10), "approved")
        self.assertEqual(self.posts(), [])

    def test_no_answer_at_all_never_decides(self):
        self.talk(12)
        self.tick((5 * 24 + 10) * HOUR)
        self.assertEqual(self.tick(2 * 24 * HOUR), "coordinator")
        self.assertEqual(self.verdict(), "open")

    def test_an_unclear_answer_alone_never_decides(self):
        self.hear(message("$a", "這是什麼", to="$q"))
        self.talk(6)
        self.assertEqual(self.votes.ask(self.q)["state"], "open")

    def test_an_objection_stops_it_before_and_after_the_time(self):
        self.hear(message("$a", "我覺得可以", to="$q"))
        self.talk(2)
        self.hear(message("$b", "不要", to="$q", sender=SECOND))
        self.talk(4)
        self.assertEqual(self.votes.ask(self.q)["state"], "open")
        self.hear(removal("$b", SECOND))
        self.talk(4)
        self.assertEqual(self.tick(1), "approved")
        self.hear(reaction("$c", "👎", sender=SECOND))
        self.assertEqual(self.tick(1), "open")

    def test_a_later_answer_starts_the_time_anew(self):
        self.hear(message("$a", "我覺得可以", to="$q"))
        self.talk(3)
        self.hear(message("$b", "挺好", to="$q", sender=SECOND))
        self.talk(3)
        self.assertEqual(self.tick(1), "open")
        self.talk(1)
        self.assertEqual(self.tick(1), "approved")

    def test_the_writer_going_back_on_it_ends_it(self):
        self.hear(message("$a", "我覺得可以", to="$q"))
        self.hear(edit("$a", "我再想想"))
        self.talk(8)
        self.assertEqual(self.votes.ask(self.q)["state"], "open")

    def test_a_newcomer_alone_decides_nothing(self):
        self.client.first[MEMBER] = self.now
        self.hear(message("$a", "我覺得可以", to="$q"))
        self.talk(8)
        self.assertEqual(self.votes.ask(self.q)["state"], "open")

    def test_a_clear_yes_decides_at_once_and_so_does_the_owner(self):
        self.hear(message("$a", "我覺得可以", to="$q"), message("$b", "可以", to="$q", sender=SECOND))
        self.votes.settings = dataclasses.replace(self.votes.settings, objection_minutes=0)
        self.assertEqual(self.tick(), "approved")
        self.hear(message("$c", "不要", to="$q", sender=OWNER))
        self.assertEqual(self.verdict(), "no")

    def test_the_pull_request_is_looked_at_as_for_any_yes(self):
        self.github.error = fv.VoteError("checks failed")
        self.hear(message("$a", "我覺得可以", to="$q"))
        self.talk(4)
        self.assertEqual(self.tick(1), "blocked")

    def test_switched_off_an_opinion_is_asked_about_as_before(self):
        self.make(consent_hours=0)
        self.hear(message("$a", "我覺得可以", to="$q"))
        self.assertEqual(len(self.posts()), 1)
        self.talk(8)
        self.assertEqual(self.votes.ask(self.q)["state"], "open")

    def test_only_members_make_an_hour_active(self):
        since = self.now
        for sender in (BOT, IDS):
            self.hear(message(f"$m{sender[1]}", "今天天氣", sender=sender))
        bridged = message("$bridged", "今天天氣")
        bridged["content"]["com.beeper.per_message_profile"] = {"id": "x", "displayname": "Helper (bot)"}
        self.hear(bridged)
        end = since + fv.HOUR
        self.assertEqual(fv.active_hours(self.store.db, ROOM, since, end, self.settings), 0.25)
        self.hear(message("$m", "今天天氣"))
        self.assertEqual(fv.active_hours(self.store.db, ROOM, since, end, self.settings), 1)
        self.assertEqual(fv.active_hours(self.store.db, "!other:x", since, end, self.settings), 0.25)


    def again(self, same):
        """The question asked anew, with another change or the same."""
        self.github.same = same
        newer = self.question("$q2", diff="diff" if same else "other")
        return newer

    def test_an_objection_reworded_after_the_change_became_another_lets_nothing_through(self):
        newer = self.again(False)
        self.hear(message("$a", "#7 不要", to="$q"))
        self.hear(edit("$a", "looks good"))
        self.talk(8)
        self.assertNotEqual(self.votes.ask(newer)["state"], "approved")

    def test_a_quotation_that_fits_two_postings_lets_nothing_through(self):
        newer = self.again(False)
        with mock.patch.object(self.votes, "_fits", lambda quoted: {self.q, newer}):
            asks, value = self.votes._quoted("新的頁面", "favour", ("open",))
        self.assertEqual(([ask["id"] for ask in asks], value), ([newer], "unclear"))

    def test_as_many_people_are_needed_as_for_a_yes(self):
        self.make(consent_hours=4, yes_needed=2)
        self.hear(message("$a", "可以", to="$q"))
        self.talk(6, sender=MEMBER)
        self.assertEqual(self.votes.ask(self.q)["state"], "open")
        self.hear(message("$b", "我覺得可以", to="$q", sender=SECOND))
        self.talk(4)
        self.assertEqual(self.tick(1), "approved")

    def test_the_time_runs_anew_from_the_end_of_an_objection(self):
        self.hear(message("$a", "我覺得可以", to="$q"), message("$b", "不要", to="$q", sender=SECOND))
        self.talk(5)
        self.hear(removal("$b", SECOND))
        self.assertEqual(self.tick(1), "open")
        self.talk(3)
        self.assertEqual(self.tick(1), "open")
        self.talk(2)
        self.assertEqual(self.tick(1), "approved")

    def test_an_older_objection_read_late_is_kept_beside_an_opinion(self):
        old = message("$old", "#7 不要")
        old["origin_server_ts"] = self.now + 10
        self.now += 60_000
        self.hear(message("$a", "looks good", to="$q"))
        self.client.earlier = [old]
        self.votes.catch_up(self.listener._name)
        self.assertEqual(self.verdict(), "no")

    def test_an_objection_outside_the_question_taken_back_starts_the_time_anew(self):
        self.hear(message("$a", "我覺得可以", to="$q"))
        allowed = fish_allow.Allowed(self.votes, mock.Mock(), self.herdr)
        allowed._against({("", 7)}, ROOM, "$no", SECOND, "zh-Hant", self.now, "")
        self.assertEqual(self.verdict(), "no")
        self.now += 7 * fv.HOUR  # nobody looked meanwhile
        allowed._take_back("$no", SECOND)
        self.assertEqual(self.tick(1), "open")
        self.talk(4)
        self.assertEqual(self.tick(2), "approved")

    def test_a_reworded_yes_starts_the_time_anew(self):
        self.make(consent_hours=4, yes_needed=2)
        self.hear(message("$a", "可以", to="$q"), message("$b", "挺好", to="$q", sender=SECOND))
        self.talk(3)
        self.hear(edit("$a", "好的，謝謝"))
        self.talk(2)
        self.assertEqual(self.votes.ask(self.q)["state"], "open")
        self.talk(2)
        self.assertEqual(self.tick(1), "approved")

    def test_going_back_to_an_earlier_wording_is_a_change_too(self):
        self.make(consent_hours=4, yes_needed=2)
        self.hear(message("$a", "可以", to="$q"), message("$b", "挺好", to="$q", sender=SECOND))
        self.talk(2)
        self.hear(edit("$a", "好的，謝謝"))
        self.talk(3)
        self.hear(edit("$a", "可以"))
        self.talk(2)
        self.assertEqual(self.tick(1), "open")

    def test_second_thoughts_that_name_the_number_end_an_opinion(self):
        self.hear(message("$a", "looks good", to="$q"))
        self.talk(3)
        self.hear(message("$b", "#7 我再想想"))
        self.talk(6)
        self.assertEqual(self.tick(1), "open")

    def test_second_thoughts_count_before_enough_people_agree(self):
        self.make(consent_hours=4, yes_needed=2)
        self.hear(message("$a", "looks good", to="$q"), message("$b", "#7 我再想想"), message("$c", "looks good", to="$q", sender=SECOND))
        self.talk(6)
        self.assertEqual(self.tick(1), "open")

    def test_second_thoughts_in_the_thread_count(self):
        self.hear(message("$a", "looks good", to="$q"))
        later = message("$b", "我再想想")
        later["content"]["m.relates_to"] = {"rel_type": "m.thread", "event_id": "$q", "is_falling_back": True, "m.in_reply_to": {"event_id": "$q"}}
        self.hear(later)
        self.talk(6)
        self.assertEqual(self.tick(1), "open")

    def test_second_thoughts_written_while_nobody_listened_count_and_are_taken_once(self):
        old = [message("$a", "#7 looks good"), message("$b", "#7 我再想想")]
        for number, event in enumerate(old):
            event["origin_server_ts"] = self.now + 1000 * (number + 1)
        self.now += 60_000
        self.client.earlier = old
        self.votes.catch_up(self.listener._name)
        self.assertEqual([vote["value"] for vote in self.votes.votes(self.q)], ["favour", "unclear"])
        self.hear(message("$c", "looks good", to="$q"))
        self.votes.catch_up(self.listener._name)
        self.assertEqual([vote["value"] for vote in self.votes.votes(self.q)], ["favour", "unclear", "favour"])
        self.assertEqual(self.posts(), [])
        self.talk(5)
        self.assertEqual(self.tick(2), "approved")

    def test_what_was_said_in_the_thread_while_nobody_listened_counts_against(self):
        for words, verdict in (("我再想想", "open"), ("不要", "no"), ("可以", "open")):
            with self.subTest(words):
                self.setUp()
                named, later = message("$a", "#7 looks good"), message("$b", words)
                later["content"]["m.relates_to"] = {"rel_type": "m.thread", "event_id": "$q", "is_falling_back": True,
                                                    "m.in_reply_to": {"event_id": "$other"}}
                named["origin_server_ts"], later["origin_server_ts"] = self.now + 1000, self.now + 2000
                self.now += 60_000
                self.client.earlier = [named, later]
                self.votes.catch_up(self.listener._name)
                self.votes.catch_up(self.listener._name)
                self.assertEqual(len(self.votes.votes(self.q)), 1 if words == "可以" else 2)
                self.assertEqual(self.verdict(), verdict)
                self.talk(6)
                self.assertEqual(self.tick(1), "approved" if words == "可以" else "open")

    def test_what_follows_a_clear_yes_leaves_it(self):
        self.hear(message("$a", "可以", to="$q"))
        self.votes.settings = dataclasses.replace(self.votes.settings, objection_minutes=0)
        self.assertEqual(self.tick(), "approved")
        self.hear(message("$b", "#7 截圖在這裏"))
        self.assertEqual(self.tick(1), "approved")

    def test_thanks_and_talk_of_others_do_not_undo_an_approval(self):
        self.hear(message("$a", "looks good", to="$q"))
        self.talk(4)
        self.assertEqual(self.tick(1), "approved")
        self.hear(message("$b", "#7 謝謝！"), message("$c", "#7 這裏有一個字", sender=SECOND))
        self.assertEqual(self.tick(1), "approved")
        self.hear(message("$d", "#7 我再想想"))
        self.assertEqual(self.tick(1), "open")

    def test_talk_of_others_about_the_number_gives_more_time(self):
        self.hear(message("$a", "looks good", to="$q"))
        self.talk(3)
        self.hear(message("$b", "#7 這裏有一個字", sender=SECOND))
        self.talk(3)
        self.assertEqual(self.tick(1), "open")
        self.talk(1)
        self.assertEqual(self.tick(2), "approved")

    def test_an_opinion_may_name_the_number(self):
        self.hear(message("$a", "#7 looks good"))
        self.talk(3)
        self.hear(message("$b", "#7 挺好", sender=SECOND))
        self.talk(3)
        self.assertEqual(self.tick(1), "open")
        self.talk(1)
        self.assertEqual(self.tick(1), "approved")

    def test_switched_off_an_opinion_with_the_number_is_talk(self):
        self.make(consent_hours=0)
        self.hear(message("$a", "#7 looks good"))
        self.assertEqual(self.votes.votes(self.q), [])

    def test_an_opinion_deleted_by_a_moderator_no_longer_counts(self):
        self.hear(message("$a", "我覺得可以", to="$q"))
        self.hear(removal("$a", "@moderator:example.org"))
        self.talk(8)
        self.assertEqual(self.votes.ask(self.q)["state"], "open")

    def test_a_bot_known_by_its_name_in_the_room_is_no_talk(self):
        self.client.answers["@helper:example.org"] = "Helper (bot)"
        since = self.now
        self.hear(message("$h", "今天天氣", sender="@helper:example.org"))
        self.assertEqual(fv.active_hours(self.store.db, ROOM, since, since + fv.HOUR, self.settings), 0.25)

    def test_the_night_begins_within_an_hour_where_the_time_zone_says_so(self):
        india = dataclasses.replace(self.settings, utc_offset_hours=5.5)
        start = self.now // fv.DAY * fv.DAY + 18 * fv.HOUR  # 23:30 there
        self.assertEqual(fv.active_hours(self.store.db, ROOM, start, start + fv.HOUR, india), 0.125)

    def test_a_long_wait_comes_to_its_end(self):
        slow = dataclasses.replace(self.settings, quiet_from=20, quiet_until=8)
        self.assertGreaterEqual(fv.active_hours(self.store.db, ROOM, self.now, self.now + 40 * fv.DAY, slow), 100)


class Data(Base):
    """An answer about something other than a merge."""

    def setUp(self):
        super().setUp()
        self.make(consent_hours=4)
        self.hear(message("$answer", "A分 吧"))
        self.client.said["$answer"] = {"body": "A分 吧"}
        patches = (mock.patch.object(fv.Settings, "load", lambda *_: self.settings), mock.patch.object(fr, "Store", lambda _: self.store),
                   mock.patch.object(fr, "origin_of", lambda *_: fr.Origin("w1:p1", SESSION, "部首")), mock.patch.object(fd, "_place", self.place))
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.at = self.now
        self.room = ROOM

    def place(self, client, own, event_id, room):
        return self.room, self.at

    def run_it(self, number=None, **given):
        args = argparse.Namespace(**{"direction": number, "room": None, "event": None, "what": None, "notify_tab": None, "all": False,
                                     "done": False, "drop": False, **given})
        cfg = types.SimpleNamespace(tz=datetime.timezone.utc, bot_user_id=BOT)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            fd.cmd_direction(args, cfg, lambda: self.client, lambda client, spec: ROOM)
        return out.getvalue()

    def pass_hours(self, hours):
        self.now += hours * fv.HOUR
        fd.tick(self.store, self.settings)

    def state(self):
        return fd.Directions(self.store.db).get(1)["state"]

    def test_the_tab_is_told_once_when_the_time_is_over(self):
        self.assertIn("0.0 of 4 active hours", self.run_it(room="zh", event="$answer", what="split the two"))
        self.pass_hours(12)
        self.assertEqual(self.notices(), [])
        with self.assertRaises(SystemExit):
            self.run_it(1, done=True)
        self.pass_hours(13)
        self.pass_hours(1)
        self.assertEqual(len(self.notices()), 1)
        self.assertIn("direction 1", self.notices()[0])
        self.assertNotIn("split the two", self.notices()[0])
        self.run_it(1, done=True)
        self.assertEqual(self.state(), "done")
        self.assertEqual(self.run_it(), "")
        self.assertIn("split the two", self.run_it(all=True))
        with self.assertRaises(SystemExit):
            self.run_it(1, drop=True)

    def test_another_direction_starts_the_time_anew(self):
        self.run_it(room="zh", event="$answer", what="split the two")
        self.pass_hours(25)
        self.at = self.now
        self.assertIn("keep them together", self.run_it(1, room="zh", event="$later", what="keep them together"))
        self.assertEqual(self.state(), "waiting")
        self.pass_hours(12)
        self.assertEqual(len(self.notices()), 1)
        self.pass_hours(13)
        self.assertEqual(len(self.notices()), 2)

    def test_an_answer_given_while_the_time_was_counted_is_not_told_as_over(self):
        self.run_it(room="zh", event="$answer", what="split the two")
        count = fv.active_hours

        def meanwhile(*args):
            passed = count(*args)
            (found := fd.Directions(self.store.db)).again(found.get(1), "$later", self.now, "")
            return passed
        with mock.patch.object(fv, "active_hours", meanwhile):
            self.pass_hours(25)
        self.assertEqual((self.state(), self.notices()), ("waiting", []))

    def test_one_changed_meanwhile_is_not_closed(self):
        self.run_it(room="zh", event="$answer", what="split the two")
        self.pass_hours(25)
        found = fd.Directions(self.store.db)
        row = found.get(1)
        found.again(row, "$later", self.now, "")
        with self.assertRaises(SystemExit):
            found.close(row, "done")
        self.assertEqual(self.state(), "waiting")
        found.close(found.get(1), "dropped")
        with self.assertRaises(SystemExit):
            found.again(row, "$last", self.now, "")
        self.assertEqual(self.state(), "dropped")

    def test_a_fault_here_does_not_stop_the_listener(self):
        said = []
        self.listener.say = said.append
        with mock.patch.object(fd, "tick", side_effect=fr.SchemaError("table directions lacks since")), \
                mock.patch.object(self.listener, "cycle"), mock.patch.object(self.votes, "catch_up", return_value=True):
            self.listener.run(once=True)
        self.assertTrue(any("directions" in line for line in said), said)

    def test_what_is_refused(self):
        for given in ({"event": "$answer", "what": "x"}, {"event": "$answer", "room": "zh"}):
            with self.assertRaises(SystemExit):
                self.run_it(**given)
        self.run_it(room="zh", event="$answer", what="x")
        with self.assertRaises(SystemExit):
            self.run_it(room="zh", event="$answer", what="y")
        self.room = "!other:x"
        with self.assertRaises(SystemExit):
            self.run_it(1, room="ja", event="$later")
        self.settings = dataclasses.replace(self.settings, consent_hours=0)
        with self.assertRaises(SystemExit):
            self.run_it()

    def test_switched_off_nobody_is_told(self):
        self.run_it(room="zh", event="$answer", what="x")
        self.settings = dataclasses.replace(self.settings, consent_hours=0)
        self.pass_hours(100)
        self.assertEqual(self.notices(), [])
