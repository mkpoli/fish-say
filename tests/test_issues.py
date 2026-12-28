import concurrent.futures
import json
import re
import subprocess
import time
import sys
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parents[1])]
import state_folder  # noqa: F401
import fish_issues as fi
import fish_replies as fr
from test_replies import BOT, IDS, ROOM, Base, message


class FakeGitHub:
    def __init__(self):
        self.made, self.fail, self.lost = [], 0, 0

    def find(self, repo, mark, since):
        return next((n for n, (r, _, body) in enumerate(self.made, 1) if r == repo and mark in body), 0)

    def comment(self, place, body):
        return self.open(place, "", body)

    def open(self, repo, title, body):
        if self.fail:
            self.fail -= 1
            raise fi.GhError("HTTP 502")
        self.made.append((repo, title, body))
        if self.lost:
            self.lost -= 1
            raise fi.GhError("TimeoutExpired")
        return len(self.made)


class Commands(unittest.TestCase):
    """What is asked of `gh` for a comment."""

    def run_with(self, *answers):
        self.calls, answers = [], list(answers)

        def run(args, **more):
            self.calls.append((args[1:], more["input"]))
            code, out = answers.pop(0)
            return subprocess.CompletedProcess(args, code, out if not code else "", out if code else "")
        return fi.GitHub(run)

    def test_the_issue_is_looked_at_before_the_comment(self):
        github = self.run_with((0, '{"number": 12, "html_url": "https://github.com/A/ids/issues/12"}'), (0, '{"id": 77}'))
        self.assertEqual(github.comment("a/ids#12", "text"), 77)
        self.assertEqual(self.calls[0][0], ["api", "repos/a/ids/issues/12"])
        self.assertIn("repos/a/ids/issues/12/comments", self.calls[1][0])
        self.assertEqual(json.loads(self.calls[1][1]), {"body": "text"})

    def test_a_missing_or_locked_issue_and_a_pull_request_are_refused(self):
        for answer in ((1, "gh: Not Found (HTTP 404)"), (0, '{"locked": true}'), (0, '{"pull_request": {}}'), (0, '{"state": "closed"}'),
                       (0, '{"number": 3, "html_url": "https://github.com/a/other/issues/3"}')):
            with self.subTest(answer=answer), self.assertRaises(fi.Refused):
                self.run_with(answer).comment("a/ids#12", "text")
        with self.assertRaises(fi.GhError):
            self.run_with((1, "HTTP 502")).comment("a/ids#12", "text")

    def test_a_comment_is_found_by_its_mark(self):
        github = self.run_with((0, '[[{"id": 5, "body": "x"}, {"id": 6, "body": "x MARK"}]]'))
        self.assertEqual(github.find("a/ids#12", "MARK", 1_798_000_000_000), 6)
        self.assertIn("repos/a/ids/issues/12/comments?since=", self.calls[0][0][-1])


class AtOnce:
    """Runs the work of the other thread in place."""

    def submit(self, work, *args):
        done = concurrent.futures.Future()
        try:
            done.set_result(work(*args))
        except Exception as error:
            done.set_exception(error)
        return done


class Opening(Base):
    def setUp(self):
        super().setUp()
        self.github, self.member = FakeGitHub(), "allen"
        self.issues = fi.Issues(self.store, fi.Settings(frozenset({"a/site", "a/ids"})), self.client, bot_id=BOT, github=self.github,
                                excluded=re.compile("secret project"), name=lambda room, event: self.member,
                                writer=lambda room, event: self.writer(event), say=self.lines.append, pool=AtOnce())
        self.listener.issues = self.issues

    def writer(self, event_id):
        return "@allen:example.org"

    def ask(self, event_id="$m", repo="a/ids", title="Card shows the wrong part", body="## Goal\n\n\nFix it.", *, sender=BOT, age=0):
        self.hear({"type": fr.ISSUE_TYPE, "event_id": "$ask", "sender": sender, "origin_server_ts": fr.now_ms() - age,
                   "content": {"event_id": event_id, "repo": repo, "title": title, "body": body}})
        self.work()

    def work(self):
        for _ in range(4):
            self.issues.tick()

    def answers(self):
        return [content for path, content in self.client.sent if fr.ISSUE_STATE_TYPE in path]

    def soon(self):
        with self.store.db:
            self.store.db.execute("UPDATE issues SET next=0, tell=0")

    def test_it_is_opened_in_the_named_repository_and_answered(self):
        self.ask()
        repo, title, body = self.github.made[0]
        self.assertEqual((repo, title), ("a/ids", "Card shows the wrong part"))
        self.assertTrue(body.startswith("## Goal\n\n\nFix it.\n"))
        answer = self.answers()[0]
        self.assertEqual((answer["event_id"], answer["state"], answer["number"], answer["url"]),
                         ("$m", "opened", 1, "https://github.com/a/ids/issues/1"))

    def test_the_same_request_again_only_repeats_the_answer(self):
        self.ask()
        self.ask(title="Other words")
        self.assertEqual(len(self.github.made), 1)
        self.assertEqual([answer["number"] for answer in self.answers()], [1, 1])

    def test_a_comment_is_written_on_the_named_issue_once(self):
        self.github.lost = 1
        self.ask(repo="a/ids#12", title="Comment on #12", body="A member adds this.")
        self.soon()
        self.work()
        ((place, _, body),) = self.github.made
        self.assertEqual(place, "a/ids#12")
        self.assertTrue(body.startswith("A member adds this.\n"))
        answer = self.answers()[-1]
        self.assertEqual((answer["repo"], answer["state"], answer["number"], answer["url"]),
                         ("a/ids#12", "opened", 12, "https://github.com/a/ids/issues/12#issuecomment-1"))

    def test_a_comment_elsewhere_or_with_a_name_is_refused(self):
        self.ask(repo="stranger/repo#1")
        self.ask(repo="a/ids#2", body="Allen asked for it")
        self.ask(repo="a/ids#0")
        self.assertEqual([answer["state"] for answer in self.answers()], ["refused", "refused"])
        self.assertEqual(self.github.made, [])

    def test_one_message_may_need_two_repositories(self):
        self.ask()
        self.ask(repo="a/site")
        self.assertEqual([made[0] for made in self.github.made], ["a/ids", "a/site"])

    def test_nobody_else_can_ask(self):
        for sender in ("@member:example.org", IDS):
            self.ask(sender=sender)
        self.ask(age=8 * fi.DAY)
        self.assertEqual((self.github.made, self.answers()), ([], []))

    def test_another_repository_is_refused_and_nothing_is_opened_elsewhere(self):
        self.ask(repo="stranger/repo")
        self.assertEqual(self.github.made, [])
        self.assertEqual((self.answers()[0]["state"], self.answers()[0]["repo"]), ("refused", "stranger/repo"))

    def test_private_things_are_refused_and_better_words_are_taken(self):
        for text in ("Allen asked for it", "by @someone:example.org", "mail me@example.org", f"see {Path.home()}/x",
                     "about the secret project", "ghp_abcdefghijklmnopqrstu", "", "x" * (fi.MAX_BODY + 5)):
            with self.subTest(text=text[:20]):
                self.ask(body=text)
                self.assertEqual(self.answers()[-1]["state"], "refused")
        self.assertEqual(self.github.made, [])
        self.ask(body="A challenge a member found")
        self.assertEqual(self.answers()[-1]["state"], "opened")

    def test_a_bridged_account_never_reaches_the_issue(self):
        self.ask(body="from @qq_12345:example.org")
        self.assertNotIn("12345", str(self.github.made))

    def test_nobody_is_called_on_github(self):
        self.ask(title="For @team", body="@octocat and `@types/node`\n```\n@keep\n```\n@org/people")
        _, title, body = self.github.made[0]
        self.assertEqual(title, "For team")
        self.assertTrue(body.startswith("octocat and `@types/node`\n```\n@keep\n```\norg/people"))

    def test_a_failure_is_tried_again_and_told_at_the_end(self):
        self.github.fail = 1
        self.ask()
        self.assertEqual((self.github.made, self.answers()), ([], []))
        self.soon()
        self.work()
        self.assertEqual(self.answers()[-1]["state"], "opened")
        self.github.fail = 99
        self.ask("$n")
        for _ in range(fi.MAX_TRIES + 1):
            self.soon()
            self.work()
        self.assertEqual(self.answers()[-1]["state"], "failed")

    def test_an_issue_whose_answer_was_lost_is_found_again(self):
        for at, fails in enumerate((0, fi.MAX_TRIES - 1)):
            self.github.fail, self.github.lost = fails, 1
            self.ask(f"$m{at}")
            for _ in range(fi.MAX_TRIES + 1):
                self.soon()
                self.work()
            self.assertEqual(len(self.github.made), at + 1)
            self.assertEqual((self.answers()[-1]["state"], self.answers()[-1]["number"]), ("opened", at + 1))

    def test_a_refusal_in_between_does_not_forget_an_issue(self):
        self.github.lost = 1
        self.ask()
        every, self.issues.settings = self.issues.settings, fi.Settings(frozenset({"a/site"}))
        self.soon()
        self.work()
        self.issues.settings = every
        self.ask()
        self.soon()
        self.work()
        self.assertEqual((len(self.github.made), self.answers()[-1]["number"]), (1, 1))

    def test_a_stop_right_after_sending_does_not_open_twice(self):
        self.issues._finish = mock.Mock(side_effect=KeyboardInterrupt)
        with self.assertRaises(KeyboardInterrupt):
            self.ask()
        again = fi.Issues(self.store, self.issues.settings, self.client, bot_id=BOT, github=self.github, name=self.issues.name,
                          writer=self.issues.writer, pool=AtOnce())
        for _ in range(3):
            again.tick()
        self.assertEqual((len(self.github.made), self.answers()[-1]["number"]), (1, 1))

    def test_a_github_that_stays_away_is_told_once_and_asked_on(self):
        self.github.find, kept = mock.Mock(side_effect=fi.GhError("FileNotFoundError")), self.github.find
        self.github.fail = 1
        self.ask()
        for _ in range(fi.MAX_TRIES + 3):
            self.soon()
            self.work()
        self.assertEqual([answer["state"] for answer in self.answers()], ["failed"])
        self.assertIn("tried again", self.answers()[0]["why"])

    def test_a_long_hostile_text_is_read_quickly(self):
        self.listener.issues.excluded = None
        for text in ("Ａ" + "a" * 5997 + "\\@" + "b" * 5999 + "*", "<a" * 6000, "[" * 12000, "[a](" * 3000, "@a=" * 4000, "&amp;" * 2400, "/home" * 2400, "a@a." * 3000,
                     "!`" * 6000, "<!--" * 3000, "a_" * 6000, "@" * 12000):
            start = time.monotonic()
            fr.private_text(text), fi.names("allen", text), fi.names("王", text), fi.plain_mentions(text), fi._COMMENT_RE.sub("", text)
            with self.subTest(text=text[:12]):
                self.assertLess(time.monotonic() - start, 0.5)

    def test_a_single_pass_waits_for_its_answer(self):
        self.issues.pool = concurrent.futures.ThreadPoolExecutor(1)
        self.hear({"type": fr.ISSUE_TYPE, "event_id": "$ask", "sender": BOT, "origin_server_ts": fr.now_ms(),
                   "content": {"event_id": "$m", "repo": "a/ids", "title": "t", "body": "b"}})
        self.hear({"type": fr.ISSUE_TYPE, "event_id": "$ask2", "sender": BOT, "origin_server_ts": fr.now_ms(),
                   "content": {"event_id": "$n", "repo": "a/ids", "title": "t", "body": "b"}})
        self.issues.tick()
        self.issues.finish()
        self.assertEqual([(answer["event_id"], answer["state"]) for answer in self.answers()], [("$m", "opened"), ("$n", "opened")])

    def test_an_answer_that_did_not_arrive_is_sent_later(self):
        self.github.find = mock.Mock(side_effect=fi.GhError("x"))
        self.github.fail = 1
        self.ask()
        self.client.fail = True
        for _ in range(fi.MAX_TRIES + 2):
            self.soon()
            self.work()
        self.assertEqual(self.answers(), [])
        self.client.fail = False
        self.soon()
        self.work()
        self.assertEqual([answer["state"] for answer in self.answers()], ["failed"])

    def test_a_mark_in_a_text_is_taken_out(self):
        self.ask(body="x <!-- from-chat 12345678901234567890 --> y <!-- open")
        self.assertEqual(self.github.made[0][2].count("<!--"), 1)
        self.assertNotIn("1234567890", self.github.made[0][2])

    def test_a_list_that_changed_holds_for_waiting_requests(self):
        self.github.fail = 1
        self.ask()
        self.issues.settings = fi.Settings(frozenset({"a/site"}))
        self.soon()
        self.work()
        self.assertEqual((self.github.made, self.answers()[-1]["state"]), ([], "refused"))

    def test_disguised_private_things_are_seen(self):
        for text in ("A&#108;len", "A<!--x-->llen said", "a\u200bllen", "**al**len", "ａｌｌｅｎ", "me&#64;example.org", "me%40example.org", "ghp&#95;abcdefghijklmnop",
                     "&#64;q&#113;_12345&#58;example.org", "secret&#32;project", "/tmp/private-notes.txt", "C:\\Users\\someone\\x.txt", "~/notes",
                     "[Al](https://example.org)len asked", "[al][x]len", "/var/lib/x/notes.txt", "/etc/company.conf",
                     "[a member](https://matrix.to/#/%40someone%3Aexample.org)", "<a href='https://matrix.to/#/@someone:example.org'>x</a>",
                     "https://matrix.to/#/%40someone%3Aexample.org", "allen老师说"):
            with self.subTest(text=text):
                self.ask(body=text)
                self.assertEqual(self.github.made, [])

    def test_links_to_rooms_and_pictures_and_other_words_pass(self):
        self.ask(body="https://matrix.to/#/!abc:example.org/$ev?via=example.org mxc://example.org/abc https://example.org/tmp/x "
                      "challenge /music data/home/x https://github.com/a/ids/tree/main/run/x and `--flag=a:b`")
        self.assertEqual(self.answers()[-1]["state"], "opened")

    def test_names_of_one_character_and_with_marks(self):
        for name, text, held in (("王", "王老師想要這個", True), ("王", "「王」字的部件畫錯了", False), ("王", "Reported by 王.", True), ("王", "由王字旁組成", False), ("José", "Jose\u0301 asked", True),
                                 ("allen (bot test)", "Allen wants it", True), ("ann", "The channel", False)):
            with self.subTest(name=name, text=text):
                self.assertEqual(fi.names(name, text), held)

    def test_escaped_code_and_written_out_signs_call_nobody(self):
        self.assertEqual(fi.plain_mentions(r"\`@octocat\` &#64;octocat &commat;octocat"), r"\`octocat\` octocat octocat")
        self.assertEqual(fi.plain_mentions("```code``` @octocat"), "```code``` octocat")

    def test_a_message_that_is_not_there_is_refused_and_a_silent_server_is_asked_again(self):
        self.issues.name = self.issues._name
        self.ask()
        self.assertEqual(self.answers()[-1]["state"], "refused")
        plain, self.client.request = self.client.request, mock.Mock(side_effect=TimeoutError)
        self.ask("$n")
        self.assertEqual(self.github.made, [])
        self.client.request = plain
        self.assertEqual(self.store.db.execute("SELECT state FROM issues WHERE event_id='$n'").fetchone()[0], "opening")

    def test_a_closed_room_does_not_keep_the_other_answers(self):
        plain = self.client.request
        self.client.request = lambda method, path, **more: (403, b"{}") if method == "PUT" and "closed" in path else plain(method, path, **more)
        with self.store.db:
            self.store.db.execute("INSERT INTO issues(event_id,repo,room_id,title,body,mark,asked,state,number) VALUES('$c','a/ids','!closed:x','','','',0,'opened',9)")
        self.ask()
        self.assertEqual([answer["event_id"] for answer in self.answers()], ["$m"])

    def test_a_slow_github_does_not_hold_the_listener(self):
        waiting = concurrent.futures.Future()
        self.issues.pool = mock.Mock(submit=lambda *args: waiting)
        self.ask()
        self.assertTrue(self.issues.busy)
        waiting.set_result(7)
        self.work()
        self.assertEqual((self.issues.busy, self.answers()[-1]["number"]), (False, 7))

    def test_too_many_are_held(self):
        with mock.patch.object(fi, "PER_HOUR", 2):
            for n in range(3):
                self.ask(f"$m{n}")
            self.assertEqual(len(self.github.made), 2)
            self.assertEqual((self.answers()[-1]["state"], self.answers()[-1]["why"]), ("failed", fi.FULL))
            said, start = len(self.answers()), fr.now_ms()
            for minutes, made in ((30, 2), (61, 3)):
                with mock.patch.object(fr, "now_ms", lambda: start + minutes * 60_000):
                    self.work()
                self.assertEqual(len(self.github.made), made)
        # Told once that it waits, and once that it is open.
        self.assertEqual([answer["state"] for answer in self.answers()[said:]], ["opened"])

    def test_newer_wishes_do_not_pass_those_that_wait(self):
        opened = lambda: [row[0] for row in self.store.db.execute("SELECT event_id FROM issues WHERE state='opened' ORDER BY opened, id")]
        start = fr.now_ms()
        with mock.patch.object(fi, "PER_HOUR", 1):
            for hour in range(4):
                with mock.patch.object(fr, "now_ms", lambda: start + hour * 3_660_000):
                    # Both are there before the listener looks for work.
                    for n in range(2):
                        self.issues.hear("!r:example.org", {"sender": BOT, "origin_server_ts": fr.now_ms(), "content": {
                            "event_id": f"$h{hour}n{n}", "repo": "a/ids", "title": "t", "body": "b"}})
                    for _ in range(12):
                        self.issues.tick()
        self.assertEqual(opened(), ["$h0n0", "$h0n1", "$h1n0", "$h1n1"])

    def test_the_row_of_the_waiting_has_an_end(self):
        with mock.patch.object(fi, "PER_HOUR", 1), mock.patch.object(fi, "PER_DAY", 2):
            for n in range(4):
                self.ask(f"$m{n}")
        self.assertEqual([answer["state"] for answer in self.answers()], ["opened", "failed", "failed", "refused"])

    def test_a_higher_limit_lets_the_waiting_go_after_a_restart(self):
        with mock.patch.object(fi, "PER_DAY", 1):
            self.ask("$m0")
            self.ask("$m1")
            self.assertEqual(len(self.github.made), 1)
        self.work()
        self.assertEqual(len(self.github.made), 1)
        old = self.issues
        self.issues = fi.Issues(self.store, old.settings, self.client, bot_id=BOT, github=self.github, name=old.name, writer=old.writer, pool=old.pool,
                                say=lambda line: None)
        self.work()
        self.assertEqual(len(self.github.made), 2)

    def test_the_coordinator_hears_once_a_day_that_room_runs_out(self):
        told = lambda: [row for row in self.store.inbox(everything=True) if row["notice"]]
        start = fr.now_ms()
        with mock.patch.object(fi, "TELL_AT", 2):
            for n, (hours, notices) in enumerate(((0, 0), (1, 1), (2, 1), (26, 1), (27, 2))):
                with mock.patch.object(fr, "now_ms", lambda: start + hours * 3_600_000):
                    self.ask(f"$m{n}", title="secret words")
                    self.assertEqual(len(told()), notices)
        self.assertEqual({row["coordinator"] for row in told()}, {1})
        self.assertIn("2 of 100", told()[0]["notice"])
        self.assertNotIn("secret", told()[0]["notice"])

    def test_one_member_cannot_fill_the_day(self):
        self.writer = lambda event: "@b:example.org" if "b" in event else "@a:example.org"
        start = fr.now_ms()
        with mock.patch.object(fi, "MEMBER_DAY", 2):
            for event in ("$a1", "$a2", "$a3", "$b1"):
                self.ask(event, title=event[1:])
            self.assertEqual([title for _, title, _ in self.github.made], ["a1", "a2", "b1"])
            self.assertEqual([answer["state"] for answer in self.answers()], ["opened", "opened", "failed", "opened"])
            self.ask("$a4")
            self.ask("$a5")
            self.assertIn("this member", self.answers()[-1]["why"])
            self.ask("$b2", title="b2")
            self.assertEqual(self.github.made[-1][1], "b2")
            with mock.patch.object(fr, "now_ms", lambda: start + fi.DAY + 60_000):
                self.work()
            self.assertIn("a3", [title for _, title, _ in self.github.made])

    def test_one_member_cannot_fill_the_hour(self):
        self.writer = lambda event: "@b:example.org" if "b" in event else "@a:example.org"
        start = fr.now_ms()
        with mock.patch.object(fi, "MEMBER_HOUR", 2):
            for event in ("$a1", "$a2", "$a3", "$a4", "$b1"):
                self.ask(event, title=event[1:])
            self.assertEqual([title for _, title, _ in self.github.made], ["a1", "a2", "b1"])
            waits = [answer for answer in self.answers() if answer.get("waits")]
            self.assertEqual([(a["event_id"], a["state"], a["limit"], a["first"]) for a in waits],
                             [("$a3", "failed", "member-hour", True), ("$a4", "failed", "member-hour", False)])
            self.assertLess(abs(waits[0]["until"] - start - fi.HOUR), 60_000)
            self.assertNotIn("@a", str(waits))
            with mock.patch.object(fr, "now_ms", lambda: start + fi.HOUR + 60_000):
                self.work()
                self.work()
            self.assertEqual([title for _, title, _ in self.github.made], ["a1", "a2", "b1", "a3", "a4"])

    def test_a_limit_is_marked_first_until_an_answer_arrives(self):
        with mock.patch.object(fi, "MEMBER_HOUR", 1):
            self.ask("$m0")
            request, self.client.request = self.client.request, lambda *_, **__: (403, b"{}")
            self.ask("$m1")
            self.client.request = request
            self.ask("$m2")
            self.ask("$m2")  # asked again: the answer is repeated, the news is not
            self.soon()
            self.work()
        waits = [(answer["event_id"], answer["first"]) for answer in self.answers() if answer.get("waits")]
        self.assertEqual(waits, [("$m2", True), ("$m2", False), ("$m1", False)])
        self.assertTrue(all(answer["until"] > fr.now_ms() for answer in self.answers() if answer.get("waits")))

    def test_an_answer_after_a_restart_still_carries_the_time(self):
        with mock.patch.object(fi, "PER_HOUR", 1):
            for n in range(3):
                self.ask(f"$m{n}")
            with self.store.db:
                self.store.db.execute("UPDATE issues SET told=0, tell=0, next=0 WHERE state='late'")
            sent = len(self.answers())
            self.issues.tick()
        self.assertGreater(self.answers()[sent]["until"], fr.now_ms())

    def test_a_stop_does_not_lose_the_line_to_the_coordinator(self):
        with mock.patch.object(fi, "PER_HOUR", 1):
            self.ask("$m0")
            with mock.patch.object(self.store, "tell_coordinator", side_effect=RuntimeError), self.assertRaises(RuntimeError):
                self.ask("$m1")
            self.work()
        self.assertEqual(len([row for row in self.store.inbox(everything=True) if row["notice"]]), 1)

    def test_the_coordinator_hears_of_a_limit_once_while_it_runs(self):
        told = lambda: [row["notice"] for row in self.store.inbox(everything=True) if row["notice"]]
        self.writer = lambda event: f"@{event[1]}:example.org"
        start = fr.now_ms()
        with mock.patch.object(fi, "PER_HOUR", 2):
            # The two pieces of room come back at different times.
            for n, (minutes, event) in enumerate(((0, "$a1"), (20, "$a2"), (21, "$a3"), (22, "$b1"), (61, "$c1"), (62, "$a4"), (90, "$a5"))):
                with mock.patch.object(fr, "now_ms", lambda: start + minutes * 60_000):
                    self.ask(event)
                    self.work()
                self.assertEqual(len(told()), 0 if n < 2 else 1 if n < 6 else 2, event)
        self.assertIn("2 an hour", told()[0])
        self.assertNotIn("@", told()[0])
        first = {answer["event_id"]: answer["first"] for answer in self.answers() if answer.get("waits")}
        # Each member reads it once in the hour.
        self.assertEqual(first, {"$a3": True, "$b1": True, "$c1": True, "$a4": False, "$a5": True})

    def test_a_writer_that_cannot_be_looked_up_now_is_asked_again(self):
        def fails(event):
            raise fi.GhError("chat server: HTTP 502")
        self.writer = fails
        self.ask()
        self.assertEqual((self.github.made, self.answers()), ([], []))
        del self.writer
        self.soon()
        self.work()
        self.assertEqual(len(self.github.made), 1)

        def missing(event):
            raise fi.Refused("the member's message is not in this room")
        self.writer = missing
        self.ask("$other")
        self.assertEqual((len(self.github.made), self.answers()[-1]["state"]), (1, "refused"))

    def test_the_writer_is_an_account(self):
        said = message("$m", "x", sender="@z:example.org")
        with mock.patch.object(self.issues, "_get", lambda path: said):
            self.assertEqual(self.issues._writer(ROOM, "$m"), "@z:example.org")
            said["content"]["com.beeper.per_message_profile"] = {"id": "17", "displayname": "Zoe"}
            self.assertEqual(self.issues._writer(ROOM, "$m"), "@z:example.org 17")
            said["content"]["com.beeper.per_message_profile"].pop("id")
            self.assertEqual(self.issues._writer(ROOM, "$m"), "@z:example.org")

    def test_an_answer_that_was_not_sent_is_sent_later(self):
        self.client.fail = True
        self.ask()
        self.client.fail = False
        self.soon()
        self.work()
        self.assertEqual([answer["state"] for answer in self.answers()], ["opened"])

    def test_the_name_is_read_from_the_server(self):
        plain = self.client.request

        def request(method, path, **more):
            if "/event/" in path:
                return 200, json.dumps(message("$m", "x", sender="@z:example.org")).encode()
            return plain(method, path, **more)
        self.client.request = request
        self.client.answers["@z:example.org"] = "Zoe"
        self.assertEqual(self.issues._name(ROOM, "$m"), "Zoe")


class Command(unittest.TestCase):
    def test_the_text_is_no_argument(self):
        ran = []

        def run(command, **more):
            ran.append((command, more["input"]))
            return subprocess.CompletedProcess(command, 0, "https://github.com/a/ids/issues/12\n", "")
        self.assertEqual(fi.GitHub(run).open("a/ids", "--web", "body"), 12)
        self.assertEqual(ran[0][1], "body")
        self.assertEqual(ran[0][0][:5], ["gh", "issue", "create", "-R", "a/ids"])
        self.assertIn("--title=--web", ran[0][0])

    def test_settings(self):
        self.assertIsNone(fi.Settings.load(None))
        for raw in ({}, {"repos": []}, {"repos": ["x"]}, {"repos": ["a/b"], "more": 1}):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                fi.Settings.load(raw)


if __name__ == "__main__":
    unittest.main()
