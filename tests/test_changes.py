"""Changes of issues that stand already."""

import concurrent.futures
import json
import re
import sqlite3
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parents[1])]
import state_folder  # noqa: F401
import fish_changes as fc
import fish_issues as fi
import fish_replies as fr
from test_replies import BOT, ROOM, Base

FOOT = "---\nFrom the Matrix discussion in [#中文](https://matrix.to/#/!a:b) on 2026-12-28.\n\n<!-- from-chat 0123456789abcdef0123456789abcdef -->"


class AtOnce:
    def submit(self, work, *args):
        done = concurrent.futures.Future()
        try:
            done.set_result(work(*args))
        except Exception as error:
            done.set_exception(error)
        return done


class FakeGitHub(fc.GitHub):
    def __init__(self):
        self.writes, self.down, self.edited, self.renamed, self.trouble = [], None, None, 0, {}
        self.items = {
            "repos/a/site/issues/5": self.issue(5, f"old text\n\n{FOOT}", labels=[{"name": "bug"}, {"name": "hold"}]),
            "repos/a/site/issues/6": self.issue(6, "a person's text"),
            "repos/a/site/issues/7": {**self.issue(7, f"x\n\n{FOOT}"), "pull_request": {}, "html_url": "https://github.com/a/site/pull/7"},
            "repos/a/site/issues/8": {**self.issue(8, f"x\n\n{FOOT}"), "locked": True},
            "repos/a/site/issues/9": {**self.issue(9, f"x\n\n{FOOT}"), "html_url": "https://github.com/x/private/issues/9"},
            "repos/a/site/issues/comments/50": self.comment(5, f"said\n\n{FOOT}"),
            "repos/a/site/issues/comments/51": self.comment(6, f"said\n\n{FOOT}"),
            "repos/a/site/issues/comments/52": self.comment(5, "a person's words"),
            "repos/a/site/labels?per_page=100&page=1": [{"name": name} for name in ("bug", "Data", "hold")],
        }

    @staticmethod
    def issue(number, body, labels=()):
        return {"html_url": f"https://github.com/a/site/issues/{number}", "title": f"title {number}", "body": body, "author_association": "OWNER", "labels": list(labels)}

    @staticmethod
    def comment(number, body):
        return {"issue_url": f"https://api.github.com/repos/a/site/issues/{number}", "body": body, "author_association": "OWNER"}

    def _api(self, path, content=None, method="POST"):
        if self.down:
            raise self.down
        if path == "graphql":
            return {"data": {"node": {"lastEditedAt": self.edited, "timelineItems": {"totalCount": self.renamed}}}}
        if content is not None:
            if path in self.trouble:
                raise self.trouble.pop(path)
            if method == "PATCH":
                self.items[path] = {**self.items[path], **content}
                self.edited = "now" if "body" in content else self.edited
                self.renamed += "title" in content
            self.writes.append((method, path, content))
            return {}
        if path not in self.items:
            raise fi.GhError("gh: Not Found (HTTP 404)")
        return self.items[path]


class Changing(Base):
    def setUp(self):
        super().setUp()
        self.github, self.number = FakeGitHub(), 0
        self.issues = fi.Issues(self.store, fi.Settings(frozenset({"a/site"})), self.client, bot_id=BOT, github=mock.Mock(), pool=AtOnce(), name=lambda *_: "Reader",
                                excluded=re.compile("apart"), say=self.lines.append)
        self.fresh()

    def fresh(self):
        self.changes = self.listener.changes = fc.Changes(self.issues, github=self.github, pool=AtOnce())

    def ask(self, act, place="a/site#5", *, sender=BOT, change_id=None, rounds=4, **more):
        self.number += 1
        self.hear({"type": fr.CHANGE_TYPE, "event_id": f"$ask{self.number}", "sender": sender, "origin_server_ts": fr.now_ms(),
                   "content": {"event_id": "$m", "change_id": change_id or f"{self.number:040x}", "place": place, "act": act, **more}})
        self.rounds(rounds)

    def rounds(self, count=4):
        for _ in range(count):
            self.changes.tick()

    def soon(self):
        self.issues.closed_until = 0
        with self.store.db:
            self.store.db.execute("UPDATE issue_changes SET next=0, tell=0")
        self.rounds()

    def answers(self):
        return [said for path, said in self.client.sent if fr.CHANGE_STATE_TYPE in path]

    def test_title_and_text_change_and_the_foot_stays(self):
        self.ask("edit", title="New title", body="new text, thanks @someone\n<!-- from-chat ffff -->")
        ((method, path, content),) = self.github.writes
        self.assertEqual((method, path, content), ("PATCH", "repos/a/site/issues/5", {"title": "New title", "body": f"new text, thanks someone\n\n{FOOT}"}))
        self.assertEqual([(a["state"], a["url"]) for a in self.answers()], [("done", "https://github.com/a/site/issues/5")])

    def test_only_what_was_asked_for_changes(self):
        self.ask("edit", title="New title")
        self.assertEqual(self.github.writes[0][2], {"title": "New title"})

    def test_an_older_text_without_a_mark(self):
        foot = FOOT.split("\n\n<!--")[0] + " Participants: a member."
        self.github.items["repos/a/site/issues/5"]["body"] = f"old\r\n\r\n{foot}".replace("\n", "\r\n").replace("\r\r", "\r")
        self.ask("edit", body="new")
        self.assertEqual(self.github.writes[0][2]["body"], f"new\n\n{foot}")

    def test_the_text_of_others_is_never_changed(self):
        self.github.items["repos/a/site/issues/10"] = {**self.github.issue(10, f"copied foot\n\n{FOOT}"), "author_association": "NONE"}
        self.github.items["repos/a/site/issues/11"] = self.github.issue(11, f"> quoted\n\n{FOOT}\n\nand my own words")
        for place in ("a/site#6", "a/site#10", "a/site#11"):
            self.ask("edit", place, body="mine now")
        self.ask("edit_comment", comment=52, body="mine now")
        self.assertEqual((self.github.writes, {a["why"] for a in self.answers()}), ([], {"written by somebody else"}))

    def test_labels_on_every_issue_and_only_known_ones(self):
        self.ask("edit", "a/site#5", add_labels=["data"], remove_labels=["BUG"])
        self.ask("edit", "a/site#6", add_labels=["Data"])
        self.assertEqual([content for _, _, content in self.github.writes], [{"labels": ["Data"]}, {}, {"labels": ["Data"]}])
        self.assertEqual(self.github.writes[1][:2], ("DELETE", "repos/a/site/issues/5/labels/bug"))
        self.ask("edit", add_labels=["nonsense"])
        self.assertIn("nonsense", self.answers()[-1]["why"])

    def test_labels_that_start_a_program_are_left_alone(self):
        for name in ("fish-pr", "Fish-PR-done", "bookget", "book scan", "live-ops"):
            self.ask("edit", add_labels=[name])
            self.ask("edit", remove_labels=[name])
        self.assertEqual((self.github.writes, {a["state"] for a in self.answers()}), ([], {"refused"}))

    def test_close_and_reopen(self):
        self.ask("close", "a/site#6", reason="not_planned")
        self.ask("reopen", "a/site#6")
        self.assertEqual([content for _, _, content in self.github.writes], [{"state": "closed", "state_reason": "not_planned"}, {"state": "open"}])

    def test_a_comment_of_its_own_on_that_very_issue(self):
        self.ask("edit_comment", comment=50, body="better")
        self.assertEqual(self.github.writes, [("PATCH", "repos/a/site/issues/comments/50", {"body": f"better\n\n{FOOT}"})])
        self.assertEqual(self.answers()[-1]["url"], "https://github.com/a/site/issues/5#issuecomment-50")
        self.ask("edit_comment", comment=51, body="better")
        self.ask("edit_comment", comment=99, body="better")
        self.assertEqual([a["state"] for a in self.answers()[-2:]], ["refused", "refused"])

    def test_a_text_with_the_old_one_left_in_is_refused(self):
        opening = "**From 大肥魚, the bot of the chat, for a member there:**"
        twice = f"{opening}\n\nold points\n\n{opening}\n\nnew points"
        self.ask("edit_comment", comment=50, body=twice)
        self.ask("edit", body=twice)
        self.assertEqual((self.github.writes, [a["state"] for a in self.answers()]), ([], ["refused"] * 2))
        self.assertIn("the text opens twice", self.answers()[-1]["why"])
        once = f"{opening}\n\nThe line \"{opening}\" stood there twice."
        self.ask("edit_comment", comment=50, body=once)
        self.assertEqual(self.github.writes[0][2]["body"], f"{once}\n\n{FOOT}")

    def test_places_that_are_refused(self):
        for place in ("x/private#1", "a/site", "a/site#7", "a/site#8", "a/site#9", "a/site#404", "a/site#5/../6"):
            self.ask("close", place)
        self.assertEqual((self.github.writes, [a["state"] for a in self.answers()]), ([], ["refused"] * 7))

    def test_requests_that_are_not_whole(self):
        for act, more in (("delete", {}), ("edit", {}), ("edit", {"body": " <!-- x -->"}), ("edit", {"add_labels": "bug"}), ("edit", {"add_labels": []}), ("close", {"reason": "spam"}),
                          ("close", {"title": "x"}), ("edit_comment", {"body": "x"}), ("edit_comment", {"body": "x", "comment": "50"}), ("edit", {"title": "x" * 201}),
                          ("edit", {"body": f"see {Path.home()}/a"}), ("edit", {"title": "kept apart"}), ("edit", {"body": "Reader wants it"})):
            self.ask(act, **more)
            self.assertEqual(self.answers()[-1]["state"], "refused", (act, more))
        self.assertEqual(self.github.writes, [])

    def test_what_somebody_corrected_by_hand_stays(self):
        self.ask("edit", body="first change")
        self.ask("edit", body="second change")
        self.assertEqual(self.answers()[-1]["state"], "done")
        self.github.items["repos/a/site/issues/5"]["body"] = f"corrected by a person\n\n{FOOT}"
        self.ask("edit", body="third change")
        self.ask("edit_comment", comment=50, body="other words")
        self.assertEqual([a["why"] for a in self.answers()[-2:]], ["changed by hand since; write a comment"] * 2)
        self.assertEqual(len(self.github.writes), 2)

    def test_a_text_put_back_by_hand_to_an_older_one_stays(self):
        self.ask("edit", body="one")
        self.ask("edit", body="two")
        self.github.items["repos/a/site/issues/5"]["body"] = self.github.writes[0][2]["body"]
        self.ask("edit", body="three")
        self.assertEqual((len(self.github.writes), self.answers()[-1]["state"]), (2, "refused"))

    def test_a_title_changed_by_hand_stays(self):
        self.ask("edit", title="ours")
        self.ask("edit", title="ours again")
        self.github.items["repos/a/site/issues/5"]["title"] = "of a person"
        self.ask("edit", title="ours once more")
        self.assertEqual([a["state"] for a in self.answers()], ["done", "done", "refused"])

    def test_a_trouble_after_the_text_was_written(self):
        labels = "repos/a/site/issues/5/labels"
        for error, state in ((fi.GhError("HTTP 502"), "done"), (fi.GhError("gh: Validation Failed (HTTP 422)"), "refused")):
            self.github.trouble[labels] = error
            self.ask("edit", body=f"text before {error}", add_labels=["data"])
            self.soon()
            self.assertEqual(self.answers()[-1]["state"], state)
        self.ask("edit", body="the next one")
        self.assertEqual(self.answers()[-1]["state"], "done")

    def test_a_stop_right_after_the_writing(self):
        with mock.patch.object(self.changes, "_finish", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.ask("edit", body="written once")
        self.fresh()
        self.rounds()
        self.assertEqual([a["state"] for a in self.answers()], ["done"])

    def test_a_store_that_is_locked_for_a_moment_loses_no_result(self):
        real = self.changes._finish
        with mock.patch.object(self.changes, "_finish", side_effect=[sqlite3.OperationalError("locked"), None]) as finish:
            finish.side_effect = lambda *args, first=[True]: real(*args) if not first or not first.pop() else (_ for _ in ()).throw(sqlite3.OperationalError("locked"))
            self.ask("edit", body="written once", rounds=1)
            with self.assertRaises(sqlite3.OperationalError):
                self.changes.tick()
            self.rounds()
        self.assertEqual((len(self.github.writes), [a["state"] for a in self.answers()]), (1, ["done"]))

    def test_a_repository_that_was_taken_off_the_list(self):
        self.ask("close", rounds=0)
        self.issues.settings = fi.Settings(frozenset({"a/other"}))
        self.rounds()
        self.assertEqual((self.github.writes, self.answers()[-1]["state"]), ([], "refused"))

    def test_the_order_of_asking_holds_between_rooms(self):
        for act, age in (("reopen", 1_000), ("close", 9_000)):
            self.number += 1
            self.changes.hear(ROOM, {"sender": BOT, "origin_server_ts": fr.now_ms() - age, "content": {
                "event_id": "$m", "change_id": f"{self.number:040x}", "place": "a/site#5", "act": act}})
        self.rounds()
        self.assertEqual([content["state"] for _, _, content in self.github.writes], ["closed", "open"])

    def test_an_answer_that_is_sent_again_is_the_same_event(self):
        self.client.fail, paths = True, []
        real = self.client.request
        self.client.request = lambda method, path, **more: (paths.append(path), real(method, path, **more))[1]
        self.ask("close")
        self.client.fail = False
        self.soon()
        self.assertEqual((len(paths), len(set(paths))), (2, 1))

    def test_a_hidden_comment_hides_no_name(self):
        self.ask("edit", body="it is ap<!-- x -->art")
        self.assertEqual((self.github.writes, self.answers()[-1]["state"]), ([], "refused"))

    def test_an_old_request_that_is_repeated_raises_no_alarm(self):
        for number in range(fi.LOOP):
            self.ask("close", change_id=f"{number:040x}")
        self.store.tell_coordinator = mock.Mock()
        self.ask("close", change_id=f"{0:040x}")
        self.assertEqual((self.answers()[-1]["state"], self.store.tell_coordinator.mock_calls), ("done", []))
        self.ask("close", change_id="f" * 40)
        self.assertEqual((self.answers()[-1]["state"], len(self.store.tell_coordinator.mock_calls)), ("refused", 1))

    def test_the_longer_pause_of_github_holds(self):
        self.issues._close(3600)
        until = self.issues.closed_until
        self.issues._close(30)
        self.issues._taken()
        self.assertEqual(self.issues.closed_until, until)

    def test_a_silent_chat_server_is_no_failure_of_github(self):
        name, self.issues.name = self.issues.name, mock.Mock(side_effect=fi.ChatDown("chat server: HTTP 503"))
        self.ask("edit", body="new words")
        for _ in range(8):
            self.soon()
        self.assertEqual((self.answers(), self.github.writes), ([], []))
        self.issues.name = name
        self.soon()
        self.assertEqual([answer["state"] for answer in self.answers()], ["done"])

    def test_the_same_event_read_again_is_answered_once(self):
        event = {"type": fr.CHANGE_TYPE, "event_id": "$one", "sender": BOT, "origin_server_ts": fr.now_ms(),
                 "content": {"event_id": "$m", "change_id": "a" * 40, "place": "a/site#5", "act": "close"}}
        for _ in range(3):
            self.hear(event)
            self.rounds()
        self.assertEqual(len(self.answers()), 1)
        self.hear({**event, "event_id": "$two"})
        self.rounds()
        self.assertEqual((len(self.answers()), len(self.github.writes)), (2, 1))

    def test_a_line_break_made_by_hand_counts_as_a_correction(self):
        self.ask("edit", body="first\nsecond")
        self.github.items["repos/a/site/issues/5"]["body"] = self.github.writes[0][2]["body"].replace("first\n", "first  \n")
        self.ask("edit", body="other")
        self.assertEqual((len(self.github.writes), self.answers()[-1]["state"]), (1, "refused"))
        self.assertNotEqual(fc.print_of("    a"), fc.print_of("a"))
        self.assertEqual(fc.print_of("a\r\nb\r\n"), fc.print_of("a\nb"))

    def test_a_label_is_not_added_and_removed_at_once(self):
        self.ask("edit", add_labels=["bug"], remove_labels=["Bug "])
        self.assertEqual((self.github.writes, self.answers()[-1]["state"]), ([], "refused"))

    def test_a_request_that_was_not_stored_is_heard_again(self):
        event = {"type": fr.CHANGE_TYPE, "event_id": "$one", "sender": BOT, "origin_server_ts": fr.now_ms(),
                 "content": {"event_id": "$m", "change_id": "a" * 40, "place": "a/site#5", "act": "close"}}
        with mock.patch.object(fc.json, "dumps", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.changes.hear(ROOM, event)
        self.changes.hear(ROOM, event)
        self.rounds()
        self.assertEqual(len(self.github.writes), 1)

    def test_a_title_is_read_as_it_will_be_written(self):
        self.ask("edit", title="ap\x1b[31mart")
        self.assertEqual((self.github.writes, self.answers()[-1]["state"]), ([], "refused"))

    def test_what_waited_is_checked_by_the_settings_of_today(self):
        self.ask("edit", body="a quiet name", rounds=0)
        self.issues.excluded = re.compile("quiet name")
        self.rounds()
        self.assertEqual((self.github.writes, self.answers()[-1]["state"]), ([], "refused"))

    def test_many_empty_lines_are_read_quickly(self):
        start = time.monotonic()
        with self.assertRaises(fi.Refused):
            fc.foot({"body": "\n" * 60_000 + "x", "author_association": "OWNER"})
        self.assertLess(time.monotonic() - start, 1)

    def test_only_the_bot_asks(self):
        self.ask("close", sender="@qq_1:example.org")
        self.ask("close", change_id="no")
        self.assertEqual((self.github.writes, self.answers()), ([], []))

    def test_the_same_request_twice_is_done_once(self):
        for _ in range(2):
            self.ask("close", change_id="a" * 40)
        self.assertEqual((len(self.github.writes), [a["state"] for a in self.answers()]), (1, ["done", "done"]))

    def test_github_away_is_told_once_and_the_order_is_kept(self):
        self.github.down = fi.GhError("HTTP 502")
        self.ask("edit", title="one")
        self.ask("edit", title="two")
        for _ in range(8):
            self.soon()
        self.assertEqual([(a["state"], a.get("waits")) for a in self.answers()], [("failed", True)])
        self.github.down = None
        self.fresh()
        for _ in range(3):
            self.soon()
        self.assertEqual([content["title"] for _, _, content in self.github.writes], ["one", "two"])
        self.assertEqual([a["state"] for a in self.answers()], ["failed", "done", "done"])
        self.assertNotIn("waits", self.answers()[-1])

    def test_a_limit_of_github_holds_the_new_issues_as_well(self):
        self.github.down = fi.Limited(300)
        self.ask("close")
        self.assertGreater(self.issues.closed_until, fr.now_ms() + 200_000)
        self.assertEqual([(a["state"], a["waits"]) for a in self.answers()], [("failed", True)])

    def test_a_clear_refusal_of_github_ends_it(self):
        with mock.patch.object(self.github, "_api", side_effect=lambda path, content=None, method="": self.github.items[path] if content is None
                               else (_ for _ in ()).throw(fi.GhError("gh: Validation Failed (HTTP 422)"))):
            self.ask("close")
        self.assertEqual([a["state"] for a in self.answers()], ["refused"])

    def test_the_command_that_is_run(self):
        run = mock.Mock(return_value=mock.Mock(returncode=0, stdout="HTTP/2.0 200 OK\n\n{}", stderr=""))
        fc.GitHub(run)._write("PATCH", "repos/a/site/issues/5", {"state": "open"})
        self.assertEqual(run.call_args[0][0], ["gh", "api", "--include", "repos/a/site/issues/5", "--method", "PATCH", "--input", "-"])
        self.assertEqual(json.loads(run.call_args[1]["input"]), {"state": "open"})
        fc.GitHub(run)._api("repos/a/site/issues/5/labels/bug", {}, "DELETE")
        self.assertEqual(run.call_args[0][0][3:6], ["repos/a/site/issues/5/labels/bug", "--method", "DELETE"])


if __name__ == "__main__":
    unittest.main()
