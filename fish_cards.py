"""Before a post that makes the IDS bot draw, or that is about the drawing engine: do the sites draw with the
newest engine, and has the sender seen the cards the members will get?"""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import http.client
import importlib.util
import json
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

MAX_CARD = 10 * 1024 * 1024
_COMMIT_RE = re.compile(r"[0-9a-f]{40}")
_PYTHON_RE = re.compile(r"(?<![a-z])python(?![a-z])|파이썬|파이선", re.IGNORECASE)
_STYLE_RE = re.compile(r"木[版板]|[宋明楷][體体書书]|楷[書书]|仿宋|手[寫写書书][體体]|筆寫|明朝体|教科書体|목판|명조|해서체|(?<![a-z])(?:woodblock|(?<!sans[ -])(?<!sans)serif"
                       r"|fangsong|(?:in|the) regular(?! expression)|regular (?:script|style)|kaiti|songti|mincho|pen[- ]writing)(?![a-z])", re.IGNORECASE)
# Words of a post that says a drawing was changed.
_DRAWN_RE = re.compile(r"修[好復复正]|改[好進进善]|[畫画][出得法]|直[しりっ]|描[くきけ]|고[쳤쳐치]|수정|그[려린릴립렸]|그리(?!고)|(?<![a-z])(?:fix(?:ed|es)?|draws?|drawn|repaired|corrected|improved)(?![a-z])",
                       re.IGNORECASE)


class CardError(Exception):
    """Why a post is held, in words for its sender."""


@dataclasses.dataclass(frozen=True)
class Settings:
    engine: str
    sites: tuple[tuple[str, str], ...]
    bot: Path
    folder: Path
    about: re.Pattern[str]
    workflow: str

    @classmethod
    def load(cls, raw: Mapping[str, Any] | None) -> Settings | None:
        if raw is None:
            return None
        known = {"engine", "sites", "bot", "folder", "about", "workflow"}
        if set(raw) - known:
            raise ValueError(f"[cards] unknown setting {', '.join(sorted(set(raw) - known))}")
        sites = raw.get("sites")
        if (not re.fullmatch(r"[\w.-]+/[\w.-]+", str(raw.get("engine") or "")) or not isinstance(sites, dict) or not sites or not raw.get("bot")
                or any(not str(address).startswith("https://") for address in sites.values())):
            raise ValueError("[cards] engine, sites and bot are required")
        return cls(str(raw["engine"]), tuple((str(name), str(address)) for name, address in sites.items()), Path(str(raw["bot"])).expanduser(),
                   Path(str(raw.get("folder") or "~/.local/share/fish-say/cards")).expanduser(),
                   re.compile(str(raw.get("about") or r"$^"), re.IGNORECASE),
                   str(raw.get("workflow") or "package.yml"))


def get(address: str) -> tuple[bytes, Mapping[str, str]]:
    asked = urllib.request.Request(address, headers={"User-Agent": "fish-say", "Cache-Control": "no-cache"})
    with urllib.request.urlopen(asked, timeout=30) as answer:
        data = answer.read(MAX_CARD + 1)
        if len(data) > MAX_CARD:
            raise ValueError("too large")
        return data, answer.headers


def ask_github(path: str, run: Callable[..., Any] = subprocess.run) -> Any:
    done = run(["gh", "api", path], capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL, cwd=Path(__file__).resolve().parent)
    if done.returncode:
        raise ValueError("GitHub did not answer")
    return json.loads(done.stdout)


def read_bot(path: Path) -> Any:
    """The IDS bot's own code, so that the descriptions found here are the ones it answers."""
    spec = importlib.util.spec_from_file_location("ids_bot_rules", path)
    if spec is None or spec.loader is None:
        raise ValueError("no such module")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Gate:
    def __init__(self, settings: Settings, *, get: Callable[[str], tuple[bytes, Mapping[str, str]]] = get,
                 github: Callable[[str], Any] = ask_github, bot: Any = None) -> None:
        self.settings, self.get, self.github, self._bot = settings, get, github, bot

    def check(self, body: str, seen: str = "") -> None:
        """Return when the post may go out; CardError says what to do first."""
        try:
            bot = self._bot or read_bot(self.settings.bot)
            # The bot's whole choice: each description in each style that the post names.
            wanted = [(str(card.sequence), str(card.style), str(card.url)) for card in
                      bot.cards({"type": "m.room.message", "sender": "", "content": {"msgtype": "m.text", "body": body}}, "-")]
        except Exception as error:  # Another project's code: whatever it raises, the post is held.
            raise CardError(f"the IDS bot's rules could not be read ({type(error).__name__}); see [cards] bot in the config") from None
        about = bool(self.settings.about.search(body))
        if not wanted and not about:
            return
        if wanted:
            named = " ".join(dict.fromkeys(description for description, _, _ in wanted))
            way = ("Leave the description out, or add your own picture and the https://ids.mkpo.li/ link of the description: "
                   "then the bot stays silent")
            other = _PYTHON_RE.search(body) if about else None
            if other:
                raise CardError(f"the IDS bot will draw {named} with the website's engine, so its card cannot show what this post says "
                                f"about {other[0]!r}. {way}")
            other = _STYLE_RE.search(body) if about or _DRAWN_RE.search(body) else None
            if other and all(style == "sans" for _, style, _ in wanted):
                raise CardError(f"the IDS bot does not take {other[0]!r} for a style and will draw {named} in Sans. Name the style as it does, "
                                f"such as Woodblock or 木版. {way}")
        # A post on the engine is untrue while a site is behind. One that only names a character is not: its sender looks at the cards.
        try:
            commits, doubt = self._versions(), ""
        except CardError as error:
            if about:
                raise
            # Its first sentence: what to do about the engine is no matter for this sender.
            commits, doubt = set(), str(error).split(". ")[0]
        if wanted:
            self._cards(bot, wanted, commits, seen, doubt)

    def _newest(self) -> str:
        """The commit of the newest engine package. It moves only when a file of the package changes."""
        engine = f"repos/{self.settings.engine}"
        try:
            runs = self.github(f"{engine}/actions/workflows/{self.settings.workflow}/runs?branch=main&per_page=1")["workflow_runs"]
            state, end = (runs[0]["status"], runs[0]["conclusion"]) if runs else ("", "")
            package = json.loads(base64.b64decode(self.github(f"{engine}/contents/package.json?ref=package")["content"]))
            commit = str(package["gitHead"])
            if not _COMMIT_RE.fullmatch(commit):
                raise ValueError
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as error:
            raise CardError(f"the newest {self.settings.engine} could not be read ({type(error).__name__}); try again") from None
        if state != "completed":
            raise CardError(f"a new package of {self.settings.engine} is being built; try again when it is done")
        if end != "success":
            raise CardError(f"the last package build of {self.settings.engine} did not succeed ({end}); repair it first, then post")
        return commit

    def _versions(self) -> set[str]:
        """The engine commit the sites draw with, when all of them have the newest."""
        newest, behind = self._newest(), []
        for name, address in self.settings.sites:
            try:
                commit = str(json.loads(self.get(address)[0])["han_compose"])
                if not _COMMIT_RE.fullmatch(commit):
                    raise ValueError
            except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError) as error:
                raise CardError(f"{name} does not say which engine it draws with ({type(error).__name__}); try again when it does") from None
            if commit != newest:
                behind.append(f"{name} draws with {commit[:8]}, the newest is {newest[:8]}")
        if behind:
            raise CardError("an engine is out of date: " + "; ".join(behind) + ". Update and deploy it first, then post")
        return {newest}

    def _release(self, address: str) -> str:
        """The release that a card's site shows, empty when it does not say. The cache in front of the site keeps a card for days,
        and the IDS bot asks with the release too."""
        try:
            found = json.loads(self.get(urllib.parse.urljoin(address, "/api/version"))[0])["site"]
            return found[:10] if _COMMIT_RE.fullmatch(found) else ""
        except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError):
            return ""

    def _cards(self, bot: Any, wanted: list[tuple[str, str, str]], commits: set[str], seen: str, doubt: str) -> None:
        self.settings.folder.mkdir(parents=True, exist_ok=True)
        lines, whole = [], hashlib.sha256()
        release = self._release(wanted[0][2])
        for description, style, address in wanted:
            try:
                data, headers = self.get(address + (f"{'&' if '?' in address else '?'}v={release}" if release else ""))
            except (OSError, http.client.HTTPException, ValueError) as error:
                raise CardError(f"the card of {description} could not be fetched ({type(error).__name__}); the bot would post none or an old one") from None
            try:
                bot.png_dimensions(data)
            except Exception:  # The bot's own error: it would post a link in place of the picture.
                raise CardError(f"the card of {description} is no picture") from None
            face = str(headers.get("x-og-face") or style)
            if face != style:
                raise CardError(f"the site draws {description} in {face} where {style} was asked for; try again later")
            drawn = str(headers.get("x-han-compose") or "")
            if drawn and commits and drawn not in commits:
                raise CardError(f"the card of {description} was drawn with {drawn[:8]}, older than the site; try again later")
            place = self.settings.folder / f"{Path(bot.card_filename(description)).stem}-{re.sub(r'[^a-z-]', '', style)}.png"
            place.write_bytes(data)
            whole.update(f"{description}\0{style}\0".encode() + data)
            # A card kept from before the site named its engine: only the look can tell.
            lines.append(f"  {description}  {style}  {place}" + ("" if drawn else "  (kept by the site, perhaps drawn with an older engine: look twice)"))
        mark = whole.hexdigest()[:10]
        if seen != mark:
            warning = f"\nTake care, the drawing can change soon: {doubt}." if doubt else ""
            raise CardError("the IDS bot will answer this post with these cards. Look at each picture:\n" + "\n".join(lines) + warning
                            + f"\nIf they show what the post says, send it again with --cards-seen {mark}"
                            + (" (the cards have changed since you looked)" if seen else ""))
