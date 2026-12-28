"""The mark of a post that goes on from an answer of the chat bot, so that a second post is seen to be meant, and the
refusal of one that has nothing new. The bot marks its own second posts in the same way and with the same words."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence

import fish_allow

# {"event": the first answer, "kind": "adds" or "corrects"}
KEY = "io.github.mkpoli.fish_say.follows"
OPENINGS = {
    "zh-Hant": {"adds": "↳ 補充：", "corrects": "↳ 更正："},
    "zh-Hans": {"adds": "↳ 补充：", "corrects": "↳ 更正："},
    "ja": {"adds": "↳ 補足：", "corrects": "↳ 訂正："},
    "ko": {"adds": "↳ 보충: ", "corrects": "↳ 정정: "},
    "vi": {"adds": "↳ Bổ sung: ", "corrects": "↳ Đính chính: "},
    "en": {"adds": "↳ Addition: ", "corrects": "↳ Correction: "},
}
# An addition of which less than this is new repeats the answer, unless it has a number or a link the answer lacks.
NEW_PART = 0.3

_WORDS = "|".join(sorted({re.escape(word.strip("↳ ：:")) for pair in OPENINGS.values() for word in pair.values()}, key=len, reverse=True))
_OPENING_RE = re.compile(rf"^\s*(?:↳\s*(?:{_WORDS})\s*[：:]?|(?:{_WORDS})\s*[：:])\s*", re.IGNORECASE)
_SORRY_RE = re.compile(r"抱歉|對不起|对不起|不好意思|拍謝|すみません|申し訳|ごめん|죄송|미안|xin lỗi|\bsorry\b|\bapolog", re.IGNORECASE)
_LINK_RE = re.compile(r"https?://[^\s\"'“”‘’「」『』<>\u3000-\u9fff\uac00-\ud7af\uff00-\uffef]+")
_NAME_RE = re.compile(r"@[^\s，,、：:]{1,40}?(?:老師|老师|さん|님)|@[^\s，,、：:]{1,40}")
_CJK = "\u3041-\u30ff\u3400-\u9fff\uac00-\ud7af\U00020000-\U0003ffff"
# Characters that only one of the two ways of writing Chinese has.
_HANS = frozenset("并这没发过话说请对们吗书图页条读数据库还会时间经给认为与别写录后从来个只开关问题线级简补标误见应让现实当点")
_HANT = frozenset("並這沒發過話說請對們嗎書圖頁條讀數據庫還會時間經給認為與別寫錄後從來個隻開關問題線級簡補標誤見應讓現實當點")


def language(text: str) -> str:
    """The language of a post; between the two ways of writing Chinese the more frequent characters decide."""
    found = fish_allow.language_of(text)
    if found in ("zh-Hant", "zh-Hans"):
        hans, hant = (sum(char in own - other for char in text) for own, other in ((_HANS, _HANT), (_HANT, _HANS)))
        return "zh-Hans" if hans > hant or (hans == hant and found == "zh-Hans") else "zh-Hant"
    return found


def _parts(text: str) -> tuple[set[str], set[str]]:
    """Pairs of neighbouring characters and words; then the numbers and links."""
    links = {link.rstrip(".,;:!?)") for link in _LINK_RE.findall(text)}
    plain = unicodedata.normalize("NFKC", _NAME_RE.sub(" ", _LINK_RE.sub(" ", _OPENING_RE.sub("", text)))).lower()
    words: set[str] = set()
    for run in re.findall(f"[{_CJK}]+", plain):
        words.update({run} if len(run) == 1 else {run[at:at + 2] for at in range(len(run) - 1)})
    words.update(re.findall(r"[^\W\d_]{2,}", re.sub(f"[{_CJK}]", " ", plain)))
    return words, links | set(re.findall(r"\d+", plain))


def follow(body: str, kind: str, answers: Sequence[str], *, attached: bool = False) -> str:
    """The post with its opening. ValueError when it says nothing new after `answers`, or says sorry a second time."""
    body = _OPENING_RE.sub("", body).strip()
    if not body:
        raise ValueError("a post that goes on from an answer needs words that say what is new")
    words, facts = _parts(body)
    known, known_facts = map(set.union, *map(_parts, answers))
    new = len(words - known)
    if not attached and not facts - known_facts and (new == 0 or (kind == "adds" and new < NEW_PART * len(words))):
        raise ValueError("it only repeats what the chat bot has said. Send the new part alone, or nothing")
    if kind == "corrects" and _SORRY_RE.search(body) and any(map(_SORRY_RE.search, answers)):
        raise ValueError("the chat bot has said sorry already. Leave the second apology out")
    return OPENINGS[language(body)][kind] + body
