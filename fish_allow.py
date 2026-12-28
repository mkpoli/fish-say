"""A member allows a pull request in a chat room without having been asked, and it is merged.

As in `fish_votes`, plain code reads the message: every word of it must be a known yes, and the pull request must be
named by number, or be the one that a post asks about. A pull request with an open question is left to the vote. The
conditions of a vote hold here too, and nothing a member wrote is passed on to a tab.
"""

from __future__ import annotations

import contextlib
import re
import sqlite3
import time
import unicodedata
import urllib.parse
from collections.abc import Callable, Mapping
from typing import Any

import fish_replies as fr
import fish_votes as fv

# How long a yes waits for checks to pass or for a review to be noted.
KEEP_MS = 7 * fv.DAY
AGAIN_SECONDS = 600
# While GitHub is still working on it.
SOON_SECONDS = 60
# More merges than this in one hour wait for the next one.
MERGES_PER_HOUR = 10
MOST_NAMED = 8
# A longer refusal under a post is talk about something in it.
SHORT = 20

# Words that allow a merge by themselves; 「好的」 under a report may only mean that it was read.
_PLAIN = frozenset("""同意 贊成 赞成 合併 合并 上線 上线 可以上線 可以上线 可以合併 可以合并 通過 通过 approve approved merge mergeit
    shipit lgtm 賛成 賛成です 찬성 찬성합니다 đồngý""".split())
_QUESTION = re.compile(r"[?？嗎吗]|ですか|까요|要不要|可不可以|是否")

_SAY: dict[str, dict[str, str]] = {
    "zh-Hant": {
        "merged": "收到，謝謝！已經合併：{}。上線以後會在這裡回報～ 🐳",
        "handed": "收到，謝謝！{} 會照那邊的順序合併，上線以後在這裡回報～ 🐳",
        "waits": "收到，謝謝！{} 還沒準備好，準備好了就合併～ 🐳",
        "changed": "{} 在您說可以之後又改過了，所以先不合併。看過新的版本以後，請再說一次～ 🐳",
        "objection": "{} 之前有人反對，所以先不合併，會由負責的人決定～ 🐳",
        "owner": "{} 要由站長決定，已經轉達了～ 🐳",
        "which": "{} 有好幾個，請問是哪一個？請回一行，例如「{} 可以」～ 🐳",
        "new": "謝謝！新來的成員滿{}天以後，說的可以才會算數～ 🐳",
    },
    "zh-Hans": {
        "merged": "收到，谢谢！已经合并：{}。上线以后会在这里回报～ 🐳",
        "handed": "收到，谢谢！{} 会照那边的顺序合并，上线以后在这里回报～ 🐳",
        "waits": "收到，谢谢！{} 还没准备好，准备好了就合并～ 🐳",
        "changed": "{} 在您说可以之后又改过了，所以先不合并。看过新的版本以后，请再说一次～ 🐳",
        "objection": "{} 之前有人反对，所以先不合并，会由负责的人决定～ 🐳",
        "owner": "{} 要由站长决定，已经转达了～ 🐳",
        "which": "{} 有好几个，请问是哪一个？请回一行，例如“{} 可以”～ 🐳",
        "new": "谢谢！新来的成员满{}天以后，说的可以才会算数～ 🐳",
    },
    "ja": {
        "merged": "ありがとう！{} をマージしたよ。公開したらここで知らせるね～ 🐳",
        "handed": "ありがとう！{} は順番にマージして、公開したらここで知らせるね～ 🐳",
        "waits": "ありがとう！{} はまだ準備中だから、できたらマージするね～ 🐳",
        "changed": "{} はそのあとに変更があったから、まだマージしないね。新しい版を見て、もう一度教えて～ 🐳",
        "objection": "{} には前に反対があったから、担当の人が決めるね～ 🐳",
        "owner": "{} はサイトの主が決めることだから、伝えておいたよ～ 🐳",
        "which": "{} はいくつかあるんだけど、どれのこと？「{} はい」みたいに一行で教えて～ 🐳",
        "new": "ありがとう！新しく来た人の賛成は、{}日たってから数えるね～ 🐳",
    },
    "ko": {
        "merged": "고마워요! {} 병합했어요. 공개되면 여기에 알릴게요~ 🐳",
        "handed": "고마워요! {} 순서대로 병합하고, 공개되면 여기에 알릴게요~ 🐳",
        "waits": "고마워요! {} 아직 준비 중이라, 준비되면 병합할게요~ 🐳",
        "changed": "{} 그 뒤에 바뀌어서 아직 병합하지 않아요. 새 버전을 보고 다시 말해 주세요~ 🐳",
        "objection": "{} 전에 반대가 있어서, 담당하는 분이 정할 거예요~ 🐳",
        "owner": "{} 사이트 주인이 정할 일이라 전해 두었어요~ 🐳",
        "which": "{} 여러 개 있어요. 어느 것인가요? 「{} 네」처럼 한 줄로 알려 주세요~ 🐳",
        "new": "고마워요! 새로 온 분의 찬성은 {}일이 지난 뒤부터 세어요~ 🐳",
    },
    "vi": {
        "merged": "Cảm ơn bạn! Đã gộp {}. Khi lên trang mình sẽ báo ở đây~ 🐳",
        "handed": "Cảm ơn bạn! {} sẽ được gộp theo thứ tự, khi lên trang mình sẽ báo ở đây~ 🐳",
        "waits": "Cảm ơn bạn! {} chưa sẵn sàng, xong là mình gộp ngay~ 🐳",
        "changed": "{} đã thay đổi sau khi bạn đồng ý nên mình chưa gộp. Bạn xem bản mới rồi nói lại nhé~ 🐳",
        "objection": "{} trước đó có người phản đối, nên người phụ trách sẽ quyết định~ 🐳",
        "owner": "{} do chủ trang quyết định, mình đã chuyển lời~ 🐳",
        "which": "{} có mấy cái, bạn nói cái nào? Trả lời một dòng nhé, ví dụ “{} ok”~ 🐳",
        "new": "Cảm ơn bạn! Thành viên mới thì sau {} ngày ý kiến đồng ý mới được tính~ 🐳",
    },
    "en": {
        "merged": "Thank you! Merged: {}. I will report here when it is live~ 🐳",
        "handed": "Thank you! {} will be merged in its turn, and I will report here when it is live~ 🐳",
        "waits": "Thank you! {} is not ready yet and will be merged when it is~ 🐳",
        "changed": "{} changed after you said yes, so it is not merged yet. Please look at the new version and say so again~ 🐳",
        "objection": "Somebody objected to {} before, so the people in charge will decide~ 🐳",
        "owner": "{} is for the owner of the site to decide; I have passed it on~ 🐳",
        "which": "There are several {}. Which one? Please answer in one line, such as “{} yes”~ 🐳",
        "new": "Thank you! A yes from a new member counts after {} days~ 🐳",
    },
}


def language_of(text: str) -> str:
    """The language to answer a short line in."""
    text = unicodedata.normalize("NFC", re.sub(r"https?://\S+", "", text))
    if re.search(r"[\uac00-\ud7af]", text):
        return "ko"
    if re.search(r"[\u3041-\u30fa]", text):
        return "ja"
    if re.search(r"[并赞谢这没发过话说线请对们吗]", text):
        return "zh-Hans"
    if re.search(r"[\u3400-\u9fff\U00020000-\U0003ffff]", text):
        return "zh-Hant"
    if re.search(r"[ăđơưạ-ỹ]", text, re.IGNORECASE):
        return "vi"
    return "en" if re.search(r"[a-z]{2}", text, re.IGNORECASE) else "zh-Hant"


class GitHub(fv.GitHub):
    """The questions of the vote, the list of open pull requests, and the merge itself."""

    def __init__(self, *args: Any, **more: Any) -> None:
        super().__init__(*args, **more)
        self._open: tuple[float, list[tuple[str, int]]] = (-1e9, [])
        self._ours: tuple[float, frozenset[str]] = (-1e9, frozenset())

    def ours(self, settings: fv.Settings) -> frozenset[str]:
        """The repositories in which a yes may lead to a merge."""
        if time.monotonic() - self._ours[0] > 3600:
            found = set(settings.repos) | set(settings.by_hand)
            for account in sorted(settings.accounts):
                listed = self._json("repo", "list", account, "--source", "--no-archived", "--visibility", "public", "-L", "1000",
                                    "--json", "nameWithOwner")
                found |= {str(repo["nameWithOwner"]) for repo in listed}
            self._ours = (time.monotonic(), frozenset(repo for repo in found if not fv.NEVER_REPOS.search(repo)))
        return self._ours[1]

    def open(self, settings: fv.Settings) -> list[tuple[str, int]]:
        """Every open pull request in those repositories."""
        ours = self.ours(settings)
        if time.monotonic() - self._open[0] > 30:
            found = []
            for account in sorted({repo.split("/")[0] for repo in ours}):
                listed = self._json("search", "prs", "--owner", account, "--state", "open", "--limit", "1000", "--json", "number,repository")
                if len(listed) >= 1000:
                    raise fv.NotYet("too many open pull requests to know them all")
                found += [(str(item["repository"]["nameWithOwner"]), int(item["number"])) for item in listed]
            self._open = (time.monotonic(), found)
        return [entry for entry in self._open[1] if entry[0] in ours]

    def written(self, repo: str, commit: str) -> int:
        """When a commit was made, in milliseconds."""
        stamp = self._json("api", f"repos/{repo}/commits/{commit}")["commit"]["committer"]["date"]
        return int(fv.datetime.datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp() * 1000)

    def merge(self, repo: str, number: int, head: str) -> None:
        """Merge exactly this commit. NotYet when GitHub does not say that it is merged."""
        with contextlib.suppress(OSError, fv.subprocess.SubprocessError):
            self._run(["gh", "pr", "merge", str(number), "-R", repo, "--squash", "--match-head-commit", head],
                      capture_output=True, text=True, timeout=90, stdin=fv.subprocess.DEVNULL)
        self._open = (-1e9, [])
        if self.state(repo, number) != "MERGED":
            raise fv.NotYet("GitHub did not merge it")


class Allowed:
    """The record of such messages. States: `waiting`, `merged`, `handed` (its tab merges it), `coordinator`
    (the owner or the coordinator decides), `changed` (said about another version), `removed`, `no` (an objection),
    `over` (not ready in time)."""

    def __init__(self, votes: fv.Votes, github: GitHub, herdr: fr.Herdr) -> None:
        self.votes, self.db, self.settings, self.github, self.herdr = votes, votes.db, votes.settings, github, herdr
        self._next: dict[int, float] = {}
        self._public: dict[str, bool] = {}
        self._said: dict[tuple[str, str, str], dict[str, list[str]]] = {}
        fr.make_tables(self.db, """
            CREATE TABLE IF NOT EXISTS allowed(
                id INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL, room_id TEXT NOT NULL, repo TEXT NOT NULL,
                number INTEGER NOT NULL, account TEXT NOT NULL, lang TEXT NOT NULL, ts INTEGER NOT NULL,
                head TEXT NOT NULL DEFAULT '', base TEXT NOT NULL DEFAULT '', state TEXT NOT NULL,
                result TEXT NOT NULL DEFAULT '', told TEXT NOT NULL DEFAULT '', decided INTEGER NOT NULL DEFAULT 0,
                UNIQUE(event_id, repo, number));
        """)

    # -- hearing

    def _in_public(self, room_id: str) -> bool:
        if room_id not in self._public:
            rule = self.votes._read(f"/_matrix/client/v3/rooms/{urllib.parse.quote(room_id, safe='')}/state/m.room.join_rules")
            self._public[room_id] = rule.get("join_rule") == "public"
        return self._public[room_id]

    def _asked_about(self, repo: str, number: int) -> bool:
        """Whether an open question asks about it: then the vote hears the answer."""
        return self.db.execute("SELECT 1 FROM asks WHERE repo=? AND number=? AND state IN ('asking','open','approved','coordinator')",
                               (repo, number)).fetchone() is not None

    def hear(self, room_id: str, event: dict[str, Any], name_of: Callable[[str, str, Any], str]) -> str:
        """`vote` when the message is taken here, so that nobody else needs to answer it."""
        kind, sender, content = event.get("type"), event["sender"], event["content"]
        if not self.settings.accounts or self.votes.stopped():
            return ""
        if kind == "m.room.redaction":
            self._take_back(str(event.get("redacts") or content.get("redacts") or ""), "")
            return ""
        event_id, ts = event["event_id"], event.get("origin_server_ts")
        if kind not in ("m.room.message", "m.reaction") or not fr.EVENT_ID_RE.fullmatch(event_id) or not isinstance(ts, int):
            return ""
        relates = content.get("m.relates_to")
        relates = relates if isinstance(relates, dict) else {}
        if relates.get("rel_type") == "m.replace":
            # The new wording is heard as a line of its own, in place of the old one.
            fresh = content.get("m.new_content")
            event_id = str(relates.get("event_id") or "")
            if not fr.EVENT_ID_RE.fullmatch(event_id):
                return ""
            self._take_back(event_id, sender)
            with self.db:
                self.db.execute("DELETE FROM allowed WHERE event_id=? AND account=? AND state='removed'", (event_id, sender))
            content = {key: value for key, value in fresh.items() if key != "m.relates_to"} if isinstance(fresh, dict) else {}
            relates = {}
        if self.db.execute("SELECT 1 FROM allowed WHERE event_id=?", (event_id,)).fetchone():
            return "vote"
        if kind == "m.room.message" and (content.get("msgtype") != "m.text" or not isinstance(content.get("body"), str)):
            return ""
        try:
            return self._heard(room_id, event_id, sender, ts, kind, content, relates, name_of)
        except fv.NotYet as error:
            self.votes.say(f"a message about a pull request was left out: {error}")
            return ""

    def _heard(self, room_id: str, event_id: str, sender: str, ts: int, kind: str, content: Mapping[str, Any],
               relates: Mapping[str, Any], name_of: Callable[[str, str, Any], str]) -> str:
        words = fr.split_quote(content["body"])[1] if kind == "m.room.message" else ""
        reply = relates.get("m.in_reply_to")
        target = relates.get("event_id") if kind == "m.reaction" else reply.get("event_id") if isinstance(reply, dict) else None
        if kind == "m.reaction":
            value, bare = fv.read_reaction(str(relates.get("key") or "")), True
        else:
            value = fv.read_answer(words, self.votes.names)
            bare = value == "yes"
            if value != "no" and not bare and "#" not in unicodedata.normalize("NFKC", words) and "/pull/" not in words:
                return ""
        if kind == "m.reaction" and (not value or relates.get("rel_type") != "m.annotation"):
            return ""
        if value == "no" and "#" not in words and "/pull/" not in words and len(words) <= SHORT:
            bare = True
        lang = language_of(words)
        if bare:
            if not isinstance(target, str) or not fr.EVENT_ID_RE.fullmatch(target):
                return ""
            ask = self.votes._place(target, sender)[0]
            if ask is not None and ask["state"] in ("withdrawn", "blocked"):
                named = {(ask["repo"].casefold(), ask["number"])}
            elif self.votes.store.in_a_vote(target):
                return ""
            else:
                named = self._post(room_id, target, value == "no" or (kind == "m.room.message" and self._plainly(words)))
            if not named:
                return ""
        else:
            named, value = fv.read_named(words, self.github.ours(self.settings), self.votes.names)
            if not named or value not in ("yes", "no") or len(named) > MOST_NAMED:
                return ""
        name = name_of(room_id, sender, content if sender.startswith("@discord_") else {})
        if not self.votes._human(sender, name) or not self._in_public(room_id):
            return ""
        waiting = self.github.open(self.settings)
        fits = {entry: [pull for pull in waiting if pull[1] == entry[1] and (
            not entry[0] or entry[0] in (pull[0].casefold(), pull[0].casefold().split("/")[1]))] for entry in named}
        if value == "no":
            # It holds every pull request it may be about. The chat bot still answers the words.
            self._keep([pull for pulls in fits.values() for pull in pulls], "no", room_id, event_id, sender, lang, ts)
            return ""
        if any(not pulls for pulls in fits.values()):
            # Something else has this number, or it is merged already.
            return ""
        # One that a question asks about was counted there.
        fits = {entry: pulls for entry, pulls in fits.items() if not any(self._asked_about(*pull) for pull in pulls)}
        if not fits:
            return ""
        if not self.votes.settled_member(sender) and sender not in self.settings.owners:
            self._answer(room_id, event_id, sender, lang, "new", self.settings.active_days)
            return "vote"
        self._keep([pulls[0] for pulls in fits.values() if len(pulls) == 1], "waiting", room_id, event_id, sender, lang, ts)
        for (_, number), pulls in fits.items():
            if len(pulls) > 1:
                names = sorted(f"{repo.split('/')[1]}#{number}" for repo, _ in pulls)
                self._answer(room_id, event_id, sender, lang, "which", " / ".join(names[:6]), names[0])
        return "vote"

    @staticmethod
    def _plainly(words: str) -> bool:
        text = unicodedata.normalize("NFKC", words).casefold()
        return any(part in _PLAIN or fv._PARTICLES.sub("", part) in _PLAIN for part in [*fv._SPLIT.split(text), re.sub(r"\s", "", text)])

    def _post(self, room_id: str, event_id: str, plainly: bool) -> set[tuple[str, int]]:
        """The pull request a post of the bot is about, when an answer to it can be a yes: the post names no other one, and it
        asks, or the answer speaks of merging."""
        found = self.votes._read(f"/_matrix/client/v3/rooms/{urllib.parse.quote(room_id, safe='')}/event/"
                                 + urllib.parse.quote(event_id, safe=""))
        said = found.get("content") if found.get("sender") == self.votes.bot_id else None
        body = str(said.get("body") or "") if isinstance(said, dict) else ""
        text = fr.split_quote(body)[1]
        if not plainly and not _QUESTION.search(re.sub(r"https?://\S+", "", text)):
            return set()
        ours = {name: repo.casefold() for repo in self.github.ours(self.settings) for name in (repo.casefold(), repo.casefold().split("/")[1])}
        named = {(ours.get((match[1] or match[4] or "").casefold(), (match[1] or match[4] or "").casefold()), int(match[2] or match[5]))
                 for match in fv._NAMED.finditer(unicodedata.normalize("NFKC", text))}
        # `#464` beside the link to site/pull/464 is the same one.
        named = {(repo, number) for repo, number in named if repo or not any(other and number == same for other, same in named)}
        return named if len(named) == 1 else set()

    def _keep(self, pulls: list[tuple[str, int]], state: str, room_id: str, event_id: str, sender: str, lang: str, ts: int) -> None:
        with self.db:
            for repo, number in sorted(set(pulls)):
                if state == "waiting":
                    # A yes takes back what the same person said against it before.
                    for row in self.db.execute("SELECT id, account FROM allowed WHERE repo=? AND number=? AND state='no'", (repo, number)).fetchall():
                        if self.settings.person(row["account"]) == self.settings.person(sender):
                            self.db.execute("UPDATE allowed SET state='removed' WHERE id=?", (row["id"],))
                self.db.execute("INSERT OR IGNORE INTO allowed(event_id, room_id, repo, number, account, lang, ts, state) VALUES(?,?,?,?,?,?,?,?)",
                                (event_id, room_id, repo, number, sender, lang, ts, state))
        for repo, number in pulls:
            self.votes.log("allowed" if state == "waiting" else "spoken against", 0, repo=repo, number=number, account=sender, message=event_id)

    def _take_back(self, target: str, sender: str) -> None:
        """A yes that was deleted or reworded counts no more. Only its writer takes an objection back."""
        with self.db:
            self.db.execute("UPDATE allowed SET state='removed', decided=? WHERE event_id=? AND (state='waiting' AND ? IN ('', account) "
                            "OR state='no' AND account=?)", (fr.now_ms(), target, sender, sender))

    # -- merging

    def tick(self) -> None:
        """Look at what waits. Runs only right after a sync that succeeded, so a yes taken back has been read."""
        if not self.settings.accounts or self.votes.stopped():
            return
        for row in self.db.execute("SELECT * FROM allowed WHERE state='waiting' ORDER BY id").fetchall():
            if time.monotonic() < self._next.get(row["id"], -1e9):
                continue
            self._next[row["id"]] = time.monotonic() + AGAIN_SECONDS
            try:
                self._look(row)
            except (fv.NotYet, KeyError, IndexError, TypeError, ValueError) as error:
                self.votes.say(f"{row['repo']}#{row['number']} waits: {error}")
                self._next[row["id"]] = time.monotonic() + SOON_SECONDS
        self._report()

    def _objected(self, repo: str, number: int) -> bool:
        if self.db.execute("SELECT 1 FROM allowed WHERE repo=? AND number=? AND state='no'", (repo, number)).fetchone():
            return True
        last = self.db.execute("SELECT * FROM asks WHERE repo=? AND number=? AND state<>'asking' ORDER BY id DESC LIMIT 1", (repo, number)).fetchone()
        return last is not None and (last["state"] == "declined" or any(
            entry[0] == "no" for entry in self.votes.standing(last["id"]).values()))

    def _look(self, row: sqlite3.Row) -> None:
        repo, number = row["repo"], row["number"]
        if self._asked_about(repo, number):
            # Asked meanwhile, so the question decides.
            self._move(row, "removed", "a question asks about it")
            return
        if self.github.state(repo, number) == "MERGED":
            self._merged(row)
            return
        if self._objected(repo, number):
            self._move(row, "coordinator", "somebody objected before", "objection")
            self._tell(row, "was allowed by a member, but somebody objected before. Nothing is merged. The coordinator decides.", coordinator=True)
            return
        if fr.now_ms() - row["ts"] > KEEP_MS:
            self._move(row, "over", "not ready in time")
            self._tell(row, "was allowed by a member, but was not ready within seven days. The yes no longer counts.")
            return
        try:
            pull = self.github.check(repo, number, self.settings)
        except fv.OwnersOnly as error:
            self._move(row, "coordinator", str(error), "owner")
            self._tell(row, f"was allowed by a member, but a member cannot allow this one: {error}. Nothing is merged.", coordinator=True)
            return
        except fv.VoteError as error:
            self._waits(row, str(error))
            return
        if row["head"]:
            same = pull.head == row["head"] or (pull.base == row["base"] and self.github.same_change(repo, pull.base, row["head"], pull.head))
        else:
            same = self.github.written(repo, pull.head) <= row["ts"]
            with self.db:
                self.db.execute("UPDATE allowed SET head=?, base=? WHERE id=?", (pull.head, pull.base, row["id"]))
        if not same:
            self._move(row, "changed", "changed after the yes", "changed")
            self._tell(row, "changed after a member allowed it, so it is not merged. Ask the member again when it is final.")
            return
        if repo in self.settings.by_hand:
            self._move(row, "handed", "merged by its tab", "handed")
            self._tell(row, f"is allowed by a member. Merge it in your order, only commit {pull.head} or main merged into it, then deploy, check "
                            "the live site and report with a screenshot as a reply to the member.", tab=self.settings.by_hand[repo])
            return
        if self.votes.dry_run:
            self.votes.say(f"would merge {repo}#{number} at {pull.head}")
            return
        if self.db.execute("SELECT count(*) FROM allowed WHERE state='merged' AND decided>?", (fr.now_ms() - fv.HOUR,)).fetchone()[0] >= MERGES_PER_HOUR:
            raise fv.NotYet("enough merges for this hour")
        self.votes.log("merging", 0, repo=repo, number=number, commit=pull.head, message=row["event_id"])
        self.github.merge(repo, number, pull.head)
        self._merged(row)

    def _merged(self, row: sqlite3.Row) -> None:
        for other in self.db.execute("SELECT * FROM allowed WHERE repo=? AND number=? AND state='waiting'", (row["repo"], row["number"])).fetchall():
            self._move(other, "merged", "allowed by a member", "merged")
        self._tell(row, "was allowed by a member and is merged now. Deploy it, check the live site and report with a screenshot as a reply to "
                        "the member. A live database write goes through d1-publish as always.")

    def _waits(self, row: sqlite3.Row, why: str) -> None:
        """Not ready. The room hears it once, and the tab each new reason."""
        if why != row["result"]:
            with self.db:
                self.db.execute("UPDATE allowed SET result=? WHERE id=?", (why, row["id"]))
            self._tell(row, f"is allowed by a member but cannot be merged yet: {why}. Put it in order; it is then merged by itself while "
                            "the change stays the same.")
            self._add(row, "waits")

    def _move(self, row: sqlite3.Row, state: str, result: str, say: str = "") -> None:
        with self.db:
            self.db.execute("UPDATE allowed SET state=?, result=?, decided=? WHERE id=?", (state, result, fr.now_ms(), row["id"]))
        self.votes.log(state, 0, repo=row["repo"], number=row["number"], message=row["event_id"], result=result)
        if say:
            self._add(row, say)

    # -- telling

    def _add(self, row: sqlite3.Row, say: str) -> None:
        told = self.db.execute("SELECT told FROM allowed WHERE id=?", (row["id"],)).fetchone()[0]
        if say in told.split():
            return
        with self.db:
            self.db.execute("UPDATE allowed SET told=? WHERE id=?", (f"{told} {say}".strip(), row["id"]))
        lines = self._said.setdefault((row["room_id"], row["event_id"], row["account"]), {"lang": [row["lang"]]})
        lines.setdefault(say, []).append(f"{row['repo'].split('/')[1]}#{row['number']}")

    def _report(self) -> None:
        """One answer for each message, however many pull requests it named."""
        said, self._said = self._said, {}
        for (room_id, event_id, account), lines in said.items():
            words = _SAY[lines.pop("lang")[0]]
            self.votes._send(room_id, "\n".join(words[say].format("、".join(names) if words in (_SAY["zh-Hant"], _SAY["zh-Hans"], _SAY["ja"])
                                                                  else ", ".join(names)) for say, names in lines.items()), event_id, account)

    def _answer(self, room_id: str, event_id: str, sender: str, lang: str, say: str, *values: Any) -> None:
        """One word to a member, once for each matter."""
        once = (0, f"{say} {self.settings.person(sender)} {values[0] if say == 'which' else ''}".strip())
        if self.db.execute("SELECT 1 FROM clarified WHERE ask=? AND person=?", once).fetchone() and say == "new":
            return
        if self.votes._send(room_id, _SAY[lang][say].format(*values), event_id, sender):
            with self.db:
                self.db.execute("INSERT OR IGNORE INTO clarified VALUES(?,?)", once)

    def _tell(self, row: sqlite3.Row, what: str, *, coordinator: bool = False, tab: str = "") -> None:
        """Leave a notice for the tab that asked about the pull request before, a named tab, or the coordinator. Only this
        program's words and the names GitHub gave go in."""
        origin = None
        if tab:
            with contextlib.suppress(ValueError):
                origin = fr.origin_of({}, self.herdr, tab)
        elif last := self.db.execute("SELECT * FROM asks WHERE repo=? AND number=? ORDER BY id DESC LIMIT 1", (row["repo"], row["number"])).fetchone():
            origin = fr.Origin(last["pane"], last["session"], last["tab"])
        text = f"{row['repo']}#{row['number']} {what}"
        if origin is None and not coordinator:
            coordinator = True
            text += " No tab is known for it, so please hand it to the right one."
        text += f" The member's message: https://matrix.to/#/{row['room_id']}/{row['event_id']}"
        if not coordinator or "is merged" in what:
            text += f" Report: fish-say send '{row['room_id']}' --reply-to '{row['event_id']}' --image <screenshot> \"...\""
        origin = origin or fr.Origin()
        now, post = fr.now_ms(), f"allowed-{row['id']}"
        with self.db:
            # A notice hangs on a post. This one stands for the pull request and is in no room.
            self.db.execute("INSERT OR REPLACE INTO posts VALUES(?,'','',?,?,?,?,'',?,1)",
                            (post, now, origin.pane, origin.session, fr.clean_line(origin.tab), f"{row['repo']}#{row['number']}"))
            self.db.execute("INSERT INTO replies(event_id, post_id, room_id, room, ts, seen_ts, name, platform, body, fingerprint, how, "
                            "answers, notice, coordinator) VALUES(?,?,'','',?,?,'','','','','allowed','nobody',?,?)",
                            (f"{post}-{fv.uuid.uuid4().hex}", post, now, now, text, int(coordinator)))
        self.votes.say(text)
