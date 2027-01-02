from __future__ import annotations

import json
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import state_folder  # noqa: F401

import fish_say

ITEM = {"n": 88, "now": "免", "to": "兔", "found": "a dot", "places": [
    {"page": "book:222", "box": [1, 2, 3, 4], "line": 15, "nth": 2, "id": "aq4g0000", "reading": "他故切", "gloss": "毛可為筆"}]}


class TestPlaces(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.image = self.folder / "sheet-1.png"
        self.image.write_bytes(b"\x89PNG")

    def send(self, items, *args: str) -> list[dict]:
        listed = self.folder / "items.json"
        listed.write_text(json.dumps(items))
        output = StringIO()
        with patch.object(fish_say, "MatrixClient") as client, patch.object(
            fish_say, "load_config", return_value=fish_say.Config()
        ), redirect_stdout(output):
            client.return_value.resolve_room.return_value = "!room:example.org"
            fish_say.main(["send", "general", "--dry-run", "--no-model-emoji", "--no-notify", "--places", str(listed), *args, "text"])
        return json.loads(output.getvalue())["payloads"]

    def test_the_picture_carries_the_place_of_each_item(self):
        text, picture = self.send([ITEM], "--image", str(self.image))
        self.assertNotIn(fish_say.PLACES_KEY, text)
        self.assertEqual(picture[fish_say.PLACES_KEY], [{"n": "88", "places": [
            {"page": "book:222", "line": 15, "nth": 2, "id": "aq4g0000", "reading": "他故切", "gloss": "毛可為筆"}]}])

    def test_a_list_that_names_no_place_is_refused(self):
        for items in ([], {}, [{"n": "1"}], [{"n": "1", "places": [{"line": 3}]}], [{"places": [{"page": "b:1"}]}], [ITEM] * 65,
                      [{"n": "1", "places": [{"page": "b:1", "gloss": "字" * 20_000}]}]):
            with self.assertRaises(SystemExit):
                self.send(items, "--image", str(self.image))

    def test_a_post_by_timer_is_marked_in_every_part(self):
        for args, marked in (((), False), (("--scheduled",), True)):
            parts = self.send([ITEM], "--image", str(self.image), *args)
            self.assertEqual([part.get("org.glyphatlas.scheduled", False) for part in parts], [marked, marked])

    def test_places_need_a_picture(self):
        with self.assertRaises(SystemExit):
            self.send([ITEM])


if __name__ == "__main__":
    unittest.main()
