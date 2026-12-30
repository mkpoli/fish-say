import concurrent.futures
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
from pathlib import Path
from unittest import mock

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parents[1])]
import state_folder  # noqa: F401
import fish_pages as fp
import fish_replies as fr
from test_replies import BOT, IDS, ROOM, Base, message

POEM = "⿰氵青明时节雨纷纷\n路上行人欲断魂"


def png(width=900, height=700, end=b"\x00\x00\x00\x00IEND\xaeB`\x82"):
    return (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
        + struct.pack(">II", width, height)
        + b"\x08\x02\x00\x00\x00\x00\x00\x00\x00"
        + b"\x00\x00\x00\x01IDAT\x00\x00\x00\x00\x00"
        + end
    )


class AtOnce:
    def submit(self, work, *args):
        done = concurrent.futures.Future()
        try:
            done.set_result(work(*args))
        except BaseException as error:
            done.set_exception(error)
        return done


class Input(io.BytesIO):
    def close(self):
        self.text = self.getvalue().decode()
        super().close()


class Program:
    """The drawing program as the listener sees it."""

    def __init__(self, line):
        self.line, self.stdin, self.code = line, Input(), None

    def poll(self):
        return self.code

    def draws(self, picture=None, code=0, **report):
        at = {name: Path(self.line[self.line.index(name) + 1]) for name in ("--out", "--report")}
        at["--out"].write_bytes(png() if picture is None else picture)
        at["--report"].write_text(json.dumps({"width": 900, "height": 700, "missing": [], "kanjivg": False, **report}))
        self.code = code


class Drawing(Base):
    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        for style in ("regular", "serif"):
            (self.home / "exports" / style).mkdir(parents=True)
        self.settings = fp.Settings(self.home / "code" / "draw.js", self.home / "code", {style: self.home / "exports" / style for style in ("regular", "serif", "woodblock")})
        self.programs, self.stopped, self.uploads, self.said = [], [], [], {}
        ask = self.client.request

        def request(method, path, **more):
            if method == "GET" and "/event/" in path:
                found = self.said.get(urllib.parse.unquote(path.rsplit("/", 1)[1]))
                return (200, json.dumps(found).encode()) if found else (404, b"{}")
            return ask(method, path, **more)

        self.client.request = request
        self.client.upload = lambda name, mime, raw: self.uploads.append(raw) or "mxc://example.org/page"
        self.fresh()
        self.write("$m")

    def fresh(self, **more):
        self.pages = self.listener.pages = fp.Pages(self.store, self.settings, self.client, bot_id=BOT, folder=self.home / "work", ignored=frozenset({IDS}),
                                                    start=self.begin, stop=lambda: self.stopped.append(1), pool=AtOnce(), say=self.lines.append, **more)

    def begin(self, line, **more):
        self.programs.append(Program(line))
        return self.programs[-1]

    def write(self, event_id, **more):
        self.said[event_id] = message(event_id, "按原文排版排出来", **more)

    def ask(self, number=1, event_id="$m", *, sender=BOT, age=0, **fields):
        self.hear({"type": fr.PAGE_TYPE, "event_id": "$ask", "sender": sender, "origin_server_ts": fr.now_ms() - age,
                   "content": {"event_id": event_id, "page_id": f"{number:040x}", "text": POEM, "style": "regular", "vertical": False, "wrap": 0, **fields}})
        self.pages.tick()

    def answers(self):
        return [content for path, content in self.client.sent if fr.PAGE_STATE_TYPE in path]

    def whys(self):
        return [answer.get("why") for answer in self.answers() if answer["state"] == "failed"]

    def later(self, seconds):
        with self.store.db:
            self.store.db.execute("UPDATE pages SET begun=begun-?", (seconds * 1000,))

    def test_a_text_is_drawn_and_sent(self):
        self.ask(title="清明", vertical=True, wrap=20)
        self.assertEqual(self.answers(), [])
        self.pages.tick()
        self.assertEqual([answer["state"] for answer in self.answers()], ["drawing"])
        program, folder = self.programs[0], self.pages.folder
        self.assertEqual(program.stdin.text, POEM)
        self.assertNotIn(POEM, " ".join(program.line))
        self.assertTrue({"--title=清明", "--vertical", "--wrap"} <= set(program.line))
        program.draws(missing=["⿰丶丶"], kanjivg=True, code=1)
        self.pages.tick()
        self.pages.tick()
        done = self.answers()[-1]
        self.assertEqual((done["state"], done["url"], done["w"], done["missing"], done["kanjivg"], done["event_id"]),
                         ("done", "mxc://example.org/page", 900, ["⿰丶丶"], True, "$m"))
        self.assertEqual(self.uploads, [png()])
        self.assertFalse(folder.exists() or self.pages.busy)
        self.assertEqual(self.store.db.execute("SELECT request FROM pages").fetchone()[0], "")

    def test_a_second_one_meanwhile_is_told_so_at_once(self):
        self.ask()
        self.ask(2)
        self.pages.tick()
        self.assertEqual((self.whys(), len(self.programs)), (["busy"], 1))
        self.assertTrue(self.pages.busy)

    def test_the_same_request_is_taken_once(self):
        self.ask()
        self.programs[0].draws()
        for _ in range(3):
            self.pages.tick()
        self.ask()
        self.assertEqual(len(self.programs), 1)

    def test_old_and_strange_requests_get_no_answer(self):
        self.ask(age=61_000)
        self.ask(sender="@qq_12345:example.org")
        self.ask(page_id="../x")
        self.assertEqual((self.programs, self.answers()), ([], []))

    def test_wrong_fields_are_invalid(self):
        wrong = [{"text": ""}, {"text": "字" * 601}, {"text": "a\u202eb"}, {"text": "a\u2028b"}, {"text": "a\tb"}, {"title": "a\nb"}, {"title": "題" * 41}, {"style": "sans"},
                 {"style": "../x"}, {"wrap": True}, {"wrap": 3}, {"vertical": 1}, {"size": 900}, {"text": 5}, {"style": "woodblock"}]
        for number, fields in enumerate(wrong):
            self.ask(number, **fields)
        self.assertEqual((self.whys(), self.programs), (["invalid"] * len(wrong), []))

    def test_variants_stay_as_they_were_written(self):
        text = "神\ufa19 葛\U000e0100 e\u0301"
        self.ask(text=text)
        self.assertEqual(self.programs[0].stdin.text, text)

    def test_only_a_fresh_message_of_a_person_in_this_room_counts(self):
        self.write("$old", ts=fr.now_ms() - 601_000)
        self.write("$bot", sender=BOT)
        self.write("$ids", sender=IDS)
        for number, event in enumerate(("$old", "$bot", "$ids", "$elsewhere")):
            self.ask(number, event)
        self.assertEqual((self.whys(), self.programs), (["invalid"] * 4, []))

    def test_the_hour_has_room_for_six_of_a_member_and_thirty_in_all(self):
        def draw(number, sender):
            self.write("$m", sender=sender)
            self.ask(number)
            if self.pages.busy:
                self.programs[-1].draws()
                for _ in range(3):
                    self.pages.tick()

        for number in range(7):
            draw(number, "@one:example.org")
        self.assertEqual((len(self.programs), self.whys()), (6, ["limit"]))
        for number in range(7, 40):
            draw(number, f"@many{number}:example.org")
        self.assertEqual(len(self.programs), 30)
        self.later(3601)
        draw(50, "@one:example.org")
        self.assertEqual(len(self.programs), 31)

    def test_people_behind_one_bridge_account_are_counted_apart(self):
        for number in range(7):
            self.write("$m", **{"com.beeper.per_message_profile": {"id": f"p{number}", "displayname": "x"}})
            self.ask(number)
            self.programs[-1].draws()
            for _ in range(3):
                self.pages.tick()
        self.assertEqual((len(self.programs), self.whys()), (7, []))

    def test_each_way_to_fail_has_its_word(self):
        for number, (code, why) in enumerate(((2, "invalid"), (3, "timeout"), (4, "tool"), (137, "tool"))):
            self.ask(number)
            self.programs[-1].code = code
            self.pages.tick()
            self.assertEqual(self.whys()[-1], why)
        self.ask(9)
        self.later(80)
        self.pages.tick()
        self.assertEqual((self.whys()[-1], self.stopped, self.pages.busy), ("timeout", [1], False))

    def test_only_a_picture_of_fair_size_is_sent(self):
        for number, picture in enumerate((b"GIF89a", png(5000, 4001), png(0, 10), png(end=b""), png() + b"x" * fp.MAX_BYTES, b"")):
            self.ask(number)
            self.programs[-1].draws(picture)
            self.pages.tick()
            self.assertEqual(self.whys()[-1], "tool")
            self.later(4000)
        self.assertEqual(self.uploads, [])

    def test_a_link_in_place_of_the_picture_is_not_followed(self):
        self.ask()
        self.programs[0].draws()
        page = self.pages.folder / "page.png"
        page.rename(self.home / "other.png")
        page.symlink_to(self.home / "other.png")
        self.pages.tick()
        self.assertEqual((self.whys(), self.uploads), (["tool"], []))

    def test_an_upload_that_fails_does_not_end_the_listener(self):
        def upload(*_):
            sys.exit("HTTP 413")

        self.client.upload = upload
        self.ask()
        self.programs[0].draws()
        self.pages.tick()
        self.pages.tick()
        self.assertEqual(self.whys(), ["upload"])

    def test_a_drawing_cut_off_by_a_restart_ends_as_failed(self):
        self.ask()
        folder = self.pages.folder
        self.fresh()
        self.pages.tick()
        self.assertEqual((self.whys(), self.stopped, folder.exists(), self.pages.busy), (["tool"], [1], False, False))
        self.ask()
        self.assertEqual(len(self.programs), 1)

    def test_an_answer_that_was_not_sent_is_tried_again(self):
        self.client.fail = True
        self.ask(style="sans")
        self.assertEqual(self.answers(), [])
        self.client.fail = False
        with self.store.db:
            self.store.db.execute("UPDATE pages SET tell=1")
        self.pages.tick()
        self.assertEqual(self.whys(), ["invalid"])

    def test_one_answer_goes_out_in_a_round(self):
        self.client.fail = True
        for number in range(3):
            self.ask(number, style="sans")
        self.client.fail = False
        with self.store.db:
            self.store.db.execute("UPDATE pages SET tell=1")
        for sent in (1, 2, 3, 3):
            self.pages.tick()
            self.assertEqual(len(self.answers()), sent)

    def test_a_store_that_cannot_be_written_leaves_nothing_hanging(self):
        """Every write fails once, at whatever step it comes."""
        real = fp.Pages._set
        for at in range(1, 7):
            self.setUp()
            count = 0

            def once(pages, page_id, **values):
                nonlocal count
                count += 1
                if count == at:
                    raise sqlite3.OperationalError("database is locked")
                real(pages, page_id, **values)

            with mock.patch.object(fp.Pages, "_set", once):
                for step in range(9):
                    try:
                        if not step:
                            self.ask()
                        else:
                            self.pages.tick()
                    except sqlite3.OperationalError:
                        pass
                    if step == 3:
                        self.programs[0].draws()
            states = [tuple(row) for row in self.store.db.execute("SELECT state,told FROM pages")]
            self.assertEqual((states, len(self.programs), self.pages.busy), ([("done", 1)], 1, False), at)

    def test_a_folder_that_cannot_be_made_ends_the_drawing_only(self):
        """And the store fails right after it."""
        real, calls = fp.Pages._set, []

        def second(pages, page_id, **values):
            calls.append(values)
            if len(calls) == 2:
                raise sqlite3.OperationalError("database is locked")
            real(pages, page_id, **values)

        with mock.patch.object(fp.tempfile, "mkdtemp", side_effect=OSError), mock.patch.object(fp.Pages, "_set", second):
            with self.assertRaises(sqlite3.OperationalError):
                self.ask()
            self.pages.tick()
        self.pages.tick()
        self.assertEqual((self.whys(), self.programs, self.pages.page_id), (["tool"], [], ""))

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

        with (mock.patch.object(self.listener, "cycle", cycle), mock.patch.object(self.pages, "_look", side_effect=AttributeError("x")),
              self.assertRaises(Over)):
            self.listener.run()
        self.assertEqual((self.whys(), self.pages.page_id), (["tool"], ""))
        self.assertIn("pages: AttributeError", self.lines)

    def test_a_chat_server_that_hangs_does_not_hold_the_round(self):
        gate = threading.Event()
        self.addCleanup(gate.set)
        ask = self.client.request

        def slow(method, path, **more):
            if method == "PUT":
                gate.wait(10)
            return ask(method, path, **more)

        self.client.request = slow
        self.pages.teller = concurrent.futures.ThreadPoolExecutor(1)
        began = time.monotonic()
        self.ask()
        self.pages.tick()
        self.programs[0].draws()
        for _ in range(3):
            self.pages.tick()
        self.assertLess(time.monotonic() - began, 5)
        self.assertEqual(self.answers(), [])
        gate.set()
        for _ in range(4):
            concurrent.futures.wait([self.pages.telling[2]] if self.pages.telling else [], timeout=5)
            self.pages.tick()
        self.assertEqual([answer["state"] for answer in self.answers()], ["drawing", "done"])
        self.assertEqual(self.store.db.execute("SELECT told FROM pages").fetchone()[0], 1)

    def test_a_request_the_store_lost_sight_of_ends_as_failed(self):
        with mock.patch.object(fp.Pages, "_fail", side_effect=sqlite3.OperationalError), self.assertRaises(sqlite3.OperationalError):
            self.ask(style="sans")
        self.pages.tick()
        self.assertEqual(self.whys(), ["tool"])

    def test_a_single_pass_answers_and_draws_nothing(self):
        self.fresh(once=True)
        self.ask()
        self.pages.finish()
        self.assertEqual((self.whys(), self.programs, self.pages.busy), (["tool"], [], False))

    def test_the_listener_asks_for_these_events_only_when_it_draws(self):
        self.assertIn(fr.PAGE_TYPE, self.listener._types())
        self.listener.pages = None
        self.assertNotIn(fr.PAGE_TYPE, self.listener._types())
        self.ask()
        self.assertEqual(self.programs, [])


class Setting(unittest.TestCase):
    def test_every_module_is_in_the_package(self):
        root = Path(__file__).resolve().parents[1]
        listed = tomllib.loads((root / "pyproject.toml").read_text())
        self.assertEqual({path.name for path in root.glob("fish_*.py")}, set(listed["tool"]["hatch"]["build"]["targets"]["wheel"]["packages"]))

    def test_it_is_off_without_a_table_and_strict_with_one(self):
        self.assertIsNone(fp.Settings.load(None))
        good = {"command": "/opt/draw/bin/draw.js", "code": "/opt/draw", "exports": {"serif": "/opt/exports/serif"}}
        self.assertEqual(fp.Settings.load(good).exports, {"serif": Path("/opt/exports/serif")})
        for change in ({"command": "/bin/sh"}, {"exports": "/opt/exports"}, {"exports": {"serif": "exports"}}, {"exports": {"serif": "/opt/a:/etc"}}, {"exports": {"comic": "/opt/a"}},
                       {"exports": {}}, {"more": "x"}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                fp.Settings.load({**good, **change})


PROBE = """
const fs = require('node:fs'), net = require('node:net'), dgram = require('node:dgram')
const at = name => process.argv[process.argv.indexOf(name) + 1], tried = {}
const see = (name, work) => { try { work(); tried[name] = 'open' } catch (error) { tried[name] = error.code } }
see('home', () => { if (fs.readdirSync('HOMEFOLDER').some(name => name.startsWith('.config') || name === '.ssh')) throw { code: 'seen' } })
see('code', () => fs.writeFileSync(__filename + '.x', 'x'))
see('mnt', () => fs.readdirSync('/mnt/c'))
const text = fs.readFileSync(0, 'utf8')
const socket = net.connect(443, '1.1.1.1')
const end = how => { fs.writeFileSync(at('--out'), 'x'); fs.writeFileSync(at('--report'), JSON.stringify({ text, tried, net: how, env: Object.keys(process.env), uid: process.getuid() })); process.exit(0) }
socket.on('connect', () => end('open')); socket.on('error', error => end(error.code)); setTimeout(() => end('silent'), 5000)
"""


def _units():
    with_node = shutil.which("node") and shutil.which("systemd-run")
    return with_node and subprocess.run(["systemd-run", "--user", "--quiet", "--wait", "--collect", "true"], capture_output=True, check=False).returncode == 0


@unittest.skipUnless(_units(), "needs node and a systemd user session")
class Unit(unittest.TestCase):
    """The real unit, with a program that tries what it must not do."""

    def test_the_program_has_no_network_no_keys_and_no_home(self):
        with tempfile.TemporaryDirectory(dir=Path.home() / ".cache") as name:
            home = Path(name)
            for folder in ("code", "exports/regular", "work"):
                (home / folder).mkdir(parents=True)
            (home / "code/draw.js").write_text(PROBE.replace("HOMEFOLDER", str(Path.home())))
            settings = fp.Settings(home / "code/draw.js", home / "code", {"regular": home / "exports/regular"})
            line = fp.command_line(settings, {"style": "regular", "title": "$HOME %h", "vertical": False, "wrap": 0}, home / "work")
            line = [part.replace(fp.UNIT, f"{fp.UNIT}-test") if part.startswith("--unit=") else part for part in line]
            began = time.monotonic()
            done = subprocess.run(line, input=POEM.encode(), check=False, timeout=30, capture_output=True)
            self.assertEqual((done.returncode, done.stderr), (0, b""))
            seen = json.loads((home / "work/page.json").read_text())
            self.assertLess(time.monotonic() - began, 20)
            self.assertEqual(seen["text"], POEM)
            self.assertEqual(sorted(seen["env"]), ["HOME", "LANG", "PATH"])
            self.assertEqual(seen["net"], "EAFNOSUPPORT")
            self.assertEqual(seen["tried"]["code"], "EROFS")
            self.assertNotEqual(seen["tried"]["mnt"], "open")
            self.assertEqual(seen["tried"]["home"], "open")
            self.assertIn("--title=$HOME %h", line)


class Hardening(unittest.TestCase):
    def test_settings_rejects_home_or_ancestors(self):
        home = Path.home().resolve()
        for bad in (home, home.parent, Path("/")):
            with self.assertRaises(ValueError):
                fp.Settings.load({"command": str(bad / "draw.js"), "code": str(bad), "exports": {"regular": "/opt/exp/regular"}})
            with self.assertRaises(ValueError):
                fp.Settings.load({"command": "/opt/code/draw.js", "code": "/opt/code", "exports": {"regular": str(bad)}})

    def test_read_rejects_fifo_without_blocking(self):
        import os

        with tempfile.TemporaryDirectory() as tmp:
            fifo = Path(tmp) / "page.png"
            os.mkfifo(fifo)
            with self.assertRaises(fp.Failed):
                fp._read(fifo, fp.MAX_BYTES)

    def test_drawing_in_rejects_idatless_png_and_bad_report_types(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            bare_png = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + struct.pack(">II", 900, 700) + b"\x08\x02\x00\x00\x00IEND\xaeB`\x82"
            (folder / "page.png").write_bytes(bare_png)
            (folder / "page.json").write_text('{"missing": [], "kanjivg": false}')
            with self.assertRaises(fp.Failed):
                fp.drawing_in(folder)

            (folder / "page.png").write_bytes(png())
            for bad_json in ('{"missing": "oops", "kanjivg": false}', '{"missing": [1], "kanjivg": false}', '{"missing": [], "kanjivg": "false"}'):
                (folder / "page.json").write_text(bad_json)
                with self.assertRaises(fp.Failed):
                    fp.drawing_in(folder)

