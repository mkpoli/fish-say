"""Pages of our own sites that the chat bot wants to read as a visitor sees them.

The bot names an address. The page is opened in a headless browser on this computer by fish_look.py, in a unit that has a
network and nothing else, and its text goes back in one room event. The text is data: nothing in it is followed.
"""

from __future__ import annotations

import bisect
import dataclasses
import json
import struct
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import fish_issues as fi
import fish_look
import fish_replies as fr
import fish_unit as fu
import fish_votes as fv

MEMBER_DAYS = 3
NEWCOMER_SECONDS = 3600  # until the rooms are searched again for an earlier message
MEMORY = "1500M"
MAX_ANSWER = 50_000  # bytes of the answer, since an event may hold 65,536 with everything around it
MAX_BYTES, MAX_PIXELS = 8 * 1024 * 1024, 20_000_000


@dataclasses.dataclass(frozen=True)
class Settings:
    browser: Path  # a headless Chromium, in a folder of its own

    @classmethod
    def load(cls, raw: Mapping[str, Any] | None) -> Settings | None:
        if raw is None:
            return None
        try:
            if set(raw) != {"browser"}:
                raise ValueError
            browser = fu.folder_path(raw["browser"])
            if Path.home().resolve().is_relative_to(browser.parent):
                raise ValueError  # The unit sees the browser's folder.
            return cls(browser)
        except ValueError:
            raise ValueError("[looks] takes browser, the absolute path of a headless Chromium in a folder of its own") from None


class Looks(fu.Work):
    kind, key, state_type, doing = "looks", "look_id", fr.LOOK_STATE_TYPE, "looking"
    seconds = int(fish_look.SECONDS) + 20

    def __init__(self, store: fr.Store, settings: Settings, client: Any, *, folder: Path, **more: Any) -> None:
        self.settings, self.cache = settings, fu.folder_path(str(folder.with_name(f"{folder.name}-cache")))
        self.members: set[str] = set()
        self.newcomers: dict[str, float] = {}
        super().__init__(store, client, folder=folder, **more)

    def request_of(self, content: Mapping[str, Any]) -> dict[str, Any] | None:
        url, picture, tables, lang = content.get("url"), content.get("picture", False), content.get("tables", False), content.get("lang", "")
        if (set(content) - {"url", "picture", "tables", "lang"} or not isinstance(url, str) or not isinstance(picture, bool) or not isinstance(tables, bool)
                or not isinstance(lang, str) or lang and lang not in fish_look.LANGS or tables and not picture or not fish_look.readable(url)):
            return None
        return {"url": url, "picture": picture, "tables": tables, "lang": lang}

    def command_line(self, request: Mapping[str, Any], folder: Path) -> list[str]:
        # The browser keeps the files of our sites here between two pages. Cookies and storage are in its profile, which is thrown away.
        self.cache.mkdir(parents=True, exist_ok=True)
        program = Path(fish_look.__file__).resolve()
        return fu.unit_line(self.unit_name(folder), "A page of ours for the chat bot", folder,
                            ["/usr/bin/python3", "-I", str(program), "--browser", str(self.settings.browser), "--out", str(folder), "--cache", str(self.cache),
                             *(["--picture"] if request["picture"] else []), *(["--tables"] if request.get("tables") else []),
                             *(["--lang", request["lang"]] if request.get("lang") else []), "--", request["url"]],
                            seconds=self.seconds + 5, memory=MEMORY, tasks=256, network=True, awaited=True, reads=(program, self.settings.browser.parent), writes=(self.cache,))

    def look_at(self, said: Mapping[str, Any]) -> None:
        account = said["sender"]
        if account in self.members:
            return
        if time.monotonic() - self.newcomers.get(account, -NEWCOMER_SECONDS) < NEWCOMER_SECONDS:
            raise fu.Failed("new")

        def read(path: str) -> dict[str, Any]:
            return fi.ask_server(self.client, path) or {}

        since = fr.now_ms() - MEMBER_DAYS * fv.DAY
        first = fv.first_spoke(read, account, since)
        if first is None or first > since:
            self.newcomers[account] = time.monotonic()
            raise fu.Failed("new")
        self.members.add(account)

    def answer_in(self, request: Mapping[str, Any], folder: Path) -> tuple[dict[str, Any], tuple[str, str, bytes] | None]:
        try:
            seen = json.loads(fu.read_file(folder / "look.json", 4 * 1024 * 1024))
            answer = {"page": str(seen["url"])[:fish_look.MAX_URL], "status": int(seen["status"]), "title": str(seen["title"])[:300],
                      "whole": bool(seen["whole"]), "seconds": round(seen["seconds"]), "text": "", "links": []}
            if request.get("tables"):
                answer["tables"] = int(seen["tables"])
            text, links = str(seen["text"]), [[str(name)[:80], str(href)] for name, href in seen["links"] if len(str(href)) <= fish_look.MAX_URL][:80]
        except (ValueError, KeyError, TypeError):
            raise fu.Failed("tool") from None
        if not fish_look.readable(answer["page"]):
            raise fu.Failed("invalid")

        def size(value: Any) -> int:
            return len(json.dumps(value, ensure_ascii=False).encode())

        while links and size(links) > MAX_ANSWER // 4:
            links.pop()
        room = MAX_ANSWER - size(links) - size(answer)
        kept, used = [], 0
        for line in text.split("\n"):
            used += size(line)  # with its two quotation marks, which is what the end of a line takes
            if used > room:
                answer["whole"] = False
                left = room - used + size(line)
                # The most characters of it that fit; more characters never take fewer bytes.
                fits = bisect.bisect_right(range(1, len(line) + 1), left, key=lambda count: size(line[:count]))
                if fits:
                    kept.append(line[:fits])
                break
            kept.append(line)
        answer.update(text="\n".join(kept), links=links, chars=len(text))
        if not request["picture"]:
            return answer, None
        png = fu.read_file(folder / "look.png", MAX_BYTES)
        if len(png) < 24 or png[:8] != b"\x89PNG\r\n\x1a\n" or png[12:16] != b"IHDR" or png[-8:-4] != b"IEND":
            raise fu.Failed("tool")
        width, height = struct.unpack(">II", png[16:24])
        if not width or not height or width * height > MAX_PIXELS:
            raise fu.Failed("tool")
        return {**answer, "w": width, "h": height, "size": len(png)}, ("page.png", "image/png", png)
