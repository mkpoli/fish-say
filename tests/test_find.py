from __future__ import annotations

import contextlib
import io
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import state_folder  # noqa: F401
import fish_say


class FakeClient:
    """A room with `count` messages, the newest at `count` ms."""

    def __init__(self, count: int) -> None:
        self.count = count
        self.cfg = fish_say.Config()

    def room_members(self, rid: str) -> dict[str, str]:
        return {}

    def api(self, method: str, path: str, allow_error: bool = False) -> dict | None:
        newest = int(path.split("from=")[1]) if "from=" in path else self.count
        oldest = max(0, newest - 100)
        chunk = [{"type": "m.room.message", "event_id": f"${n}", "origin_server_ts": n, "content": {"body": "x"}}
                 for n in range(newest, oldest, -1)]
        return {"chunk": chunk, "end": str(oldest) if oldest else None}


class TestFindSince(unittest.TestCase):
    def read(self, count: int, since_ms: int) -> tuple[int, str]:
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rows = fish_say._fetch_room_messages(FakeClient(count), "!r", "zh", limit=80, since_ms=since_ms,
                                                 sender_q=None, match_q=None)
        return len(rows), err.getvalue()

    def test_reads_back_to_the_time_in_a_busy_room(self) -> None:
        self.assertEqual(self.read(9000, 1001), (8000, ""))

    def test_whole_room_newer_than_the_time(self) -> None:
        self.assertEqual(self.read(250, 0), (250, ""))

    def test_says_so_when_it_stops_early(self) -> None:
        with mock.patch.object(fish_say, "MAX_SINCE_PAGES", 2):
            count, said = self.read(9000, 1001)
        self.assertEqual(count, 200)
        self.assertIn("older ones may be missing", said)


if __name__ == "__main__":
    unittest.main()
