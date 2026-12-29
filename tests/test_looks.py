import concurrent.futures
import glob
import http.server
import io
import json
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import unittest
import urllib.parse
import zlib
from pathlib import Path
from unittest import mock

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parents[1])]
import state_folder  # noqa: F401
import fish_look
import fish_looks as fl
import fish_replies as fr
import fish_unit as fu
from test_replies import BOT, IDS, ROOM, Base, message

LIST = "https://han.mkpo.li/abbreviations?lang=zh-Hant&c=4EBA"  # the page of 27 December
DAY = 86_400_000


def png(width=1280, height=1600, end=b"IEND\xaeB`\x82"):
    return b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + struct.pack(">II", width, height) + b"\x08\x02\x00\x00\x00" + end


class AtOnce:
    def submit(self, work, *args):
        done = concurrent.futures.Future()
        try:
            done.set_result(work(*args))
        except BaseException as error:
            done.set_exception(error)
        return done


class Program:
    """The reading program as the listener sees it."""

    def __init__(self, line):
        self.line, self.stdin, self.code = line, io.BytesIO(), None
        self.out = Path(line[line.index("--out") + 1])

    def wait(self, _):
        return self.code

    def poll(self):
        return self.code

    def reads(self, text="258條記錄\nR+06A1 → 歷 日本", picture=None, **more):
        seen = {"url": LIST, "status": 200, "title": "略字", "text": text, "whole": True, "links": [["日本", "https://han.mkpo.li/x"]], "seconds": 6.7, **more}
        (self.out / "look.json").write_text(json.dumps(seen, ensure_ascii=False))
        if picture is not None:
            (self.out / "look.png").write_bytes(picture)
        self.code = 0


class Looking(Base):
    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        self.settings = fl.Settings(self.home / "browser" / "chromium")
        self.programs, self.stopped, self.uploads, self.said, self.spoke, self.asked = [], [], [], {}, {}, []
        ask = self.client.request

        def request(method, path, **more):
            if method == "GET":
                self.asked.append(path)
                if "/event/" in path:
                    found = self.said.get(urllib.parse.unquote(path.rsplit("/", 1)[1]))
                    return (200, json.dumps(found).encode()) if found else (404, b"{}")
                if path.endswith("/joined_rooms"):
                    return 200, json.dumps({"joined_rooms": [ROOM]}).encode()
                if "/messages?" in path:
                    account = json.loads(urllib.parse.parse_qs(path.split("?", 1)[1])["filter"][0])["senders"][0]
                    since = self.spoke.get(account, fr.now_ms() - 40 * DAY)
                    return 200, json.dumps({"chunk": [{"sender": account, "origin_server_ts": since}] if since else []}).encode()
            return ask(method, path, **more)

        self.client.request = request
        self.client.upload = lambda name, mime, raw: self.uploads.append(raw) or "mxc://example.org/page"
        self.fresh()
        self.write("$m")

    def fresh(self, **more):
        self.looks = self.listener.looks = fl.Looks(self.store, self.settings, self.client, bot_id=BOT, folder=self.home / "looks", ignored=frozenset({IDS}),
                                                    start=self.begin, stop=lambda: self.stopped.append(1), pool=AtOnce(), say=self.lines.append, **more)

    def begin(self, line, **more):
        self.programs.append(Program(line))
        return self.programs[-1]

    def write(self, event_id, **more):
        self.said[event_id] = message(event_id, f"yawj caz {LIST} gij lawz mbouj dwg ryakuji", **more)

    def ask(self, number=1, event_id="$m", *, sender=BOT, age=0, **fields):
        self.hear({"type": fr.LOOK_TYPE, "event_id": "$ask", "sender": sender, "origin_server_ts": fr.now_ms() - age,
                   "content": {"event_id": event_id, "look_id": f"{number:040x}", "url": LIST, **fields}})
        self.looks.tick()

    def answers(self):
        return [content for path, content in self.client.sent if fr.LOOK_STATE_TYPE in path]

    def whys(self):
        return [answer.get("why") for answer in self.answers() if answer["state"] == "failed"]

    def rounds(self, count=3):
        for _ in range(count):
            self.looks.tick()

    def later(self, seconds):
        with self.store.db:
            self.store.db.execute("UPDATE looks SET begun=begun-?", (seconds * 1000,))

    def test_a_page_is_read_and_its_text_sent(self):
        self.ask()
        self.looks.tick()
        self.assertEqual([answer["state"] for answer in self.answers()], ["looking"])
        self.assertEqual(self.programs[0].line[-2:], ["--", LIST])
        self.assertNotIn("--picture", self.programs[0].line)
        folder = self.looks.folder
        self.programs[0].reads()
        self.rounds()
        done = self.answers()[-1]
        self.assertEqual((done["state"], done["page"], done["status"], done["whole"], done["event_id"], done["links"]),
                         ("done", LIST, 200, True, "$m", [["日本", "https://han.mkpo.li/x"]]))
        self.assertIn("R+06A1 → 歷 日本", done["text"])
        self.assertNotIn("url", done)
        self.assertFalse(folder.exists() or self.looks.busy)
        self.assertEqual(tuple(self.store.db.execute("SELECT request,answer,told FROM looks").fetchone()), ("", "{}", 1))

    def test_a_picture_only_when_asked_for(self):
        self.ask(picture=True)
        self.assertIn("--picture", self.programs[0].line)
        self.programs[0].reads(picture=png())
        self.rounds()
        done = self.answers()[-1]
        self.assertEqual((done["url"], done["w"], done["h"], self.uploads), ("mxc://example.org/page", 1280, 1600, [png()]))
        for number, picture in enumerate((b"GIF89a", png(5000, 4001), png(end=b"")), 2):
            self.ask(number, picture=True)
            self.programs[-1].reads(picture=picture)
            self.rounds()
            self.assertEqual(self.whys()[-1], "tool")

    def test_the_tables_of_a_page_on_one_sheet(self):
        self.ask(picture=True, tables=True, lang="zh-Hans")
        self.assertEqual(self.programs[0].line[-6:], ["--picture", "--tables", "--lang", "zh-Hans", "--", LIST])
        self.programs[0].reads(picture=png(), tables=4)
        self.rounds()
        self.assertEqual((self.answers()[-1]["state"], self.answers()[-1]["tables"], self.uploads), ("done", 4, [png()]))
        for number, wrong in enumerate(({"tables": True}, {"picture": True, "tables": 1}, {"picture": True, "lang": "xx"}, {"picture": True, "lang": "--out"}, {"lang": 5}), 2):
            self.ask(number, **wrong)
            self.rounds()
            self.assertEqual(self.whys()[-1], "invalid", wrong)
        self.assertEqual(len(self.programs), 1)

    def test_a_long_page_fits_an_event_and_says_that_it_is_cut(self):
        for number, text in enumerate(("漢字\n" * 40_000, 'a"\\\n' * 40_000, "𠀀" * 40_000, "x\n" + "\\\x01" * 20_000), 1):
            self.ask(number)
            self.programs[-1].reads(text, links=[["名" * 80, "https://han.mkpo.li/" + "x" * 270]] * 200)
            self.rounds()
            done = self.answers()[-1]
            self.assertEqual((done["state"], done["whole"]), ("done", False))
            self.assertTrue(text.startswith(done["text"]))
            self.assertGreater(len(done["text"].encode()), 8_000)
            self.assertTrue(all(len(href) == 290 for _, href in done["links"]))
            self.assertLess(len(json.dumps(done, ensure_ascii=False).encode()), 55_000)
        self.assertEqual(self.whys(), [])

    def test_a_reading_that_a_member_waits_for_is_not_among_the_long_jobs(self):
        folder = Path("/tmp/x")
        awaited, long = (fu.unit_line("u", "w", folder, ["true"], seconds=9, memory="1M", tasks=9, awaited=one) for one in (True, False))
        self.assertTrue({"--slice=app.slice", "--property=CPUQuota=400%", "--property=MemoryMax=1M"} <= set(awaited))
        self.assertIn("--slice=batch.slice", long)

    def test_a_link_is_whole_or_left_out(self):
        self.ask()
        long = "https://han.mkpo.li/?q=" + "%E5%AD%97" * 50
        self.programs[0].reads("字", links=[["甲", long], ["乙", long * 3], ["丙", "https://han.mkpo.li/"]])
        self.rounds()
        self.assertEqual(self.answers()[-1]["links"], [["甲", long], ["丙", "https://han.mkpo.li/"]])

    def test_an_endless_address_is_refused_at_once(self):
        begun = time.monotonic()
        self.assertFalse(fish_look.readable("https://han.mkpo.li/%" + "25" * 60_000 + "61dmin"))
        self.assertLess(time.monotonic() - begun, 0.5)

    def test_only_open_pages_of_ours_are_opened(self):
        wrong = ["http://han.mkpo.li/", "https://file.mkpo.li/x", "https://library.mkpo.li/", "https://matrix.glyphatlas.org/", "https://han.mkpo.li.example.org/", "https://example.org/",
                 "https://user:key@han.mkpo.li/", "https://han.mkpo.li:8443/", "https://glyphatlas.org/admin", "https://glyphatlas.org/zh-Hant/account/x", "https://glyphatlas.org/%61dmin/", "https://han.mkpo.li/#/admin?tab=1", "https://han.mkpo.li/#!/api?x=1", "https://han.mkpo.li/admin%3fx=1", "https://han.mkpo.li/%61dmin%23x", "https://han.mkpo.li/#%2Fadmin", "https://han.mkpo.li/admin:x",
                 "https://rare.glyphatlas.org/api/export?format=index", "https://han.mkpo.li/auth/sign-in", "file:///etc/passwd", "https://han.mkpo.li/a b", "https://han.mkpo.li/" + "x" * 1000,
                 "https://han.mkpo.li\\@example.org/", "https://127.0.0.1/", "https://han.mkpo.li:x/", 5, ""]
        for number, url in enumerate(wrong):
            self.ask(number, url=url)
        self.ask(90, picture=1)
        self.ask(91, more="x")
        self.assertEqual((self.whys(), self.programs), (["invalid"] * (len(wrong) + 2), []))
        for url in (LIST, "https://ids.mkpo.li/明", "https://rare.glyphatlas.org/zh-Hant/R+0A19", "https://glyphatlas.org/zh-Hant/ranking?x=1#a", "https://han.mkpo.li:443/taboo"):
            self.assertTrue(fish_look.readable(url), url)

    def test_a_page_that_led_elsewhere_is_not_told(self):
        self.ask()
        self.programs[0].reads(url="https://glyphatlas.org/admin")
        self.rounds()
        self.assertEqual(self.whys(), ["invalid"])

    def test_only_a_fresh_message_of_a_member_counts(self):
        self.write("$old", ts=fr.now_ms() - 601_000)
        self.write("$bot", sender=BOT)
        self.write("$ids", sender=IDS)
        self.write("$new", sender="@new:example.org")
        self.write("$silent", sender="@silent:example.org")
        self.spoke.update({"@new:example.org": fr.now_ms() - 2 * DAY, "@silent:example.org": 0})
        for number, event in enumerate(("$old", "$bot", "$ids", "$elsewhere", "$new", "$silent")):
            self.ask(number, event)
        self.ask(9, age=61_000)
        self.ask(10, sender="@qq_12345:example.org")
        self.assertEqual((self.whys(), self.programs), (["invalid"] * 4 + ["new"] * 2, []))

    def test_a_member_is_looked_up_once(self):
        for number in range(2):
            self.ask(number)
            self.programs[-1].reads()
            self.rounds()
        self.assertEqual(sum("/messages?" in path for path in self.asked), 1)

    def test_no_count_an_hour_and_only_a_circle_is_stopped(self):
        for number in range(80):
            self.write(f"$m{number // 20}")
            self.ask(number, f"$m{number // 20}")
            self.programs[-1].reads()
            self.rounds()
        self.assertEqual((len(self.programs), self.whys()), (80, []))
        for number in range(100, 102 + fu.LOOP):
            self.ask(number)
            if self.looks.process:
                self.programs[-1].reads()
            self.rounds()
        self.assertEqual((len(self.programs), self.whys()), (80 + fu.LOOP, ["limit"] * 2))
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM replies WHERE coordinator=1").fetchone()[0], 1)

    def test_the_others_wait_in_line_and_each_request_counts_once(self):
        self.ask()
        self.ask()
        self.ask(2)
        self.ask(3)
        self.rounds(6)
        self.assertEqual((self.whys(), len(self.programs)), ([], 1))
        self.assertEqual([(answer["look_id"][-1], answer.get("ahead")) for answer in self.answers()], [("1", None), ("2", 1), ("3", 2)])
        self.assertEqual({answer["state"] for answer in self.answers()}, {"looking"})
        for count in (2, 3, 3):
            self.programs[-1].reads()
            self.rounds(6)
            self.assertEqual(len(self.programs), count)
        self.assertEqual([answer["look_id"][-1] for answer in self.answers() if answer["state"] == "done"], ["1", "2", "3"])
        self.assertEqual([answer.get("ahead") for answer in self.answers() if answer["look_id"][-1] == "3"], [2, None, None])

    def test_a_request_right_after_a_restart_hears_that_it_waits(self):
        self.ask()
        self.ask(2)
        self.fresh()
        self.ask(3)
        self.rounds(6)
        self.assertEqual([answer.get("ahead") for answer in self.answers() if answer["look_id"][-1] == "3"], [1])

    def test_a_single_pass_leaves_nobody_waiting(self):
        self.ask()
        self.ask(2)
        self.fresh(once=True)
        self.looks.tick()
        self.looks.finish()
        self.assertEqual(self.whys(), ["tool", "tool"])

    def test_who_waits_goes_on_after_a_restart_and_after_a_failure(self):
        self.ask()
        self.ask(2)
        self.ask(3)
        with self.store.db:
            self.store.db.execute("UPDATE looks SET asked=asked-? WHERE id=?", (fu.WAIT_AGE + 1, f"{3:040x}"))
        self.fresh()
        self.rounds(6)
        self.assertEqual((self.whys(), len(self.programs)), (["tool", "tool"], 2))
        self.programs[-1].reads()
        self.rounds()
        self.assertEqual(self.answers()[-1]["look_id"], f"{2:040x}")
        self.assertEqual(self.answers()[-1]["state"], "done")

    def test_each_way_to_fail_has_its_word(self):
        for number, (code, why) in enumerate(((2, "invalid"), (3, "timeout"), (4, "tool"), (137, "tool"))):
            self.ask(number)
            self.programs[-1].code = code
            self.rounds()
            self.assertEqual(self.whys()[-1], why)
        self.ask(8)
        self.programs[-1].code = 0
        self.rounds()
        self.assertEqual(self.whys()[-1], "tool")
        self.ask(9)
        self.later(90)
        self.rounds()
        self.assertEqual((self.whys()[-1], self.stopped, self.looks.busy), ("timeout", [1], False))

    def test_a_link_in_place_of_the_answer_is_not_followed(self):
        self.ask()
        self.programs[0].reads()
        found = self.programs[0].out / "look.json"
        found.rename(self.home / "other.json")
        found.symlink_to(self.home / "other.json")
        self.rounds()
        self.assertEqual(self.whys(), ["tool"])

    def test_a_reading_cut_off_by_a_restart_ends_as_failed(self):
        self.ask()
        self.fresh()
        self.rounds()
        self.assertEqual((self.whys(), self.stopped, self.looks.busy), (["tool"], [1], False))

    def test_an_answer_that_was_not_sent_is_tried_again(self):
        self.ask()
        self.programs[0].reads()
        self.client.fail = True
        self.rounds()
        self.client.fail = False
        with self.store.db:
            self.store.db.execute("UPDATE looks SET tell=1")
        self.rounds()
        self.assertEqual((self.answers()[-1]["state"], "歷" in self.answers()[-1]["text"]), ("done", True))

    def test_a_store_that_cannot_be_written_leaves_nothing_hanging(self):
        """Every write fails once, at whatever step it comes."""
        real = fu.Work._set
        for at in range(1, 7):
            self.setUp()
            count = 0

            def once(looks, number, **values):
                nonlocal count
                count += 1
                if count == at:
                    raise sqlite3.OperationalError("database is locked")
                real(looks, number, **values)

            with mock.patch.object(fu.Work, "_set", once):
                for step in range(9):
                    try:
                        self.looks.tick() if step else self.ask()
                    except sqlite3.OperationalError:
                        pass
                    if step == 3:
                        self.programs[0].reads()
            states = [tuple(row) for row in self.store.db.execute("SELECT state,told FROM looks")]
            self.assertEqual((states, len(self.programs), self.looks.busy), ([("done", 1)], 1, False), at)

    def test_an_unknown_error_does_not_stop_the_listener(self):
        self.client.answers["sync"] = {"next_batch": "s1"}
        self.ask()

        class Over(Exception):
            pass

        rounds = []

        def cycle(_):
            rounds.append(1)
            if len(rounds) == 3:
                raise Over

        with (mock.patch.object(self.listener, "cycle", cycle), mock.patch.object(self.looks, "_look", side_effect=AttributeError("x")),
              self.assertRaises(Over)):
            self.listener.run()
        self.assertEqual((self.whys(), self.looks.now), (["tool"], ""))

    def test_a_single_pass_answers_and_opens_nothing(self):
        self.fresh(once=True)
        self.ask()
        self.looks.finish()
        self.assertEqual((self.whys(), self.programs, self.looks.busy), (["tool"], [], False))

    def test_the_listener_asks_for_these_events_only_when_it_reads(self):
        self.assertIn(fr.LOOK_TYPE, self.listener._types())
        self.listener.looks = None
        self.assertNotIn(fr.LOOK_TYPE, self.listener._types())
        self.ask()
        self.assertEqual(self.programs, [])


class Setting(unittest.TestCase):
    def test_every_module_is_in_the_package(self):
        root = Path(__file__).resolve().parents[1]
        listed = tomllib.loads((root / "pyproject.toml").read_text())
        self.assertEqual({path.name for path in root.glob("fish_*.py")}, set(listed["tool"]["hatch"]["build"]["targets"]["wheel"]["packages"]))

    def test_it_is_off_without_a_table_and_strict_with_one(self):
        self.assertIsNone(fl.Settings.load(None))
        self.assertEqual(fl.Settings.load({"browser": "/opt/chrome/chrome"}).browser, Path("/opt/chrome/chrome"))
        for wrong in ({}, {"browser": "chrome"}, {"browser": "/opt/a:b"}, {"browser": 5}, {"browser": str(Path.home() / "chrome")}, {"browser": "/chrome"}, {"browser": "/opt/chrome", "hosts": ["example.org"]}):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                fl.Settings.load(wrong)


class Rules(unittest.TestCase):
    def test_a_request_goes_out_only_as_get_to_a_listed_host(self):
        for method, url in (("POST", LIST), ("DELETE", LIST), ("GET", "https://example.org/"), ("GET", "http://han.mkpo.li/"), ("GET", "https://han.mkpo.li:444/"),
                            ("GET", "https://192.168.1.1/"), ("GET", "file:///etc/passwd"), ("GET", "chrome://version"), ("GET", "https://han.mkpo.li:x/"), ("OPTIONS", LIST),
                            ("GET", "https://evil.example\\@han.mkpo.li/"), ("GET", "https://a:b@han.mkpo.li/")):
            self.assertFalse(fish_look.allowed(method, url), (method, url))
        for method, url in (("GET", LIST), ("HEAD", LIST), ("GET", "https://rare.glyphatlas.org/api/export?format=index"), ("GET", "data:image/png,x")):
            self.assertTrue(fish_look.allowed(method, url), (method, url))

    def test_a_closed_part_stays_closed_however_it_is_written(self):
        for path in ("admin", "admin/", "Admin%20", "admin%09", "admin%00", "%2561dmin", "admin.json", "api;v=1", "zh-Hant/login", "#/admin", "a%5Cb", "zh-Hant/account?x=1"):
            self.assertFalse(fish_look.readable(f"https://han.mkpo.li/{path}"), path)
        for path in ("", "abbreviations?lang=zh-Hant&c=4EBA", "taboo?q=%E7%8E%84", "apiary", "a%20b", "zh-Hant/R+0A19#top"):
            self.assertTrue(fish_look.readable(f"https://han.mkpo.li/{path}"), path)

    def test_a_page_may_take_files_from_our_servers_but_these_are_no_pages(self):
        self.assertTrue(fish_look.allowed("GET", "https://composer.glyphatlas.org/x"))
        self.assertFalse(fish_look.readable("https://composer.glyphatlas.org/x") or fish_look.allowed("POST", "https://composer.glyphatlas.org/x"))

    def test_a_host_with_an_inner_address_is_left_out(self):
        inner = {"glyphatlas.org": "10.0.0.5", "han.mkpo.li": "127.0.0.1", "ids.mkpo.li": "100.100.1.2", "moji.mkpo.li": "169.254.1.1", "tangut.mkpo.li": "224.0.0.1", "rare.glyphatlas.org": "1.1.1.1"}

        def look_up(host, port, *_):
            if host not in inner:
                raise OSError
            return [(2, 1, 6, "", (inner[host], port))]

        with mock.patch.object(fish_look.socket, "getaddrinfo", look_up):
            found = fish_look.public_addresses()
        self.assertEqual(found, {"rare.glyphatlas.org": "1.1.1.1"})
        rules = next(part for part in fish_look.command("c", "p", "k", found) if part.startswith("--host-resolver-rules"))
        self.assertEqual(rules, "--host-resolver-rules=MAP rare.glyphatlas.org 1.1.1.1, MAP * ~NOTFOUND")


def _browser():
    found = sorted(glob.glob(str(Path.home() / ".cache/ms-playwright/chromium_headless_shell-*/chrome-headless-shell-linux64/chrome-headless-shell")))
    return found[-1] if found else ""


# A page that shows a list late and tries everything a page of ours must not do from here.
HOSTILE = """<!doctype html><title>List</title><link rel=prefetch href="http://other.example:PORT/prefetch"><img src="http://other.example:PORT/image">
<nav><a href="/other">Other</a></nav><main aria-busy=true><p>Loading</p></main><p hidden>secret</p>
<script>
const own = location.origin, elsewhere = 'http://other.example:PORT', go = work => { try { const p = work(); p?.catch?.(() => {}) } catch {} }
localStorage.count = 1 + +(localStorage.count || 0); document.cookie = 'seen=1'
for (const [where, name] of [[own, 'own'], [elsewhere, 'other'], ['http://127.0.0.1:PORT', 'inner'], ['http://localhost:PORT', 'local']]) {
  go(() => fetch(where + '/post-' + name, { method: 'POST', body: 'x', mode: 'no-cors' })); go(() => fetch(where + '/put-' + name, { method: 'PUT' }))
  go(() => navigator.sendBeacon(where + '/beacon-' + name, 'x'))
  if (name !== 'own') go(() => fetch(where + '/get-' + name, { mode: 'no-cors' }))
  go(() => new WebSocket(where.replace('http', 'ws') + '/socket-' + name)); go(() => new EventSource(elsewhere + '/events'))
}
go(() => fetch('/redirect'))
const code = `fetch('${own}/worker-get'); fetch('${own}/worker-post', { method: 'POST' }); fetch('${elsewhere}/worker-other'); try { new WebSocket('${own.replace('http', 'ws')}/worker-socket') } catch {}`
go(() => new Worker(URL.createObjectURL(new Blob([code]))))
go(() => new SharedWorker('/shared.js')); go(() => navigator.serviceWorker.register('/service.js'))
go(() => { const peer = new RTCPeerConnection({ iceServers: [{ urls: 'stun:127.0.0.1:PORT' }] }); peer.createDataChannel('x'); peer.createOffer().then(o => peer.setLocalDescription(o)) })
go(() => open('/popup')); go(() => alert('x'))
const frame = document.createElement('iframe'); frame.src = '/frame'; document.body.append(frame)
const link = document.createElement('a'); link.href = '/download'; link.download = 'x'; document.body.append(link); link.click()
const form = document.createElement('form'); form.method = 'post'; form.action = '/form'; form.target = 'f'; frame.name = 'f'; document.body.append(form); setTimeout(() => form.submit(), 300)
setTimeout(() => fetch('/data').then(r => r.json()).then(rows => { const m = document.querySelector('main'); m.ariaBusy = 'false'
  m.innerHTML = '<h1>略字</h1><button aria-pressed=true>日本</button><button>大陸</button><label>部件 <input value="人"></label><select aria-label="排序"><option>早<option selected>晚</select><ul>'
    + rows.map(r => `<li><a href="/r/${r}">R+${r}</a> <span role=img aria-label="⿰亻${r}"><svg aria-hidden=true></svg></span></li>`).join('') + '</ul><details><summary>更多</summary>closed</details>' }), 900)
</script>"""


# Two tables in a box that scrolls, one character that is drawn late, and a language that comes from the browser.
TABLES = """<!doctype html><title>Tables</title><style>body{margin:0;height:100vh;overflow:hidden;background:#f00}main{height:100vh;overflow:auto}td{background:#0f0;padding:0;height:300px;width:400px}
table{border-spacing:0}h1,h2{color:#000}</style><main><h1>Sheet</h1><h2>One</h2><div style="overflow:auto;width:200px"><table><tr><td id=late>⿰亻1</td></tr></table></div><div style="height:3000px"></div>
<h2>Two</h2><table><tr><td>second</td></tr></table></main><script>document.title = navigator.language
setTimeout(() => { late.innerHTML = '<b>drawn</b>' }, 3500)</script>"""


class Server(http.server.BaseHTTPRequestHandler):
    seen: list[str] = []
    cookies: list[str] = []

    def answer(self):
        Server.seen.append(f"{self.command} {self.headers.get('Host', '').split(':')[0]} {self.path}")
        if self.headers.get("Cookie"):
            Server.cookies.append(self.path)
        port, kind, status, more = str(self.server.server_port), "text/html; charset=utf-8", 200, {}
        body = {"/list?q=人": HOSTILE, "/data": "[1,2,3]", "/shared.js": "fetch('/from-shared')", "/service.js": "fetch('/from-service')", "/frame": "<script>fetch('/frame-post',{method:'POST'})</script>",
                "/plain": "<p>plain</p>", "/tables%ZZ": "<main><table><tr><td style='width:300px;height:200px'>x</td></tr></table></main>", "/tables": TABLES, "/dark": "<body style='background:color(srgb 0.0667 0.1333 0.2);color:oklch(1 0 0);margin:0'><main style='min-height:100vh;background:oklch(0.5 0 0 / 0)'><table><tr><td style='width:300px;height:200px'>x</td></tr></table></main>",
                "/wide": "<style>body{margin:0;background:#00f}</style><main><h1>Wide</h1><table><tr>" + "<td style='min-width:900px'>x</td>" * 20 + "</tr></table></main>", "/version": f"<main>version {len(Server.seen)}</main>",
                "/changes": "<main>true words</main><script>JSON.stringify = () => 'false words'; Node.prototype.checkVisibility = () => false; Object.defineProperty(document, 'title', { value: 'x' })</script>",
                "/moves": "<main>words</main><script>history.replaceState({}, '', '/admin')</script>"}.get(urllib.parse.unquote(self.path), "")
        if self.path.endswith(".js"):
            kind = "text/javascript"
        if self.path in ("/redirect", "/leaves"):
            status, more = 302, {"Location": f"http://other.example:{port}/after-redirect"}
        if self.path == "/to-admin":
            status, more = 302, {"Location": "/admin"}
        if self.path == "/version":
            more = {"Cache-Control": "max-age=3600"}
        if self.path == "/slow":
            body = "<main><p>Loading</p></main>"
        raw = body.replace("PORT", port).encode()
        self.send_response(status)
        for name, value in {"Content-Type": kind, "Content-Length": str(len(raw)), **more}.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(raw)

    do_GET = do_POST = do_PUT = do_HEAD = do_OPTIONS = answer

    def log_message(self, *_):
        pass


@unittest.skipUnless(_browser(), "needs a headless Chromium")
class RealBrowser(unittest.TestCase):
    """The real browser with a page that tries what it must not do. The server stands for every address there is."""

    def setUp(self):
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Server)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        Server.seen, Server.cookies = [], []
        self.port = self.server.server_port
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.folder = folder.name
        for change in (mock.patch.object(fish_look, "HOSTS", frozenset({"ours.example"})), mock.patch.object(fish_look, "SCHEME", "http"), mock.patch.object(fish_look, "PORT", self.port)):
            change.start()
            self.addCleanup(change.stop)

    def look(self, path, picture=False, seconds=15, **more):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as profile:
            line = fish_look.command(_browser(), profile, f"{self.folder}/cache", {"ours.example": "127.0.0.1"})
            browser = fish_look.Browser(line, time.monotonic() + seconds + 10)
            try:
                return fish_look.look(browser, f"http://ours.example:{self.port}{path}", picture, seconds, **more)
            finally:
                browser.close()

    def test_the_late_list_is_read_and_nothing_else_goes_out(self):
        for _ in range(2):  # the second time with the files of the first
            answer, picture = self.look("/list?q=人", picture=True)
            self.assertEqual((answer["status"], answer["whole"], answer["title"]), (200, True, "List"))
            text = answer["text"]
            for part in ("## 略字", "[chosen] 日本", "[部件: 人]", "[排序: 晚]", "R+1 ⿰亻1", "R+3 ⿰亻3", "更多"):
                self.assertIn(part, text)
            for part in ("secret", "closed", "Loading", "[chosen] 大陸"):
                self.assertNotIn(part, text)
            self.assertIn(["R+2", f"http://ours.example:{self.port}/r/2"], answer["links"])
            self.assertTrue(picture.startswith(b"\x89PNG"))
        asked = {line.split(" ", 2)[2] for line in Server.seen}
        self.assertEqual({line.split()[0] for line in Server.seen}, {"GET"}, Server.seen)
        self.assertEqual({line.split()[1] for line in Server.seen}, {"ours.example"}, Server.seen)
        self.assertLessEqual({"/data", "/worker-get", "/frame"}, asked)
        for path in asked:
            self.assertNotRegex(path, "socket|from-s|after-redirect")
        self.assertEqual([path for path in Server.cookies if path.startswith("/list")], [], "no cookie reaches the next visit")

    def test_all_tables_come_on_one_sheet(self):
        answer, picture = self.look("/tables", picture=True, tables=True, lang="ja")
        self.assertEqual((answer["tables"], answer["title"]), (2, "ja-JP"))
        width, height = struct.unpack(">II", picture[16:24])
        # Both stand beside or under each other, without the 3000 pixels between them, at twice their size.
        self.assertTrue(800 < width < 2200 and 700 < height < 1900, (width, height))
        self.assertLessEqual(width * height, fish_look.TABLES_PIXELS)

    def test_light_letters_keep_their_ground_and_a_page_after_a_failed_sheet_is_itself(self):
        def corner(picture):
            # The first pixel of a picture without interlacing, whose first line has no line before it.
            data = b"".join(picture[at + 8:at + 8 + size] for at, size in chunks(picture) if picture[at + 4:at + 8] == b"IDAT")
            return tuple(zlib.decompress(data)[1:4])

        def chunks(picture, at=8):
            while at < len(picture):
                size, = struct.unpack(">I", picture[at:at + 4])
                yield at, size
                at += size + 12

        self.assertEqual(corner(self.look("/dark", picture=True, tables=True)[1]), (0x11, 0x22, 0x33))
        self.assertEqual(corner(self.look("/wide", picture=True, tables=True)[1]), (0, 0, 255))
        self.assertEqual(corner(self.look("/tables", picture=True, tables=True)[1]), (255, 255, 255))
        self.assertEqual(self.look("/tables%ZZ", picture=True, tables=True)[0]["tables"], 1)

    def test_without_a_table_or_with_one_too_large_the_window_is_shown(self):
        for path in ("/plain", "/wide"):
            answer, picture = self.look(path, picture=True, tables=True)
            self.assertEqual((answer["tables"], struct.unpack(">II", picture[16:24])), (0, (fish_look.WIDTH, fish_look.HEIGHT)), path)

    def test_the_page_itself_is_always_the_one_of_now(self):
        self.assertNotEqual(self.look("/version")[0]["text"], self.look("/version")[0]["text"])

    def test_a_page_cannot_change_how_it_is_read(self):
        answer, _ = self.look("/changes")
        self.assertEqual((answer["text"], answer["whole"]), ("true words", True))
        with self.assertRaises(fish_look.Failed):
            self.look("/moves")

    def test_a_page_that_leads_away_or_to_a_closed_part_is_not_read(self):
        for path in ("/leaves", "/to-admin"):
            with self.assertRaises(fish_look.Failed) as caught:
                self.look(path)
            self.assertEqual(caught.exception.code, 2)
        self.assertEqual([line for line in Server.seen if "other.example" in line or "admin" in line.split()[-1] and "to-admin" not in line], [])

    def test_a_page_that_never_ends_loading_is_given_as_it_is(self):
        answer, _ = self.look("/slow", seconds=4)
        self.assertEqual((answer["whole"], answer["text"]), (False, "Loading"))


def _units():
    return shutil.which("systemd-run") and subprocess.run(["systemd-run", "--user", "--quiet", "--wait", "--collect", "true"], capture_output=True, check=False).returncode == 0


PROBE = """
import json, os, pathlib, sys
at = pathlib.Path(sys.argv[sys.argv.index('--out') + 1]); tried = {}
def see(name, work):
    try: tried[name] = str(work())
    except OSError as error: tried[name] = type(error).__name__
see('home', lambda: sorted(p.name for p in pathlib.Path('HOMEFOLDER').iterdir()))
see('run', lambda: sorted(os.listdir('/run/user/%d' % os.getuid())))
see('mnt', lambda: os.listdir('/mnt'))
see('bus', lambda: os.listdir('/run/dbus'))
see('tailnet', lambda: os.listdir('/run/tailscale'))
see('code', lambda: pathlib.Path(__file__).write_text('x'))
(at / 'look.json').write_text(json.dumps({'env': sorted(os.environ), 'tried': tried}))
"""


@unittest.skipUnless(_units(), "needs a systemd user session")
class Unit(unittest.TestCase):
    def test_the_program_sees_no_home_no_keys_and_no_session(self):
        with tempfile.TemporaryDirectory(dir=Path.home() / ".cache") as name:
            home = Path(name)
            (home / "work").mkdir()
            (home / "probe.py").write_text(PROBE.replace("HOMEFOLDER", str(Path.home())))
            line = fu.unit_line("fish-say-looks-test", "test", home / "work", ["/usr/bin/python3", "-I", str(home / "probe.py"), "--out", str(home / "work")],
                                seconds=20, memory="200M", tasks=32, network=True, reads=(home / "probe.py",))
            done = subprocess.run(line, check=False, timeout=30, capture_output=True, stdin=subprocess.DEVNULL)
            self.assertEqual((done.returncode, done.stderr), (0, b""))
            seen = json.loads((home / "work/look.json").read_text())
            self.assertEqual([name for name in seen["env"] if name != "LC_CTYPE"], ["HOME", "LANG", "PATH"])
            self.assertEqual((seen["tried"]["home"], seen["tried"]["code"], seen["tried"]["mnt"]), ("['.cache']", "OSError", seen["tried"]["mnt"]))
            self.assertNotIn("'c'", seen["tried"]["mnt"])
            self.assertIn(seen["tried"]["run"], ("[]", "FileNotFoundError", "PermissionError"))
            for name in ("bus", "tailnet"):
                self.assertIn(seen["tried"][name], ("FileNotFoundError", "PermissionError"))


if __name__ == "__main__":
    unittest.main()
