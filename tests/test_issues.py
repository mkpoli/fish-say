import json
import re
import subprocess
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
        self.made, self.fail = [], 0

    def find(self, repo, mark):
        return next((n for n, (r, _, body) in enumerate(self.made, 1) if r == repo and mark in body), 0)

    def open(self, repo, title, body):
        if self.fail:
            self.fail -= 1
            raise fi.GhError("HTTP 502")
        self.made.append((repo, title, body))
        return len(self.made)


class Opening(Base):
    def setUp(self):
        super().setUp()
        self.github = FakeGitHub()
        self.issues = fi.Issues(self.store, fi.Settings(frozenset({"a/site", "a/ids"})), self.client, bot_id=BOT, github=self.github,
                                excluded=re.compile("secret project"), name=lambda room, event: "allen", say=self.lines.append)
        self.listener.issues = self.issues

    def ask(self, event_id="$m", repo="a/ids", title="Card shows the wrong part", body="## Goal\n\n\nFix it.", *, sender=BOT, age=0):
        self.hear({"type": fr.ISSUE_TYPE, "event_id": "$ask", "sender": sender, "origin_server_ts": fr.now_ms() - age,
                   "content": {"event_id": event_id, "repo": repo, "title": title, "body": body}})
        self.issues.tick()

    def answers(self):
        return [content for path, content in self.client.sent if fr.ISSUE_STATE_TYPE in path]

    def soon(self):
        with self.store.db:
            self.store.db.execute("UPDATE issues SET next=0")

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
        self.issues.tick()
        self.assertEqual(self.github.made, [])
        self.soon()
        self.issues.tick()
        self.assertEqual(self.answers()[-1]["state"], "opened")
        self.github.fail = 99
        self.ask("$n")
        for _ in range(fi.MAX_TRIES):
            self.soon()
            self.issues.tick()
        self.assertEqual(self.answers()[-1]["state"], "failed")

    def test_an_issue_opened_just_before_a_stop_is_found_again(self):
        self.ask()
        with self.store.db:
            self.store.db.execute("UPDATE issues SET state='opening', number=0, told=0")
        self.issues.tick()
        self.assertEqual(len(self.github.made), 1)
        self.assertEqual(self.answers()[-1]["number"], 1)

    def test_too_many_are_held(self):
        with mock.patch.object(fi, "PER_HOUR", 2):
            for n in range(3):
                self.ask(f"$m{n}")
        self.assertEqual(len(self.github.made), 2)
        self.assertIn("later", self.answers()[-1]["why"])

    def test_an_answer_that_was_not_sent_is_sent_later(self):
        self.client.fail = True
        self.ask()
        self.client.fail = False
        self.issues.tick()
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
