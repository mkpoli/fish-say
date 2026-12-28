import argparse
import base64
import http.client
import json
import re
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parents[1])]
import state_folder  # noqa: F401
import fish_cards as fc
import fish_say

OLD, NEW = "a" * 40, "b" * 40
PNG = b"\x89PNG\r\n\x1a\n"


class Bot:
    """Answers each ⿰ with two parts in the styles it knows, unless the site's link is there."""

    def cards(self, event, user):
        body = event["content"]["body"]
        styles = [style for style, word in (("woodblock", "oodblock"), ("regular", "楷")) if word in body] or ["sans"]
        return [] if "ids.mkpo.li" in body else [
            types.SimpleNamespace(sequence=found, style=style, url=f"https://ids.example.org/og/{found}.png" + ("" if style == "sans" else f"?face={style}"))
            for found in re.findall("⿰..", body) for style in styles]

    def png_dimensions(self, data):
        if not data.startswith(PNG) or len(data) < 9:
            raise RuntimeError

    def card_filename(self, description):
        return f"{ord(description[1]):x}.png"


class Checked(unittest.TestCase):
    def setUp(self):
        place = tempfile.TemporaryDirectory()
        self.addCleanup(place.cleanup)
        self.site, self.drawn, self.newest, self.run_, self.picture = NEW, NEW, NEW, ("completed", "success"), PNG + b"1"
        self.asked, self.release = [], {}
        settings = fc.Settings.load({"engine": "a/engine", "bot": "/nowhere.py", "folder": place.name, "about": "engine|組字",
                                     "sites": {"ids": "https://ids.example.org/api/version"}})

        def get(address):
            self.asked.append(address)
            if address.endswith("version"):
                if self.site is None:
                    raise OSError("404")
                return json.dumps({"han_compose": self.site, **self.release}).encode(), {}
            return self.picture, {"x-han-compose": self.drawn}

        def github(path):
            if "/runs?" in path:
                return {"workflow_runs": [{"status": self.run_[0], "conclusion": self.run_[1]}] if self.run_ else []}
            return {"content": base64.encodebytes(json.dumps({"gitHead": self.newest}).encode()).decode()}
        self.gate = fc.Gate(settings, get=get, bot=Bot(), github=github)

    def held(self, body, seen=""):
        with self.assertRaises(fc.CardError) as caught:
            self.gate.check(body, seen)
        return str(caught.exception)

    def test_other_posts_ask_nobody(self):
        self.site = None
        self.gate.check("The new page is up")
        self.assertEqual(self.asked, [])

    def test_a_post_about_the_engine_waits_for_the_sites(self):
        self.gate.check("The engine draws better")
        self.site = OLD
        self.assertIn("ids draws with aaaaaaaa, the newest is bbbbbbbb", self.held("組字更好看了"))

    def test_a_package_under_way_or_broken_holds_the_post(self):
        for run in (("queued", None), ("in_progress", None), ("completed", "failure"), ("completed", "cancelled"), None):
            with self.subTest(run=run):
                self.run_ = run
                self.held("the engine")

    def test_an_unknown_state_holds_the_post(self):
        for site, newest in ((None, NEW), ("dev", NEW), (NEW, None), ("dev", "dev")):
            with self.subTest(site=site, newest=newest):
                self.site, self.newest = site, newest
                self.held("the engine")

    def test_cards_are_shown_before_the_post_goes_out(self):
        said = self.held("⿰木木 and ⿰女子")
        mark = re.search(r"--cards-seen (\w+)", said)[1]
        for place in re.findall(r"/\S+\.png", said):
            self.assertEqual(Path(place).read_bytes(), self.picture)
        self.assertEqual(said.count(".png"), 2)
        self.held("⿰木木 and ⿰女子", "yes")
        self.gate.check("⿰木木 and ⿰女子", mark)
        self.held("⿰木木 and ⿰女水", mark)
        self.picture = PNG + b"2"
        self.assertIn("have changed", self.held("⿰木木 and ⿰女子", mark))

    def test_a_post_that_only_names_a_character_goes_out_after_the_look(self):
        for site, run in ((NEW, ("in_progress", None)), (NEW, ("completed", "failure")), (OLD, ("completed", "success")), (None, ("completed", "success"))):
            with self.subTest(site=site, run=run):
                self.site, self.run_ = site, run
                body = "喃字⿰木木的讀音 그리고 出處"
                said = self.held(body)
                self.assertIn("can change soon", said)
                self.assertNotIn("deploy", said)
                self.gate.check(body, re.search(r"--cards-seen (\w+)", said)[1])
                self.assertNotIn("--cards-seen", self.held("the engine draws ⿰木木"))

    def test_an_older_or_broken_card_holds_the_post(self):
        self.drawn = OLD
        self.assertIn("older than the site", self.held("⿰木木"))
        self.drawn, self.picture = NEW, b"<html>"
        self.assertIn("no picture", self.held("⿰木木"))

    def test_a_report_is_compared_with_the_card_of_its_style(self):
        said = self.held("The engine: ⿰木木 in Woodblock is fixed")
        self.assertIn("⿰木木  woodblock  ", said)
        self.assertEqual(self.asked[-1], "https://ids.example.org/og/⿰木木.png?face=woodblock")
        self.gate.check("The engine: ⿰木木 in Woodblock is fixed", re.search(r"--cards-seen (\w+)", said)[1])
        said = self.held("engine：楷書「⿰木木」和Woodblock「⿰木木」已修好。")
        self.assertEqual(len(set(re.findall(r"/\S+\.png", said))), 2)
        whole = self.gate.get
        self.gate.get = lambda address: (whole(address)[0], {**whole(address)[1], "x-og-face": "sans"})
        self.assertIn("in sans where woodblock", self.held("The engine: ⿰木木 in Woodblock is fixed"))

    def test_each_release_of_the_site_has_its_own_card_address(self):
        self.release = {"site": "0123456789" * 4}
        self.held("⿰木木 楷")
        self.assertEqual(self.asked[-1], "https://ids.example.org/og/⿰木木.png?face=regular&v=0123456789")
        self.held("⿰木木")
        self.assertEqual(self.asked[-1], "https://ids.example.org/og/⿰木木.png?v=0123456789")
        for wrong in ({"site": "a&b"}, {"site": None}, {}):
            self.release = wrong
            self.held("⿰木木")
            self.assertEqual(self.asked[-1], "https://ids.example.org/og/⿰木木.png")

    def test_a_silent_sans_and_the_python_version_hold_the_post(self):
        for body in ("engine: ⿰木木 in serif is fixed.", "명조 ⿰木木 고쳤습니다", "組字：木版體的⿰木木"):
            with self.subTest(body=body):
                self.assertIn("in Sans", self.held(body))
        for body in ("engine: ⿰木木 파이썬版 수정.", "engine的Python版修好⿰木木", "engine: Python, Woodblock ⿰木木"):
            with self.subTest(body=body):
                self.assertIn("website's engine", self.held(body))
        self.gate.check("The engine: ⿰木木 in Woodblock https://ids.mkpo.li/x")
        for body in ("engine: ⿰木木 in sans-serif is fixed.", "engine: 수정해서 ⿰木木 표시가 좋아졌습니다.", "明朝的書裡寫作⿰木木", "這個字楷書寫作⿰木木",
                     "A Python script found ⿰木木"):
            with self.subTest(body=body):
                self.assertIn("--cards-seen", self.held(body))

    def test_a_card_without_a_header_is_shown_with_a_warning(self):
        whole = self.gate.get
        self.gate.get = lambda address: (whole(address)[0], {})
        said = self.held("⿰木木")
        self.assertIn("older engine", said)
        self.gate.check("⿰木木", said.rsplit("--cards-seen ", 1)[1].split()[0])

    def test_a_broken_answer_holds_the_post(self):
        self.picture = PNG
        self.assertIn("no picture", self.held("⿰木木"))
        whole = self.gate.get
        for part in ("version", ".png"):
            def get(address, part=part):
                if address.endswith(part):
                    raise http.client.IncompleteRead(b"")
                return whole(address)
            with self.subTest(part=part):
                self.gate.get = get
                self.held("⿰木木")

    def test_a_bot_that_cannot_be_read_holds_the_post(self):
        self.gate._bot = None
        self.assertIn("rules could not be read", self.held("hello"))


class Sending(unittest.TestCase):
    def test_force_does_not_lift_it(self):
        cfg = fish_say.Config(homeserver="https://example.org", token="x", cards=mock.Mock())
        args = argparse.Namespace(room="!r:example.org", message=["⿰木木"], image=None, force=True, allow_terms=False, no_model_emoji=True, model=None,
                                  allow_cantonese=False, allow_yuxi=False, single_lang=True, reply_to=None, cards_seen=None)
        client = mock.Mock()
        client.resolve_room.return_value = "!r:example.org"
        with mock.patch.object(fish_say.fish_cards, "Gate") as gate, self.assertRaisesRegex(SystemExit, "not sent: look"):
            gate.return_value.check.side_effect = fc.CardError("look")
            fish_say.cmd_send(args, cfg, client)
        client.api.assert_not_called()


if __name__ == "__main__":
    unittest.main()
