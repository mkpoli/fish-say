"""A member allows a pull request nobody asked about."""

import contextlib
import io
import json
import subprocess
import unittest
from unittest import mock

from test_replies import BOT, COORD, IDS, ROOM
from test_votes import HEAD, MEMBER, REPO, SECOND, Base, edit, message, reaction, removal
import fish_allow as fa
import fish_replies as fr
import fish_votes as fv

TOOL, OTHER, ORDERED = "mkpoli/tool", "mkpoli/other", "mkpoli/ordered"


class Pages(fa.GitHub):
    def __init__(self):
        super().__init__(lambda *_, **__: None)
        self.pulls = [(REPO, 464), (REPO, 471), (TOOL, 12), (OTHER, 12), (ORDERED, 5), (REPO, 7)]
        self.merges, self.error, self.head_, self.at, self.same, self.down, self.now, self.forced = [], {}, HEAD, 0, False, False, "", 0

    def ours(self, settings):
        return frozenset({REPO, TOOL, OTHER, ORDERED})

    def open(self, settings):
        return [pull for pull in self.pulls if pull not in [entry[:2] for entry in self.merges]]

    def check(self, repo, number, settings):
        if (repo, number) in self.error:
            raise self.error[repo, number]
        return fv.Pull(self.head_, "main", "diff", ("a.js",), True)

    def state(self, repo, number):
        return "OPEN" if (repo, number) in self.open(None) else "MERGED"

    def head(self, repo, number):
        if self.down:
            raise fv.NotYet("down")
        return self.now or self.head_

    def replaced(self, repo, number):
        return self.forced

    def written(self, repo, commit):
        return self.at

    def carries(self, *_):
        return self.same

    def merge(self, repo, number, head):
        self.merges.append((repo, number, head))


class Allowing(Base):
    def make(self, **changes):
        super().make(**{"accounts": frozenset({"mkpoli"}), "active_days": 3, "by_hand": {ORDERED: "w9:p9"}, **changes})
        self.pages = Pages()
        self.allowed = self.listener.allowed = fa.Allowed(self.votes, self.pages, self.herdr)
        self.rule = "public"
        self.allowed._in_public = lambda room: self.rule == "public"

    def said(self, *events):
        start = len(self.client.sent)
        self.hear(*events)
        self.look()
        return [json.dumps(sent, ensure_ascii=False, default=str) for sent in self.client.sent[start:]]

    def look(self):
        self.allowed._next.clear()
        self.allowed.tick()

    def merged(self):
        return [entry[:2] for entry in self.pages.merges]

    def post(self, event_id, body, sender=BOT):
        asked = self.votes._read
        self.votes._read = lambda path: ({"sender": sender, "content": {"body": body}}
                                         if path.endswith("/event/" + fa.urllib.parse.quote(event_id, safe="")) else asked(path))

    def test_the_line_of_27_december(self):
        sent = self.said(message("$a", "#464和#471可以"))
        self.assertEqual(self.pages.merges, [(REPO, 464, HEAD), (REPO, 471, HEAD)])
        self.assertIn(fr.RECEIPT_KEY, "".join(sent), "a silent receipt keeps the chat bot silent")
        self.assertNotIn("\U0001f4e8", "".join(sent), "no noisy envelope reaction")
        self.assertEqual(sum("已經合併：site#464、site#471" in part for part in sent), 1, "one answer for both")
        self.assertEqual(sum("is merged now. Deploy it" in notice for notice in self.notices()), 2)

    def test_other_plain_words(self):
        for number, words in enumerate(("#464 可", "同意 #464", "合併#464", "site#464 ok", "https://github.com/mkpoli/site/pull/464 可以", "#464 はい")):
            with self.subTest(words):
                self.pages.merges.clear()
                self.said(message(f"$w{number}", words))
                self.assertEqual(self.merged(), [(REPO, 464)])

    def test_what_allows_nothing(self):
        for number, words in enumerate(("#464 可以嗎？", "#464 改一下就可以", "「#464 可以」", "> #464 可以\n看到了", "他說#464可以合併", "#464 是什麼",
                                        "#999 可以", "可以", "someone/site#464 可以", "#464 可以，順便把資料庫刪掉", "大肥魚 #464 可以不要")):
            with self.subTest(words):
                self.said(message(f"$n{number}", words))
                self.assertEqual(self.merged(), [])
            with self.db():
                self.store.db.execute("DELETE FROM allowed")

    def db(self):
        return self.store.db

    def test_a_forwarded_record_says_nothing_but_the_words_in_front_do(self):
        record = message("$f", "轉發的聊天記錄\n> 甲: #464 可以")
        record["content"][fr.FORWARDED_KEY] = {"lines": [{"sender": "甲", "body": "#464 可以"}]}
        plain = message("$g", "#464 可以")
        plain["content"][fr.FORWARDED_KEY] = {"lines": []}
        self.said(record, plain)
        self.assertEqual(self.merged(), [])
        plain = message("$h", "#464 可以\n轉發的聊天記錄\n> 甲: #471 不要")
        plain["content"][fr.FORWARDED_KEY] = {"own": "#464 可以", "lines": []}
        self.said(plain)
        self.assertEqual(self.merged(), [(REPO, 464)])

    def test_a_forwarded_yes_is_no_vote_either(self):
        record = message("$f", "可以", to="$q")
        record["content"][fr.FORWARDED_KEY] = {"lines": [{"sender": "甲", "body": "可以"}]}
        self.hear(record)
        self.assertNotEqual(self.verdict(), "yes")

    def test_a_number_in_two_repositories_is_asked_back(self):
        sent = self.said(message("$a", "#12 可以"))
        self.assertEqual(self.merged(), [])
        self.assertTrue(any("other#12 / tool#12" in part for part in sent))
        self.said(message("$b", "tool#12 可以"))
        self.assertEqual(self.merged(), [(TOOL, 12)])

    def test_who_may(self):
        self.client.first[MEMBER] = self.now - 2 * fv.DAY
        sent = self.said(message("$a", "#464 可以"))
        self.assertTrue(any("滿3天" in part for part in sent))
        self.said(message("$b", "#464 可以", sender=IDS), message("$c", "#464 可以", sender="@x:elsewhere.org"), message("$d", "#464 可以", sender=BOT))
        self.assertEqual(self.merged(), [])
        self.said(message("$e", "#464 可以", sender=SECOND))
        self.assertEqual(self.merged(), [(REPO, 464)])

    def test_only_public_rooms(self):
        self.rule = "invite"
        self.said(message("$a", "#464 可以"))
        self.assertEqual(self.merged(), [])

    def test_a_pull_request_with_a_question_is_left_to_the_vote(self):
        self.said(message("$a", "#7 #464 可以"))
        self.assertEqual(self.merged(), [(REPO, 464)])
        self.assertEqual(self.verdict(), "yes")

    def test_a_yes_to_a_question_taken_back(self):
        self.votes.withdraw(self.q)
        sent = self.said(message("$a", "可以", to="$q"))
        self.assertEqual(self.merged(), [(REPO, 7)])
        self.assertFalse(any("不算" in part for part in sent))

    def test_an_objection_stops_it(self):
        self.said(message("$a", "#464 不要", sender=SECOND))
        sent = self.said(message("$b", "#464 可以"))
        self.assertEqual(self.merged(), [])
        self.assertTrue(any("有人反對" in part for part in sent))
        self.assertTrue(any("The coordinator decides" in notice for notice in self.notices()))
        self.said(message("$c", "#471 不要"), message("$d", "#471 可以"))
        self.assertEqual(self.merged(), [(REPO, 471)], "the same person changed their mind")

    def test_an_objection_in_a_question_stays(self):
        self.hear(message("$a", "不要", to="$q", sender=SECOND))
        self.votes.move(self.q, "declined", "x")
        self.said(message("$b", "#7 可以"))
        self.assertEqual(self.merged(), [])

    def test_what_the_owner_keeps(self):
        self.pages.error[REPO, 464] = fv.OwnersOnly("a vote cannot approve changes to src/auth/x.ts")
        sent = self.said(message("$a", "#464 可以"))
        self.assertTrue(any("由殿下決定" in part for part in sent) and not any("src/auth" in part for part in sent))
        self.pages.error.clear()
        self.look()
        self.assertEqual(self.merged(), [])

    def test_one_that_is_not_ready_is_merged_when_it_is(self):
        self.pages.error[REPO, 464] = fv.VoteError("no independent review is recorded")
        self.said(message("$a", "#464 可以"))
        count = len(self.client.sent)
        self.look()
        self.assertEqual((len(self.client.sent), self.merged()), (count, []), "said once")
        self.pages.error[REPO, 464] = fv.NotYet("still checking")
        self.look()
        self.pages.error.clear()
        self.look()
        self.assertEqual(self.merged(), [(REPO, 464)])

    def test_the_member_and_the_tab_hear_what_it_waits_for(self):
        for number, (error, words) in enumerate((
                (fv.VoteError("no independent review is recorded: add"), "審查記錄"), (fv.VoteError("a check has failed"), "沒通過的檢查"),
                (fv.VoteError("no test has passed on the pull request: its test run was skipped"), "測試通過"), (fv.VoteError("the pull request has conflicts"), "合併衝突"),
                (fv.VoteError("review comments are still unresolved"), "審查意見"), (fv.VoteError("the pull request is not open and ready"), "整理好"))):
            with self.subTest(words):
                self.pages.error[REPO, 464] = error
                sent = self.said(message(f"$w{number}", "#464 可以"))
                self.assertEqual(sum(words in part for part in sent), 1)
                self.assertIn(str(error), self.notices()[-1])

    def test_checks_that_still_run(self):
        self.pages.error[REPO, 464] = fv.NotYet("GitHub is still checking the pull request")
        self.said(message("$a", "#464 可以"))
        count, start = len(self.notices()), len(self.client.sent)
        self.look()
        self.look()
        sent = [str(entry) for entry in self.client.sent[start:]]
        self.assertEqual((len(self.notices()) - count, len(sent)), (1, 1), "said once, after the first minute")
        self.assertIn("還在等檢查跑完", sent[0])
        self.pages.error[REPO, 464] = fv.VoteError("a check has failed")
        self.look()
        self.assertIn("a check has failed", self.notices()[-1])
        self.assertEqual(len(self.client.sent), start + 1, "the member reads one line")

    def test_another_version_needs_another_yes(self):
        self.pages.at = self.now + 10 ** 9
        sent = self.said(message("$a", "#464 可以"))
        self.assertEqual(self.merged(), [])
        self.assertTrue(any("又改過了" in part for part in sent))

    def test_a_new_commit_while_it_waits(self):
        for same, wanted in ((False, []), (True, [(REPO, 464)])):
            with self.subTest(same=same):
                self.make()
                self.pages.merge, merge = lambda *_: (_ for _ in ()).throw(fv.NotYet("busy")), self.pages.merge
                self.said(message(f"$a{same}", "#464 可以"))
                self.pages.merge, self.pages.head_, self.pages.same = merge, "b" * 40, same
                self.look()
                self.assertEqual(self.merged(), wanted)

    def test_a_yes_taken_back_or_reworded_in_time(self):
        self.pages.error[REPO, 464] = fv.NotYet("still checking")
        self.said(message("$a", "#464 可以"), removal("$a"))
        self.said(message("$b", "#464 可以"), edit("$b", "#464 先等等"))
        self.said(message("$c", "#464 可以"), edit("$c", "#471 可以"))
        self.pages.error.clear()
        self.look()
        self.assertEqual(self.merged(), [(REPO, 471)])

    def test_somebody_else_takes_no_objection_back(self):
        self.said(message("$a", "#464 不要", sender=SECOND), removal("$a", sender=MEMBER), message("$b", "#464 可以"))
        self.assertEqual(self.merged(), [])

    def test_a_repository_with_an_order_goes_to_its_tab(self):
        sent = self.said(message("$a", "ordered#5 可以"))
        self.assertEqual(self.merged(), [])
        self.assertTrue(any("會照那邊的順序合併" in part for part in sent))
        row = self.store.waiting()[-1]
        self.assertEqual((row["session"], row["coordinator"]), (COORD, 0))
        self.assertIn(f"merge-check {ORDERED}#5", row["notice"])

    def test_the_last_look_before_an_order_is_carried_out(self):
        def check():
            self.store.set(read_to=str(self.now + 1), voting="1")
            with mock.patch.object(fa, "GitHub", lambda: self.pages), contextlib.redirect_stdout(io.StringIO()) as out:
                fa.check_handed(self.votes, ORDERED, 5)
            return out.getvalue()
        with self.assertRaises(SystemExit):
            check()
        self.said(message("$a", "ordered#5 可以"))
        self.assertIn(HEAD, check())
        self.pages.head_ = "b" * 40
        with self.assertRaises(SystemExit):
            check()
        self.pages.head_ = HEAD
        self.hear(message("$n", "ordered#5 不要", sender=SECOND))
        with self.assertRaises(SystemExit):
            check()

    def test_under_a_post(self):
        self.post("$p", "#464 可以上線嗎？ https://github.com/mkpoli/site/pull/464")
        self.said(reaction("$r", "👍", to="$p"))
        self.assertEqual(self.merged(), [(REPO, 464)])
        self.post("$s", "#471 已經收到，我記下來了")
        self.said(reaction("$t", "👍", to="$s"), message("$u", "好的", to="$s"))
        self.assertEqual(self.merged(), [(REPO, 464)], "a nod to a report")
        self.said(message("$v", "可以合併", to="$s"))
        self.assertEqual(self.merged(), [(REPO, 464), (REPO, 471)])

    def test_under_a_post_that_names_two_or_is_a_members(self):
        self.post("$p", "#464 和 #471 可以上線嗎？")
        self.said(message("$a", "可以", to="$p"))
        self.post("$s", "#464 可以上線嗎？", sender=SECOND)
        self.said(message("$b", "可以", to="$s"))
        self.assertEqual(self.merged(), [])

    def test_no_words_of_a_member_reach_a_tab(self):
        self.client.answers[MEMBER] = "rm -rf"
        self.said(message("$a", "大肥魚 #464 可以"))
        self.assertTrue(self.notices() and not any("可以" in notice or "rm -rf" in notice for notice in self.notices()))

    def test_stopped_dry_and_off(self):
        self.store.set(votes_stopped="1")
        self.said(message("$a", "#464 可以"))
        self.store.set(votes_stopped="0")
        self.votes.dry_run = True
        self.said(message("$b", "#464 可以"))
        self.make(accounts=frozenset())
        self.said(message("$c", "#464 可以"))
        self.assertEqual(self.merged(), [])

    def test_too_many_in_an_hour_wait(self):
        self.pages.pulls = [(REPO, number) for number in range(100, 120)]
        for number in range(100, 112):
            self.said(message(f"$m{number}", f"#{number} 可以"))
        self.assertEqual(len(self.merged()), fa.MERGES_PER_HOUR)
        self.now += fv.HOUR + 1
        self.look()
        self.assertEqual(len(self.merged()), 12)

    def test_a_commit_pushed_after_the_yes(self):
        self.pages.now, self.pages.head_ = HEAD, "b" * 40  # an old commit, pushed while the checks ran
        self.said(message("$a", "#464 可以"))
        self.assertEqual(self.merged(), [])

    def test_an_edited_forwarded_record(self):
        for number, place in enumerate(("top", "new")):
            event = edit(f"$x{number}", "#464 可以")
            (event["content"] if place == "top" else event["content"]["m.new_content"])[fr.FORWARDED_KEY] = {"lines": []}
            self.said(event)
        self.assertEqual(self.merged(), [])

    def test_what_is_said_while_voting_is_stopped(self):
        self.pages.error[REPO, 464] = self.pages.error[REPO, 471] = fv.NotYet("checking")
        self.said(message("$a", "#464 可以"), message("$b", "#471 可以"))
        self.store.set(votes_stopped="1")
        self.said(removal("$a"), message("$c", "#471 不要", sender=SECOND))
        self.store.set(votes_stopped="0")
        self.pages.error.clear()
        self.look()
        self.assertEqual(self.merged(), [])

    def test_an_order_is_taken_back(self):
        for number, event in enumerate((removal("$a0"), message("$n", "ordered#5 不要", sender=SECOND))):
            with self.subTest(number):
                self.said(message(f"$a{number}", "ordered#5 可以"), )
                self.said(event)
                self.assertIn("Do not merge it", self.notices()[-1])
                self.assertIsNone(self.store.db.execute("SELECT 1 FROM allowed WHERE state='handed'").fetchone())

    def test_unread_messages_stop_what_waits(self):
        self.pages.error[REPO, 464] = fv.NotYet("checking")
        self.said(message("$a", "#464 可以"))
        self.listener._incomplete(ROOM)
        self.pages.error.clear()
        self.look()
        self.assertEqual(self.merged(), [])
        self.assertIn("could not be read", self.notices()[-1])

    def test_an_objection_deleted_by_its_writer(self):
        self.said(message("$a", "#464 不要", sender=SECOND), removal("$a", sender=SECOND), message("$b", "#464 可以"))
        self.assertEqual(self.merged(), [(REPO, 464)])

    def test_a_yes_that_cannot_be_looked_up_is_asked_for_again(self):
        self.pages.down = True
        sent = self.said(message("$a", "#464 可以"))
        self.assertTrue(any("再說一次" in part for part in sent))
        self.pages.down = False
        self.look()
        self.assertEqual(self.merged(), [])
        self.said(message("$b", "#464 可以"))
        self.assertEqual(self.merged(), [(REPO, 464)])

    def test_a_refusal_needs_no_look_up(self):
        self.pages.down, waiting = True, self.pages.open
        self.pages.open = lambda settings: (_ for _ in ()).throw(fv.NotYet("down"))
        self.said(message("$a", "#464 不要", sender=SECOND))
        self.pages.down, self.pages.open = False, waiting
        self.said(message("$b", "#464 可以"))
        self.assertEqual(self.merged(), [])

    def test_a_yes_heard_late_is_asked_for_again(self):
        late = message("$a", "#464 可以")
        late["origin_server_ts"] = self.now - 10 * 60_000
        self.listener.handle(ROOM, late)
        self.look()
        self.assertEqual(self.merged(), [])
        self.assertIn("再說一次", str(self.client.sent))

    def test_an_order_waits_for_a_question_asked_meanwhile(self):
        self.said(message("$a", "ordered#5 可以"))
        with mock.patch.object(self.votes, "read_up_to_now"), mock.patch.object(fa, "GitHub", lambda: self.pages), \
                mock.patch.object(fa.Allowed, "_asked_about", lambda *_: True), self.assertRaisesRegex(SystemExit, "question"):
            fa.check_handed(self.votes, ORDERED, 5)

    def test_a_yes_from_the_same_unread_stretch(self):
        self.listener._incomplete(ROOM)
        late = message("$a", "#464 可以")
        late["origin_server_ts"] = self.now - 1000
        self.listener.handle(ROOM, late)
        self.look()
        self.assertEqual(self.merged(), [])

    def test_a_yes_for_one_leaves_the_refusal_of_the_other(self):
        self.said(message("$a", "#12 不要"), message("$b", "tool#12 可以"), message("$c", "other#12 可以", sender=SECOND))
        self.assertEqual(self.merged(), [(TOOL, 12)])

    def test_one_of_two_is_closed_or_unclear(self):
        sent = self.said(message("$a", "#464 #999 #12 可以"))
        self.assertEqual(self.merged(), [(REPO, 464)])
        posts = [part for part in sent if "m.text" in part]
        self.assertEqual(len(posts), 1, "one answer")
        self.assertTrue(all(words in posts[0] for words in ("已經合併：site#464", "#999 現在沒有", "other#12 / tool#12")))

    def test_an_answer_that_could_not_be_posted_comes_later(self):
        send, self.votes._send = self.votes._send, lambda *_, **__: ""
        self.said(message("$a", "#464 可以"))
        self.votes._send = send
        start = len(self.client.sent)
        self.look()
        self.look()
        self.assertEqual(len(self.client.sent) - start, 1)

    def test_a_quoted_refusal_holds_nothing(self):
        self.said(message("$a", "「#464 不要」", sender=SECOND), message("$b", "#464 可以"))
        self.assertEqual(self.merged(), [(REPO, 464)])

    def test_commits_replaced_after_the_yes(self):
        self.pages.forced = self.now + 60_000
        self.said(message("$a", "#464 可以"))
        self.assertEqual(self.merged(), [])

    def test_a_newer_refusal_read_first(self):
        yes, no = message("$a", "#464 可以"), message("$b", "#464 不要")
        yes["origin_server_ts"], no["origin_server_ts"] = self.now - 2000, self.now - 1000
        self.listener.handle(ROOM, no)
        self.listener.handle(ROOM, yes)
        self.look()
        self.assertEqual(self.merged(), [])

    def test_a_refusal_while_the_list_of_repositories_is_out_of_reach(self):
        ours, self.pages.ours = self.pages.ours, lambda settings: (_ for _ in ()).throw(fv.NotYet("down"))
        self.said(message("$a", "tool#12 不要", sender=SECOND))
        self.pages.ours = ours
        self.said(message("$b", "tool#12 可以"))
        self.assertEqual(self.merged(), [])

    def test_a_deleted_edit(self):
        self.pages.error[REPO, 464] = fv.NotYet("checking")
        change = edit("$a", "#464 可以")
        self.said(message("$a", "看看"), change, removal(change["event_id"]))
        self.pages.error.clear()
        self.look()
        self.assertEqual(self.merged(), [])

    def test_a_refusal_with_a_note_to_leave_it_alone(self):
        self.said(message("$a", "#464 不要（魚不用看）", sender=SECOND), message("$c", "#471 可以（魚不用看）"), message("$b", "#464 可以"))
        self.assertEqual(self.merged(), [])

    def test_a_refusal_from_before_the_question(self):
        self.store.db.execute("INSERT INTO allowed(event_id,room_id,repo,number,account,lang,ts,state) VALUES('$o',?,'',7,?,'en',1,'no')", (ROOM, SECOND))
        self.hear(message("$a", "可以", to="$q"))
        self.assertEqual(self.verdict(), "no")
        self.hear(message("$b", "可以", to="$q", sender=SECOND))
        self.assertEqual(self.verdict(), "yes", "the same person changed their mind")

    def test_a_refusal_unasked_after_a_yes_or_a_settlement(self):
        self.post("$p", "#7 可以上線嗎？")
        self.now += 1000
        self.hear(message("$a", "可以", to="$q"))
        self.now += 1000
        self.hear(message("$b", "不要", to="$p"))
        self.assertEqual(self.verdict(), "no")
        self.now += 1000
        self.votes.move(self.q, "approved", "settled by the coordinator")
        self.assertNotEqual(self.verdict(), "no")
        self.now += 1000
        self.hear(message("$c", "不要", to="$p", sender=SECOND))
        self.assertEqual(self.verdict(), "no")

    def test_a_refusal_taken_back_before_the_question(self):
        self.votes.withdraw(self.q)
        self.pages.error[REPO, 7] = fv.NotYet("checking")
        self.said(message("$a", "#7 不要"), message("$b", "#7 可以"))
        with self.db():
            self.store.db.execute("UPDATE asks SET state='open'")
        self.look()
        self.assertEqual(self.store.db.execute("SELECT state FROM allowed WHERE event_id='$b'").fetchone()[0], "asked")
        self.assertEqual(self.votes.refusals(REPO, 7), [])

    def test_a_yes_under_a_post_that_cannot_be_looked_up(self):
        self.post("$p", "#464 可以上線嗎？")
        self.pages.down = True
        send, self.votes._send = self.votes._send, lambda *_, **__: ""
        self.said(message("$a", "可以", to="$p"))
        self.votes._send = send
        self.assertIn("再說一次", "".join(self.said()))
        self.assertEqual(self.said(), [])

    def test_languages(self):
        for text, language in (("可以", "zh-Hant"), ("合并", "zh-Hans"), ("はい", "ja"), ("좋아요", "ko"), ("được", "vi"), ("ok", "en"), ("👍", "zh-Hant")):
            with self.subTest(text):
                self.assertEqual(fa.language_of(text), language)
        self.assertEqual({frozenset(words) for words in fa._WAITS_FOR.values()}, {frozenset(code for _, code in fa._REASONS)})
        self.assertEqual({frozenset(words) for words in fa._SAY.values()}, {frozenset(fa._SAY["en"])})


class Merging(unittest.TestCase):
    def test_the_merge_names_the_commit_and_is_looked_up(self):
        commands, state = [], "MERGED"

        def run(command, **_):
            commands.append(command)
            return subprocess.CompletedProcess(command, 0, json.dumps({"state": state}), "")
        fa.GitHub(run).merge(REPO, 464, HEAD)
        self.assertEqual(commands[0], ["gh", "pr", "merge", "464", "-R", REPO, "--squash", "--match-head-commit", HEAD])
        state = "OPEN"
        with self.assertRaises(fv.NotYet):
            fa.GitHub(run).merge(REPO, 464, HEAD)

    def test_the_lists_leave_out_the_bots_and_strangers(self):
        def run(command, **_):
            found = ([{"nameWithOwner": name} for name in ("mkpoli/tool", "mkpoli/fish-bot", "mkpoli/matrix-relay-hub", "mkpoli/ids-bot")]
                     if command[1] == "repo" else [{"number": 1, "repository": {"nameWithOwner": name}} for name in ("mkpoli/tool", "mkpoli/private")])
            return subprocess.CompletedProcess(command, 0, json.dumps(found), "")
        settings = fv.Settings(server="x", accounts=frozenset({"mkpoli"}))
        self.assertEqual(fa.GitHub(run).open(settings), [("mkpoli/tool", 1)])


del Base
