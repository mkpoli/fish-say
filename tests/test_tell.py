"""Private messages of the chat bot to the owner, through the hub."""

import concurrent.futures
import http.server
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parents[1])]
import state_folder  # noqa: F401
import fish_replies as fr
import fish_tell as ft
from test_replies import BOT, ROOM, Base

SETTINGS = ft.Settings("https://hub.example.org/notify", Path("/nowhere"), ("matrix.to", "github.com", "example.org"))
SECRET = "a private wish"


class AtOnce:
    def submit(self, work, *args):
        done = concurrent.futures.Future()
        try:
            done.set_result(work(*args))
        except Exception as error:
            done.set_exception(error)
        return done


def item(**more):
    return {"id": "abcd", "version": 1, "event_id": "$m", "room_id": ROOM, "room": "中文", "who": "Reader", "what": SECRET, "wanted": "", "links": [],
            "notes": [], **more}


class Telling(Base):
    def setUp(self):
        super().setUp()
        self.requests, self.down, self.clock = [], None, 0
        self.fresh()

    def fresh(self):
        self.tell = self.listener.tell = ft.Tell(self.store, self.client, SETTINGS, bot_id=BOT, send=self.hub, pool=AtOnce(), say=self.lines.append)
        self.tell.read = True

    def hub(self, settings, payload):
        self.requests.append(payload)
        if self.down:
            raise self.down
        return {"sent": [entry["key"] for entry in payload["items"]], "updated": [], "skipped": [], "failed": []}

    def give(self, *items):
        self.clock += 1
        self.client.answers["sync"] = {"next_batch": "s", "account_data": {"events": [{"type": ft.TELL_KEY, "content": {"at": self.clock, "items": list(items)}}]}}
        self.listener.cycle(0)
        self.rounds()

    def rounds(self, count=6):
        for _ in range(count):
            self.tell.tick()

    def later(self):
        with self.store.db:
            self.store.db.execute("UPDATE tells SET next=0")
        self.rounds()

    def told(self):
        found = [said for path, said in self.client.sent if path.endswith(ft.TOLD_KEY)]
        return {key: (value["version"], value["state"]) for key, value in found[-1]["items"].items()} if found else None

    def test_a_matter_is_sent_once_and_reported(self):
        self.give(item())
        self.give(item())
        (request,) = self.requests
        self.assertEqual((request["source"], request["items"][0]["key"], request["items"][0]["url"]), ("fish", "abcd", f"https://matrix.to/#/{ROOM}/$m"))
        self.assertEqual(self.told(), {"abcd": (1, "sent")})
        self.assertIn(ft.TELL_KEY, self.client.syncs[-1]["filter"][0])

    def test_a_further_note_goes_out_under_the_same_key(self):
        self.give(item())
        self.give(item(version=2, notes=["and one thing more"]))
        self.assertEqual([request["items"][0]["key"] for request in self.requests], ["abcd", "abcd"])
        self.assertIn("one thing more", self.requests[-1]["items"][0]["body"])
        self.assertEqual(self.told(), {"abcd": (2, "sent")})

    def test_each_matter_has_its_own_request(self):
        self.give(item(), item(id="efgh"))
        self.assertEqual([len(request["items"]) for request in self.requests], [1, 1])

    def test_a_hub_that_is_down_is_tried_again_with_pauses(self):
        self.down = OSError("HTTP 502")
        self.give(item())
        self.assertEqual((len(self.requests), self.told()), (1, {"abcd": (1, "failed")}))
        for _ in range(6):
            self.later()
        pause = self.store.db.execute("SELECT next-at FROM tells").fetchone()[0]
        self.assertEqual((len(self.requests), pause), (7, 60 * ft.MINUTE))
        self.down = None
        self.later()
        self.assertEqual(self.told(), {"abcd": (1, "sent")})

    def test_an_answer_that_does_not_name_the_key_is_none(self):
        for answer in ({}, [], None, {"sent": ["other"]}, {"sent": "abcd"}, {"failed": [{"key": "abcd", "error": "x"}]}):
            self.assertFalse(ft.arrived(answer, "abcd"), answer)

    def test_no_text_in_the_log_or_the_table(self):
        self.down = ValueError(SECRET)
        self.give(item(), item(id="half", room_id="x"))
        self.down = OSError("HTTP 500")
        self.later()
        rows = [tuple(row) for row in self.store.db.execute("SELECT * FROM tells")]
        self.assertNotIn(SECRET, f"{self.lines}{rows}")
        self.assertEqual(self.told(), {"abcd": (1, "failed"), "half": (1, "failed")})

    def test_after_a_restart_the_list_is_read_and_nothing_sent_twice(self):
        self.give(item())
        self.fresh()
        self.tell.read = False
        with mock.patch.object(self.client, "request", side_effect=[(200, json.dumps({"at": 9, "items": [item(), item(id="efgh")]}).encode())] + [(200, b"{}")] * 9):
            self.rounds()
        self.assertEqual([request["items"][0]["key"] for request in self.requests], ["abcd", "efgh"])

    def test_an_older_list_does_not_replace_a_newer_one(self):
        self.give(item(version=3))
        self.tell.hear({"at": 0, "items": []})
        self.assertIn("abcd", self.tell.items)

    def test_a_version_that_comes_during_the_sending_is_sent_too(self):
        waiting = concurrent.futures.Future()
        self.tell.pool = mock.Mock(submit=lambda work, *args: waiting)
        self.give(item())
        self.tell.hear({"at": 50, "items": [item(version=2)]})
        self.tell.pool = AtOnce()
        waiting.set_result(True)
        self.rounds()
        self.assertEqual((len(self.requests), self.told()), (1, {"abcd": (2, "sent")}))

    def test_the_newest_of_two_versions_in_one_list(self):
        self.give(item(version=2, what="new"), item(what="old"))
        self.assertEqual([request["items"][0]["body"] for request in self.requests], ["new"])

    def test_a_long_outage_and_a_long_list_lose_nothing(self):
        self.down = OSError("HTTP 502")
        many = [item(id=f"item{number}") for number in range(250)]
        self.give(*many)
        with self.store.db:
            self.store.db.execute("UPDATE tells SET at=1, next=0")
        self.down = None
        self.give(*many)
        self.rounds(600)
        self.later()  # For the one that was on its way when the hub came back.
        self.assertEqual(set(self.told().values()), {(1, "sent")})
        self.assertEqual(len(self.told()), 250)

    def test_what_is_no_list_does_no_harm(self):
        for content in (None, [], {}, {"at": 1, "items": {}}, {"at": "1", "items": []}, {"at": 1, "items": [None, {}, item(id="../x"), item(version="1"), item(version=True)]}):
            self.tell.hear(content)
        self.rounds()
        self.assertEqual(self.requests, [])


class Message(unittest.TestCase):
    def test_it_fits_and_shows_the_newest_notes_first(self):
        notes = [f"note{number} " + "𠮷" * 190 for number in range(10)]
        made = ft.message(item(what="字" * 900, wanted="w" * 300, notes=notes, more=3), SETTINGS, 12)
        self.assertLessEqual(ft._size(made["body"]), 1900)
        self.assertIn("note9", made["body"])
        shown = made["body"].count("・note")
        self.assertTrue(made["body"].endswith(f"另有{10 - shown + 3}條"))

    def test_nothing_in_it_names_another_receiver_or_key(self):
        made = ft.message(item(chat="1", to="x", slot="s", image={"data": "x"}, priority="high", source="ci", url="https://evil.test"), SETTINGS, 12)
        self.assertEqual(set(made), {"key", "title", "body", "url", "priority"})
        self.assertEqual((made["priority"], made["url"].split("/")[2]), ("normal", "matrix.to"))

    def test_only_known_hosts_are_linked(self):
        links = ["https://rare.example.org/a", "https://evil.test/", "http://github.com/a", "https://github.com@evil.test/", "https://notexample.org/", "https://[x", 5, "https://evil.test\\.github.com/a", "https://evil.test#.github.com"]
        found = [ft.message(item(links=[link]), SETTINGS, 12).get("links") for link in links]
        self.assertEqual([bool(links) for links in found], [True] + [False] * 8)

    def test_control_characters_and_line_breaks_in_a_name(self):
        made = ft.message(item(who="Rea\x1b[31mder\nX", what="one\u202etwo"), SETTINGS, 3)
        self.assertEqual((made["title"], made["body"], made["priority"]), ("大肥魚：Reader X在中文", "onetwo", "low"))


class Hub(unittest.TestCase):
    def test_the_key_does_not_follow_a_redirect(self):
        seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                seen.append((self.path, self.headers["authorization"]))
                self.rfile.read(int(self.headers["content-length"]))
                self.send_response(302 if self.path == "/notify" else 200)
                self.send_header("location", "/other")
                self.end_headers()
                self.wfile.write(b'{"sent": ["abcd"]}')

            do_GET = do_POST

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with tempfile.NamedTemporaryFile("w") as file:
            file.write("key\n")
            file.flush()
            for path, fails in (("/notify", True), ("/good", False)):
                settings = ft.Settings(f"http://127.0.0.1:{server.server_port}{path}", Path(file.name))
                if fails:
                    with self.assertRaisesRegex(OSError, "HTTP 302"):
                        ft.post(settings, {})
                else:
                    self.assertTrue(ft.arrived(ft.post(settings, {}), "abcd"))
        self.assertEqual(seen, [("/notify", "Bearer key"), ("/good", "Bearer key")])

    def test_settings(self):
        self.assertIsNone(ft.Settings.load(None))
        for raw in ({}, {"url": "http://x", "token_file": "y"}, {"url": "https://x"}, {"url": "https://x", "token_file": "y", "tokn": 1}):
            with self.assertRaises(ValueError):
                ft.Settings.load(raw)


if __name__ == "__main__":
    unittest.main()
