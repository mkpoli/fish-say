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
        self.made, self.fail, self.lost, self.closed = [], 0, 0, None

    def find(self, repo, mark, since):
        return next((n for n, (r, _, body) in enumerate(self.made, 1) if r == repo and mark in body), 0)

    def comment(self, place, body):
        return self.open(place, "", body)

    def open(self, repo, title, body):
        if self.closed is not None:
            raise fi.Limited(self.closed)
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
            return subprocess.CompletedProcess(args, code, f"HTTP/2.0 200 OK\r\nX: 1\r\n\r\n{out}" if not code else "", out if code else "")
        return fi.GitHub(run)

    def test_the_issue_is_looked_at_before_the_comment(self):
        github = self.run_with((0, '{"number": 12, "html_url": "https://github.com/A/ids/issues/12"}'), (0, '{"id": 77}'))
        self.assertEqual(github.comment("a/ids#12", "text"), 77)
        self.assertEqual(self.calls[0][0], ["api", "--include", "repos/a/ids/issues/12"])
        self.assertIn("repos/a/ids/issues/12/comments", self.calls[1][0])
        self.assertIn("POST", self.calls[1][0])
        self.assertEqual(json.loads(self.calls[1][1]), {"body": "text"})

    def test_closed_issues_and_pull_requests_take_comments(self):
        for answer in ('{"state": "closed", "html_url": "https://github.com/a/ids/issues/12"}',
                       '{"state": "open", "pull_request": {}, "html_url": "https://github.com/a/ids/pull/12"}',
                       '{"state": "closed", "pull_request": {}, "html_url": "https://github.com/a/ids/pull/12"}'):
            with self.subTest(answer):
                self.assertEqual(self.run_with((0, answer), (0, '{"id": 77}')).comment("a/ids#12", "text"), 77)

    def test_a_missing_locked_or_moved_issue_is_refused(self):
        for answer in ((1, "gh: Not Found (HTTP 404)"), (0, '{"locked": true}'), (0, '{"pull_request": {}, "html_url": "https://github.com/b/ids/pull/12"}'),
                       (0, '{"number": 3, "html_url": "https://github.com/a/other/issues/3"}')):
            with self.subTest(answer=answer), self.assertRaises(fi.Refused):
                self.run_with(answer).comment("a/ids#12", "text")
        with self.assertRaises(fi.GhError):
            self.run_with((1, "HTTP 502")).comment("a/ids#12", "text")

    def test_a_comment_is_found_by_its_mark(self):
        github = self.run_with((0, json.dumps([{"id": n, "body": None} for n in range(100)])), (0, '[{"id": 5, "body": "x"}, {"id": 6, "body": "x MARK"}]'))
        self.assertEqual(github.find("a/ids#12", "MARK", 1_798_000_000_000), 6)
        self.assertIn("repos/a/ids/issues/12/comments?since=", self.calls[0][0][-1])
        self.assertTrue(self.calls[1][0][-1].endswith("&page=2"))
        self.assertEqual(self.run_with((0, "[]")).find("a/ids", "MARK", 0), 0)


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
                                say=self.lines.append, pool=AtOnce())
        self.listener.issues = self.issues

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
        self.ask("$n", title="Another wish")
        for _ in range(fi.MAX_TRIES + 1):
            self.soon()
            self.work()
        self.assertEqual(self.answers()[-1]["state"], "failed")
        self.assertEqual(len([row for row in self.store.waiting() if row["coordinator"]]), 1)
        self.github.fail = 0
        self.soon()
        self.work()
        self.assertEqual((self.answers()[-1]["state"], self.github.made[-1][1]), ("opened", "Another wish"))

    def test_an_issue_whose_answer_was_lost_is_found_again(self):
        for at, fails in enumerate((0, fi.MAX_TRIES - 1)):
            self.github.fail, self.github.lost = fails, 1
            self.ask(f"$m{at}", title=f"wish {at}")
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
                          pool=AtOnce())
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
                   "content": {"event_id": "$n", "repo": "a/ids", "title": "t", "body": "c"}})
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
        self.assertEqual(self.store.db.execute("SELECT state FROM issues WHERE event_id='$n'").fetchone()[0], "new")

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

    def waits(self):
        return [answer for answer in self.answers() if answer.get("waits")]

    def at(self, minutes):
        return mock.patch.object(fr, "now_ms", lambda: self.start + minutes * 60_000)

    def test_there_is_no_limit(self):
        for n in range(150):
            self.ask(f"$m{n}", title=f"wish {n}")
        self.assertEqual((len(self.github.made), {answer["state"] for answer in self.answers()}), (150, {"opened"}))

    def test_a_refusal_of_github_waits_without_end_and_in_order(self):
        self.start, self.github.closed = fr.now_ms(), 0
        for n in range(3):
            self.ask(f"$m{n}", title=f"wish {n}")
        for minutes in range(1, 3 * 24 * 60, 13):
            with self.at(minutes):
                self.work()
        self.assertEqual((self.github.made, {answer["state"] for answer in self.answers()}), ([], {"failed"}))
        self.github.closed = None
        with self.at(4 * 24 * 60):
            for _ in range(3):
                self.work()
        self.assertEqual([title for _, title, _ in self.github.made], ["wish 0", "wish 1", "wish 2"])
        self.assertEqual([answer["event_id"] for answer in self.answers() if answer["state"] == "opened"], ["$m0", "$m1", "$m2"])

    def test_the_room_hears_of_waiting_after_ten_minutes_and_once_an_hour(self):
        self.start, self.github.closed = fr.now_ms(), 7200
        self.ask("$m0", title="wish 0")
        self.ask("$m1", title="wish 1")
        for minutes, told in ((9, 0), (11, 2), (30, 2)):
            with self.at(minutes):
                self.work()
            self.assertEqual(len(self.waits()), told, minutes)
        self.assertEqual([(a["state"], a["limit"], a["first"], a["why"]) for a in self.waits()], [("failed", "github", True, fi.FULL), ("failed", "github", False, fi.FULL)])
        self.assertLess(abs(self.waits()[0]["until"] - self.start - 7_200_000), 60_000)
        with self.at(90):
            self.ask("$m2", title="wish 2")
        with self.at(101):
            self.work()
        self.assertTrue(self.waits()[-1]["first"])

    def test_a_restart_does_not_repeat_the_notice(self):
        self.start, self.github.closed = fr.now_ms(), 7200
        self.ask("$m0", title="wish 0")
        with self.at(11):
            self.work()
            old = self.issues
            self.issues = self.listener.issues = fi.Issues(self.store, old.settings, self.client, bot_id=BOT, github=self.github, name=old.name, pool=old.pool,
                                                           say=lambda _: None)
            self.ask("$m1", title="wish 1")
        with self.at(23):
            self.work()
        self.assertEqual([(a["event_id"], a["first"]) for a in self.waits()], [("$m0", True), ("$m1", False)])

    def test_better_words_that_are_there_already_are_not_written_again(self):
        self.ask("$m0", repo="a/ids#1", body="The part is wrong.")
        self.ask("$m1", repo="a/ids#1", body="allen says the part is wrong.")
        self.assertEqual(self.answers()[-1]["state"], "refused")
        self.ask("$m1", repo="a/ids#1", body="The part is wrong.")
        self.assertEqual((len(self.github.made), self.answers()[-1]["number"]), (1, 1))

    def test_a_short_wait_is_not_mentioned(self):
        self.start, self.github.closed = fr.now_ms(), 60
        self.ask()
        self.github.closed = None
        with self.at(2):
            self.work()
        self.assertEqual([answer["state"] for answer in self.answers()], ["opened"])

    def test_nothing_is_asked_before_the_time_github_named(self):
        self.start, self.github.closed = fr.now_ms(), 600
        self.ask("$m0", title="wish 0")
        self.github.closed = None
        self.ask("$m1", title="wish 1")
        with self.at(9):
            self.work()
        self.assertEqual(self.github.made, [])
        with self.at(10.1):
            self.work()
        self.assertEqual(len(self.github.made), 2)

    def test_a_restart_keeps_the_time_github_named(self):
        self.start, self.github.closed = fr.now_ms(), 3600
        self.ask()
        self.github.closed, old = None, self.issues
        self.issues = fi.Issues(self.store, old.settings, self.client, bot_id=BOT, github=self.github, name=old.name, pool=old.pool, say=lambda _: None)
        for minutes, made in ((1, 0), (59, 0), (61, 1)):
            with self.at(minutes):
                self.work()
            self.assertEqual(len(self.github.made), made, minutes)
        self.assertEqual(self.store.setting("github_closed_until"), "0")

    def test_who_failed_before_the_refusal_still_goes_first(self):
        self.start, self.github.fail = fr.now_ms(), 1
        self.ask("$m0", title="wish 0")
        self.soon()
        self.github.closed = 120
        self.work()
        self.ask("$m1", title="wish 1")
        with self.at(1):
            self.ask("$m2", title="wish 2")
        self.github.closed = None
        with self.at(15):
            for _ in range(3):
                self.work()
        self.assertEqual([title for _, title, _ in self.github.made], ["wish 0", "wish 1", "wish 2"])

    def test_a_silent_chat_server_uses_up_no_try(self):
        self.start, self.issues.name = fr.now_ms(), mock.Mock(side_effect=fi.ChatDown("chat server: HTTP 503"))
        self.ask()
        for minutes in range(1, 60):
            with self.at(minutes):
                self.work()
        self.assertEqual((self.github.made, self.answers()), ([], []))
        self.issues.name = lambda room, event: "allen"
        with self.at(62):
            self.work()
        self.assertEqual(self.answers()[-1]["state"], "opened")

    def test_the_coordinator_hears_of_it_once(self):
        self.start, self.github.closed = fr.now_ms(), 0
        self.ask(title="secret words")
        for minutes in range(1, 300, 7):
            with self.at(minutes):
                self.work()
        (told,) = [row for row in self.store.inbox(everything=True) if row["notice"]]
        self.assertEqual(told["coordinator"], 1)
        self.assertNotIn("secret", told["notice"])

    def test_the_same_text_in_the_same_place_is_written_once(self):
        self.ask("$m0")
        self.ask("$m1")
        self.ask("$m2", repo="a/site")
        self.assertEqual([repo for repo, _, _ in self.github.made], ["a/ids", "a/site"])
        self.assertEqual([(answer["event_id"], answer["number"]) for answer in self.answers()], [("$m0", 1), ("$m1", 1), ("$m2", 2)])

    def test_the_title_of_a_comment_does_not_count(self):
        self.ask("$m0", repo="a/ids#1", title="Comment")
        self.ask("$m1", repo="a/ids#1", title="Comment on #1")
        self.assertEqual(len(self.github.made), 1)
        self.ask("$m2", title="one")
        self.ask("$m3", title="two")
        self.assertEqual(len(self.github.made), 3)

    def test_the_same_text_waits_for_the_first(self):
        self.start, self.github.closed = fr.now_ms(), 60
        self.ask("$m0")
        self.ask("$m1")
        self.github.closed = None
        for minutes in (2, 3):
            with self.at(minutes):
                self.work()
        self.assertEqual((len(self.github.made), [answer["number"] for answer in self.answers()]), (1, [1, 1]))

    def test_a_program_that_goes_round_is_stopped(self):
        for n in range(fi.LOOP + 5):
            self.ask("$m", repo=f"a/ids#{n + 1}", title="Comment", body=f"text {n}")
        self.assertEqual(len(self.github.made), fi.LOOP)
        self.assertEqual([answer["state"] for answer in self.answers()[-5:]], ["refused"] * 5)
        self.assertEqual(len([row for row in self.store.inbox(everything=True) if "is stopped" in (row["notice"] or "")]), 1)
        self.ask("$first", repo="a/ids#1", title="")
        for n in range(fi.LOOP):
            self.ask("$first", repo=f"a/ids#{n + 2}", title="Comment", body=f"other {n}")
        made = len(self.github.made)
        self.ask("$first", repo="a/ids#1", title="Comment", body="better words")
        self.assertEqual((made, len(self.github.made)), (2 * fi.LOOP, 2 * fi.LOOP))
        self.ask("$another", title="a member's next wish")
        self.assertEqual(len(self.github.made), 2 * fi.LOOP + 1)

    def test_the_writer_is_an_account(self):
        said = message("$m", "x", sender="@z:example.org")
        self.assertEqual(fi.writer_of(said), "@z:example.org")
        said["content"]["com.beeper.per_message_profile"] = {"id": "17", "displayname": "Zoe"}
        self.assertEqual(fi.writer_of(said), "@z:example.org 17")
        said["content"]["com.beeper.per_message_profile"].pop("id")
        self.assertEqual(fi.writer_of(said), "@z:example.org")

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
    def answers(self, code, out, error=""):
        self.ran = []

        def run(command, **more):
            self.ran.append((command, more["input"]))
            return subprocess.CompletedProcess(command, code, out, error)
        return fi.GitHub(run)

    def test_the_text_is_no_argument(self):
        self.assertEqual(self.answers(0, 'HTTP/2.0 201 Created\r\nX: 1\r\n\r\n{"number": 12}').open("a/ids", "--web", "body"), 12)
        self.assertEqual(json.loads(self.ran[0][1]), {"title": "--web", "body": "body"})
        self.assertEqual(self.ran[0][0], ["gh", "api", "--include", "repos/a/ids/issues", "--method", "POST", "--input", "-"])

    def test_a_refusal_names_its_end(self):
        reset = fr.now_ms() // 1000 + 900
        for head, body, wait in (("HTTP/2.0 403 Forbidden\r\nRetry-After: 120", "{}", 120), ("HTTP/2.0 429 Too Many Requests\r\nretry-after: 7", "{}", 7),
                                 (f"HTTP/2.0 403 Forbidden\r\nX-Ratelimit-Remaining: 0\r\nX-Ratelimit-Reset: {reset}", "{}", 900),
                                 ("HTTP/2.0 403 Forbidden\r\nX-Ratelimit-Remaining: 80", '{"message": "You have exceeded a secondary rate limit"}', 0)):
            with self.subTest(head), self.assertRaises(fi.Limited) as caught:
                self.answers(1, f"{head}\r\n\r\n{body}", "gh: HTTP 403").open("a/ids", "t", "b")
            self.assertAlmostEqual(caught.exception.wait, wait, delta=2)
        with self.assertRaises(fi.Limited) as caught:
            self.answers(1, "HTTP/2.0 429 Too Many Requests\r\nRetry-After: 3600\r\n\r\n{}", "gh: HTTP 429").comment("a/ids#1", "b")
        self.assertEqual(caught.exception.wait, 3600)
        with self.assertRaises(fi.Limited):
            self.answers(1, "", "gh: API rate limit exceeded (HTTP 403)").find("a/ids", "x", 0)

    def test_another_refusal_is_no_limit(self):
        for head in ("HTTP/2.0 403 Forbidden\r\nX-Ratelimit-Remaining: 80", "HTTP/2.0 502 Bad Gateway"):
            with self.subTest(head), self.assertRaises(fi.GhError) as caught:
                self.answers(1, head + '\r\n\r\n{"message": "Resource not accessible"}', "gh: HTTP 403").open("a/ids", "t", "b")
            self.assertNotIsInstance(caught.exception, fi.Limited)

    def test_settings(self):
        self.assertIsNone(fi.Settings.load(None))
        for raw in ({}, {"repos": []}, {"repos": ["x"]}, {"repos": ["a/b"], "more": 1}):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                fi.Settings.load(raw)


if __name__ == "__main__":
    unittest.main()
