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
# The clocks of the two servers may differ by this much.
SAME_MOMENT_MS = 5000
# A yes heard later than this may be for a commit that is no longer there, so it is asked for again.
LATE_MS = 180_000
# More merges than this in one hour wait for the next one.
MERGES_PER_HOUR = 10
MOST_NAMED = 8
# A longer refusal under a post is talk about something in it.
SHORT = 20

# Words that allow a merge by themselves; 「好的」 under a report may only mean that it was read.
_PLAIN = frozenset("""同意 贊成 赞成 合併 合并 上線 上线 可以上線 可以上线 可以合併 可以合并 通過 通过 approve approved merge mergeit
    shipit lgtm 賛成 賛成です 찬성 찬성합니다 đồngý""".split())
_QUOTED = re.compile(r"[「『“‘][^「『“‘」』”’]*[」』”’]|\"[^\"\n]*\"")
_QUESTION = re.compile(r"[?？嗎吗]|ですか|까요|要不要|可不可以|是否")

_SAY: dict[str, dict[str, str]] = {
    "zh-Hant": {
        "merged": "收到，謝謝！已經合併：{}。上線以後會在這裡回報～ 🐳",
        "handed": "收到，謝謝！{} 會照那邊的順序合併，上線以後在這裡回報～ 🐳",
        "waits": "收到，記下了！{0} 還在等{1}，好了就合併～ 🐳",
        "changed": "{} 在您說可以之後又改過了，所以先不合併。看過新的版本以後，請再說一次～ 🐳",
        "objection": "{} 之前有人反對，所以先不合併，會由負責的人決定～ 🐳",
        "owner": "{} 要由殿下決定，已經轉達了～ 🐳",
        "which": "{} 有好幾個，請問是哪一個？請回一行，例如「{} 可以」～ 🐳",
        "closed": "{} 現在沒有還開著的可以合併～ 🐳",
        "again": "抱歉，剛才沒能查到這個編號的狀態。請過幾分鐘再說一次，謝謝～ 🐳",
        "new": "謝謝！新來的成員滿{}天以後，說的可以才會算數～ 🐳",
    },
    "zh-Hans": {
        "merged": "收到，谢谢！已经合并：{}。上线以后会在这里回报～ 🐳",
        "handed": "收到，谢谢！{} 会照那边的顺序合并，上线以后在这里回报～ 🐳",
        "waits": "收到，记下了！{0} 还在等{1}，好了就合并～ 🐳",
        "changed": "{} 在您说可以之后又改过了，所以先不合并。看过新的版本以后，请再说一次～ 🐳",
        "objection": "{} 之前有人反对，所以先不合并，会由负责的人决定～ 🐳",
        "owner": "{} 要由殿下决定，已经转达了～ 🐳",
        "which": "{} 有好几个，请问是哪一个？请回一行，例如“{} 可以”～ 🐳",
        "closed": "{} 现在没有还开着的可以合并～ 🐳",
        "again": "抱歉，刚才没能查到这个编号的状态。请过几分钟再说一次，谢谢～ 🐳",
        "new": "谢谢！新来的成员满{}天以后，说的可以才会算数～ 🐳",
    },
    "ja": {
        "merged": "ありがとう！{} をマージしたよ。公開したらここで知らせるね～ 🐳",
        "handed": "ありがとう！{} は順番にマージして、公開したらここで知らせるね～ 🐳",
        "waits": "ありがとう、メモしたよ！{0} は{1}待ちで、済んだらマージするね～ 🐳",
        "changed": "{} はそのあとに変更があったから、まだマージしないね。新しい版を見て、もう一度教えて～ 🐳",
        "objection": "{} には前に反対があったから、担当の人が決めるね～ 🐳",
        "owner": "{} は殿下が決めることだから、伝えておいたよ～ 🐳",
        "which": "{} はいくつかあるんだけど、どれのこと？「{} はい」みたいに一行で教えて～ 🐳",
        "closed": "{} は、いま開いているものがないみたい～ 🐳",
        "again": "ごめんね、いまその番号の状態を調べられなかったよ。数分後にもう一度教えてね～ 🐳",
        "new": "ありがとう！新しく来た人の賛成は、{}日たってから数えるね～ 🐳",
    },
    "ko": {
        "merged": "고마워요! {} 병합했어요. 공개되면 여기에 알릴게요~ 🐳",
        "handed": "고마워요! {} 순서대로 병합하고, 공개되면 여기에 알릴게요~ 🐳",
        "waits": "고마워요, 적어 뒀어요! {0} 지금 기다리는 것: {1}. 끝나면 병합할게요~ 🐳",
        "changed": "{} 그 뒤에 바뀌어서 아직 병합하지 않아요. 새 버전을 보고 다시 말해 주세요~ 🐳",
        "objection": "{} 전에 반대가 있어서, 담당하는 분이 정할 거예요~ 🐳",
        "owner": "{} 전하(殿下)께서 정하실 일이라 전해 두었어요~ 🐳",
        "which": "{} 여러 개 있어요. 어느 것인가요? 「{} 네」처럼 한 줄로 알려 주세요~ 🐳",
        "closed": "{} 지금 열려 있는 것이 없어요~ 🐳",
        "again": "미안해요, 방금 그 번호의 상태를 확인하지 못했어요. 몇 분 뒤에 다시 말해 주세요~ 🐳",
        "new": "고마워요! 새로 온 분의 찬성은 {}일이 지난 뒤부터 세어요~ 🐳",
    },
    "vi": {
        "merged": "Cảm ơn bạn! Đã gộp {}. Khi lên trang mình sẽ báo ở đây~ 🐳",
        "handed": "Cảm ơn bạn! {} sẽ được gộp theo thứ tự, khi lên trang mình sẽ báo ở đây~ 🐳",
        "waits": "Cảm ơn bạn, mình đã ghi lại! {0} còn chờ {1}, xong là mình gộp ngay~ 🐳",
        "changed": "{} đã thay đổi sau khi bạn đồng ý nên mình chưa gộp. Bạn xem bản mới rồi nói lại nhé~ 🐳",
        "objection": "{} trước đó có người phản đối, nên người phụ trách sẽ quyết định~ 🐳",
        "owner": "{} do 殿下 (Điện hạ) quyết định, mình đã chuyển lời~ 🐳",
        "which": "{} có mấy cái, bạn nói cái nào? Trả lời một dòng nhé, ví dụ “{} ok”~ 🐳",
        "closed": "{} hiện không có mục nào đang mở để gộp~ 🐳",
        "again": "Xin lỗi, vừa rồi mình chưa xem được mục này. Bạn nói lại sau vài phút nhé~ 🐳",
        "new": "Cảm ơn bạn! Thành viên mới thì sau {} ngày ý kiến đồng ý mới được tính~ 🐳",
    },
    "en": {
        "merged": "Thank you! Merged: {}. I will report here when it is live~ 🐳",
        "handed": "Thank you! {} will be merged in its turn, and I will report here when it is live~ 🐳",
        "waits": "Thank you, noted! {0} is waiting for {1} and will be merged after that~ 🐳",
        "changed": "{} changed after you said yes, so it is not merged yet. Please look at the new version and say so again~ 🐳",
        "objection": "Somebody objected to {} before, so the people in charge will decide~ 🐳",
        "owner": "{} is for 殿下 to decide; I have passed it on~ 🐳",
        "which": "There are several {}. Which one? Please answer in one line, such as “{} yes”~ 🐳",
        "closed": "There is no open {} to merge right now~ 🐳",
        "again": "Sorry, I could not look that number up just now. Please say it again in a few minutes~ 🐳",
        "new": "Thank you! A yes from a new member counts after {} days~ 🐳",
    },
}
# What a yes waits for, as the room hears it. The first words of the reason tell which one it is.
_REASONS = (("no independent review", "review"), ("review comments", "comments"), ("the pull request has conflicts", "conflict"),
            ("a check has failed", "failed"), ("no test has passed", "tests"), ("GitHub is still checking", "checks"),
            ("enough merges", "queue"), ("GitHub", "github"), ("", "other"))
_WAITS_FOR = {
    "zh-Hant": {"review": "審查記錄", "comments": "審查意見處理完", "conflict": "解決合併衝突", "failed": "修好沒通過的檢查", "checks": "檢查跑完", "tests": "測試通過", "other": "整理好", "github": "GitHub回應", "queue": "前面的先合併完"},
    "zh-Hans": {"review": "审查记录", "comments": "审查意见处理完", "conflict": "解决合并冲突", "failed": "修好没通过的检查", "checks": "检查跑完", "tests": "测试通过", "other": "整理好", "github": "GitHub响应", "queue": "前面的先合并完"},
    "ja": {"review": "レビューの記録", "comments": "レビュー指摘の対応", "conflict": "コンフリクトの解消", "failed": "失敗したチェックの修正", "checks": "チェックの完了", "tests": "テストの通過", "other": "準備", "github": "GitHubの応答", "queue": "先のマージ"},
    "ko": {"review": "리뷰 기록", "comments": "리뷰 의견 처리", "conflict": "충돌 해결", "failed": "실패한 검사 수정", "checks": "검사 완료", "tests": "테스트 통과", "other": "준비 작업", "github": "GitHub 응답", "queue": "앞선 병합"},
    "vi": {"review": "ghi nhận đánh giá", "comments": "xử lý góp ý đánh giá", "conflict": "giải quyết xung đột", "failed": "sửa kiểm tra bị lỗi", "checks": "kiểm tra chạy xong", "tests": "kiểm thử đạt", "other": "chuẩn bị xong", "github": "GitHub phản hồi", "queue": "các mục trước gộp xong"},
    "en": {"review": "a review on record", "comments": "review comments to be settled", "conflict": "a merge conflict to be solved", "failed": "a failed check to be fixed", "checks": "its checks to finish", "tests": "a test run that passes", "other": "some preparation", "github": "GitHub to answer", "queue": "earlier merges"},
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


def _reason(why: str) -> str:
    return next(code for start, code in _REASONS if why.startswith(start))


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

    def head(self, repo: str, number: int) -> str:
        return str(self._json("pr", "view", str(number), "-R", repo, "--json", "headRefOid")["headRefOid"])

    def replaced(self, repo: str, number: int) -> int:
        """When its commits were last replaced by others, possibly older ones, in milliseconds."""
        owner, name = repo.split("/")
        found = self._json("api", "graphql", "-f", "query=query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name){"
                           "pullRequest(number:$number){timelineItems(last:1,itemTypes:[HEAD_REF_FORCE_PUSHED_EVENT]){nodes{"
                           "... on HeadRefForcePushedEvent{createdAt}}}}}}", "-f", f"owner={owner}", "-f", f"name={name}", "-F", f"number={number}")
        nodes = found["data"]["repository"]["pullRequest"]["timelineItems"]["nodes"]
        return int(fv.datetime.datetime.fromisoformat(nodes[-1]["createdAt"].replace("Z", "+00:00")).timestamp() * 1000) if nodes else 0

    def written(self, repo: str, commit: str) -> int:
        """When a commit was made, or first seen by GitHub if that was later, in milliseconds."""
        made = self._json("api", f"repos/{repo}/commits/{commit}")["commit"]["committer"]["date"]
        suites = self._json("api", f"repos/{repo}/commits/{commit}/check-suites")["check_suites"]
        stamps = [made, *([min(suite["created_at"] for suite in suites)] if suites else [])]
        return int(max(fv.datetime.datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp() for stamp in stamps) * 1000)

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
    (the owner or the coordinator decides), `changed` (said about another version), `removed`, `asked` (left to a question), `no` (an objection),
    `over` (not ready in time), `which` (the number fits several) and `closed` (none is open), `again` (to be said once more). `say` is what the room is
    still to be told, `told` what it was told."""

    def __init__(self, votes: fv.Votes, github: GitHub, herdr: fr.Herdr) -> None:
        self.votes, self.db, self.settings, self.github, self.herdr = votes, votes.db, votes.settings, github, herdr
        self._next: dict[int, float] = {}
        self._slow: set[int] = set()

    # -- hearing

    def _in_public(self, room_id: str) -> bool:
        return self.votes._read(f"/_matrix/client/v3/rooms/{urllib.parse.quote(room_id, safe='')}/state/m.room.join_rules").get("join_rule") == "public"

    def _asked_about(self, repo: str, number: int) -> bool:
        """Whether an open question asks about it: then the vote hears the answer."""
        return self.db.execute("SELECT 1 FROM asks WHERE repo=? AND number=? AND state IN ('asking','open','approved','coordinator')",
                               (repo, number)).fetchone() is not None

    def hear(self, room_id: str, event: dict[str, Any], name_of: Callable[[str, str, Any], str], *,
             refusal_only: bool = False) -> str:
        """`vote` when the message is taken here, so that nobody else needs to answer it. While voting is stopped only what
        speaks against a merge is heard."""
        refusal_only = refusal_only or self.votes.stopped()
        self._about = False
        kind, sender, content = event.get("type"), event["sender"], event["content"]
        if not self.settings.accounts:
            return ""
        if kind == "m.room.redaction":
            self._take_back(str(event.get("redacts") or content.get("redacts") or ""), sender)
            return ""
        event_id, ts = event["event_id"], event.get("origin_server_ts")
        if kind not in ("m.room.message", "m.reaction") or not fr.EVENT_ID_RE.fullmatch(event_id) or not isinstance(ts, int):
            return ""
        relates = content.get("m.relates_to")
        relates = relates if isinstance(relates, dict) else {}
        edited = relates.get("rel_type") == "m.replace"
        if edited:
            # The new wording is heard as a line of its own, in place of the old one.
            fresh = content.get("m.new_content")
            event_id = str(relates.get("event_id") or "")
            if not fr.EVENT_ID_RE.fullmatch(event_id):
                return ""
            self._take_back(event_id, sender, reworded=True)
            content = {key: value for key, value in fresh.items() if key != "m.relates_to"} if isinstance(fresh, dict) else {}
        if self.db.execute("SELECT 1 FROM allowed WHERE event_id=?", (event_id,)).fetchone():
            return "vote"
        if kind == "m.reaction":
            value, words = fv.read_reaction(str(relates.get("key") or "")) if relates.get("rel_type") == "m.annotation" else "", ""
        elif content.get("msgtype") == "m.text" and isinstance(content.get("body"), str):
            # What stands in quotation marks is somebody else's word.
            words = _QUOTED.sub(" ␣ ", fr.split_quote(content["body"])[1])
            value = fv.read_answer(words, self.votes.names)
        else:
            return ""
        named = "#" in unicodedata.normalize("NFKC", words) or "/pull/" in words
        if not named and (not value or value not in ("yes", "no") or len(words) > SHORT):
            return ""
        try:
            return self._heard(room_id, event_id, sender, ts, content, relates, event["event_id"] if edited else "", words,
                               "" if named else value, name_of, refusal_only)
        except fv.NotYet as error:
            self.votes.say(f"a message about a pull request could not be looked up: {error}")
            if value == "no" and not named:
                # Nobody knows which one it is against.
                self.gap()
            if refusal_only or not (self._about or (named and fv.read_named(words, self._known(), self.votes.names)[1] == "yes")):
                return ""
            self._again(room_id, event_id, sender, language_of(words), ts, event["event_id"] if edited else "")
            return "vote"

    def _known(self, words: str = "") -> frozenset[str]:
        """The repositories a message may name; without GitHub, those known before and whatever the words name as one."""
        kept = frozenset(self.votes.store.setting("allow_repos").split())
        with contextlib.suppress(fv.NotYet):
            ours = self.github.ours(self.settings)
            if ours != kept:
                self.votes.store.set(allow_repos=" ".join(sorted(ours)))
            return ours
        named = [(match[1] or match[4] or "").split("/")[-1] for match in fv._NAMED.finditer(unicodedata.normalize("NFKC", words))]
        kept |= {f"{account}/{name}" for account in self.settings.accounts for name in named if name}
        return kept | self.settings.repos | frozenset(self.settings.by_hand)

    def _heard(self, room_id: str, event_id: str, sender: str, ts: int, content: Mapping[str, Any], relates: Mapping[str, Any],
               edited: str, words: str, value: str, name_of: Callable[[str, str, Any], str], refusal_only: bool) -> str:
        """`value` is the answer when the words name no number: then it is for the post they stand under."""
        if value:
            if edited:
                # An edit does not repeat which post the message replies to.
                found = self.votes._read(f"/_matrix/client/v3/rooms/{urllib.parse.quote(room_id, safe='')}/event/"
                                         + urllib.parse.quote(event_id, safe=""))
                relates = (found.get("content") or {}).get("m.relates_to") if found.get("sender") == sender else None
                relates = relates if isinstance(relates, dict) else {}
            reply = relates.get("m.in_reply_to")
            target = relates.get("event_id") if not words else reply.get("event_id") if isinstance(reply, dict) else None
            if not isinstance(target, str) or not fr.EVENT_ID_RE.fullmatch(target):
                return ""
            ask = self.votes._place(target, sender)[0]
            if ask is not None and ask["state"] in ("withdrawn", "blocked"):
                named = {(ask["repo"].casefold(), ask["number"])}
            elif self.votes.store.in_a_vote(target):
                return ""
            else:
                named = self._post(room_id, target, value == "no" or self._plainly(words))
        else:
            named, value = fv.read_named(words, self._known(words), self.votes.names)
        if not named or value not in ("yes", "no") or len(named) > MOST_NAMED or (value == "yes" and refusal_only):
            return ""
        name = name_of(room_id, sender, content if sender.startswith("@discord_") else {})
        if not self.votes._human(sender, name):
            return ""
        if value == "no":
            # It holds every pull request it may be about, open or not. The chat bot still answers the words.
            self._against(named, room_id, event_id, sender, language_of(words), ts, edited)
            return ""
        self._about = True
        if not self._in_public(room_id):
            return ""
        lang, waiting = language_of(words), self.github.open(self.settings)
        fits = {entry: [pull for pull in waiting if pull[1] == entry[1] and (
            not entry[0] or entry[0] in (pull[0].casefold(), pull[0].casefold().split("/")[1]))] for entry in named}
        if not any(fits.values()):
            return ""
        # One that a question asks about was counted there.
        fits = {entry: pulls for entry, pulls in fits.items() if not any(self._asked_about(*pull) for pull in pulls)}
        if not any(fits.values()):
            return ""
        if not self.votes.settled_member(sender) and sender not in self.settings.owners:
            self._newcomer(room_id, event_id, sender, lang)
            return "vote"
        if fr.now_ms() - ts > LATE_MS:
            self._again(room_id, event_id, sender, lang, ts, edited)
            return "vote"
        rows = []
        for (repo, number), pulls in fits.items():
            names = sorted(f"{pull[0].split('/')[1]}#{number}" for pull in pulls)
            if len(pulls) == 1:
                rows.append((*pulls[0], "waiting", "", "", self.github.head(*pulls[0])))
            else:
                rows.append(("", number, *(("which", " / ".join(names[:6]), "which") if pulls else ("closed", f"{repo.split('/')[-1]}#{number}", "closed")), ""))
        with self.db:
            for repo, number, state, result, say, head in rows:
                self.db.execute("INSERT OR IGNORE INTO allowed(event_id, room_id, repo, number, account, lang, ts, state, result, say, head, wording) "
                                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                                (event_id, room_id, repo, number, sender, lang, ts, state, result, say, head, edited))
        for repo, number, state, *_ in rows:
            if state == "waiting":
                self.votes.log("allowed", 0, repo=repo, number=number, account=sender, message=event_id)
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
        ours = {name: repo.casefold() for repo in self._known() for name in (repo.casefold(), repo.casefold().split("/")[1])}
        named = {(ours.get((match[1] or match[4] or "").casefold(), (match[1] or match[4] or "").casefold()), int(match[2] or match[5]))
                 for match in fv._NAMED.finditer(unicodedata.normalize("NFKC", text))}
        # `#464` beside the link to site/pull/464 is the same one.
        named = {(repo, number) for repo, number in named if repo or not any(other and number == same for other, same in named)}
        return named if len(named) == 1 else set()

    def _against(self, named: set[tuple[str, int]], room_id: str, event_id: str, sender: str, lang: str, ts: int, wording: str) -> None:
        """Keep a refusal as it was said, with the repository only when the message names it."""
        for repo, number in sorted(named):
            with self.db:
                self.db.execute("INSERT OR IGNORE INTO allowed(event_id, room_id, repo, number, account, lang, ts, state, wording) "
                                "VALUES(?,?,?,?,?,?,?,'no',?)", (event_id, room_id, repo, number, sender, lang, ts, wording))
            self.votes.log("spoken against", 0, repo=repo, number=number, account=sender, message=event_id)
            self._stop_order([row for row in self.db.execute("SELECT * FROM allowed WHERE number=? AND state='handed'", (number,)).fetchall()
                              if self._means(repo, row["repo"])], "coordinator", "has an objection now")

    @staticmethod
    def _means(said: str, repo: str) -> bool:
        return said in ("", repo.casefold(), repo.casefold().split("/")[1])

    def _take_back(self, target: str, sender: str, *, reworded: bool = False) -> None:
        """A yes that was deleted or reworded counts no more. Only its writer takes an objection back,
        and by the message itself: a deleted edit brings back wording that may be one too."""
        rows = [row for row in self.db.execute("SELECT * FROM allowed WHERE event_id=? OR (wording=? AND state<>'no')", (target, target)).fetchall()
                if row["account"] == sender or (not reworded and row["state"] != "no")]
        self._stop_order([row for row in rows if row["state"] == "handed"], "removed", "is no longer allowed, the member took it back")
        with self.db:
            self.db.executemany("UPDATE allowed SET state='removed', say='', decided=? WHERE id=? AND state IN ('waiting','no','which','closed','again')",
                                [(fr.now_ms(), row["id"]) for row in rows])
            for number in {row["number"] for row in rows if row["state"] == "no"}:
                # The end of an objection starts the time of the questions it held anew.
                for ask in self.db.execute("SELECT id FROM asks WHERE number=? AND state IN ('open','approved','coordinator')", (number,)).fetchall():
                    self.votes._stir(ask["id"])
            if reworded:
                self.db.executemany("DELETE FROM allowed WHERE id=? AND state='removed'", [(row["id"],) for row in rows])

    def _stop_order(self, rows: list[sqlite3.Row], state: str, why: str) -> None:
        """Tell the tab that got an order to merge that it no longer holds."""
        for row in rows:
            self._move(row, state, why)
            self._tell(row, f"{why}. Do not merge it.", tab=self.settings.by_hand.get(row["repo"], ""), report=False)

    def gap(self) -> None:
        """Messages could not be read, so an objection or a yes taken back may be missing: no yes given up to now is acted on."""
        self.votes.store.set(allow_gap=str(fr.now_ms()))
        self._stop_order(self.db.execute("SELECT * FROM allowed WHERE state='handed'").fetchall(), "coordinator",
                         "cannot be merged on a member's word now, because some messages could not be read")

    # -- merging

    def tick(self) -> None:
        """Look at what waits. Runs only right after a sync that succeeded, so a yes taken back has been read."""
        if not self.settings.accounts:
            return
        if self.votes.stopped():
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
                if row["id"] not in self._slow:
                    # Mostly over within a minute, and then nobody needs to hear of it.
                    self._slow.add(row["id"])
                elif not row["result"]:
                    known = isinstance(error, fv.NotYet) and _reason(str(error)) != "other"
                    why = str(error).split(":")[0] if known else "GitHub gave no usable answer"
                    self._waits(row, why, "It is tried again every minute.")
        self._report()

    def _objected(self, repo: str, number: int) -> bool:
        if self.votes.refusals(repo, number):
            return True
        last = self.db.execute("SELECT * FROM asks WHERE repo=? AND number=? AND state<>'asking' ORDER BY id DESC LIMIT 1", (repo, number)).fetchone()
        return last is not None and (last["state"] == "declined" or any(
            entry[0] == "no" for entry in self.votes.standing(last["id"]).values()))

    def _look(self, row: sqlite3.Row) -> None:
        repo, number = row["repo"], row["number"]
        if self._asked_about(repo, number):
            # Asked meanwhile, so the question decides.
            self._move(row, "asked", "a question asks about it")
            return
        if self.github.state(repo, number) == "MERGED":
            self._merged(row)
            return
        if row["ts"] <= int(self.votes.store.setting("allow_gap") or 0):
            self._move(row, "coordinator", "some messages could not be read", "owner")
            self._tell(row, "was allowed by a member, but some messages in the rooms could not be read, so an objection may be missing. "
                            "Nothing is merged. The coordinator decides.", coordinator=True)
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
        if row["base"]:
            same = pull.head == row["head"] or (pull.base == row["base"] and self.github.carries(repo, number, pull.base, row["head"], pull.head))
        else:
            # The commit that stood there when the yes was heard, unless it came between the yes and the hearing.
            same = max(self.github.written(repo, row["head"]), self.github.replaced(repo, number)) <= row["ts"] + SAME_MOMENT_MS and (
                pull.head == row["head"] or self.github.carries(repo, number, pull.base, row["head"], pull.head))
            with self.db:
                self.db.execute("UPDATE allowed SET base=? WHERE id=?", (pull.base if same else "", row["id"]))
        if not same:
            self._move(row, "changed", "changed after the yes", "changed")
            self._tell(row, "changed after a member allowed it, so it is not merged. Ask the member again when it is final.")
            return
        if repo in self.settings.by_hand:
            self._move(row, "handed", "merged by its tab", "handed")
            self._tell(row, f"is allowed by a member. Merge it in your order: right before, run fish-say merge-check {repo}#{number} and merge exactly the "
                            "commit it names; then deploy, check the live site and report with a screenshot as a reply to the member.", tab=self.settings.by_hand[repo])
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

    def _waits(self, row: sqlite3.Row, why: str, then: str = "Put it in order now; it is looked at every ten minutes.") -> None:
        """Not ready. The room hears it once, and the tab each new reason."""
        if why != row["result"]:
            with self.db:
                self.db.execute("UPDATE allowed SET result=? WHERE id=?", (why, row["id"]))
            self._tell(row, f"is allowed by a member but cannot be merged yet: {why}. {then} It is merged by itself when ready, "
                            "while the change stays the same.")
            self._add(row, "waits")

    def _move(self, row: sqlite3.Row, state: str, result: str, say: str = "") -> None:
        with self.db:
            self.db.execute("UPDATE allowed SET state=?, result=?, decided=? WHERE id=?", (state, result, fr.now_ms(), row["id"]))
        self.votes.log(state, 0, repo=row["repo"], number=row["number"], message=row["event_id"], result=result)
        if say:
            self._add(row, say)

    # -- telling

    def _add(self, row: sqlite3.Row, say: str) -> None:
        with self.db:
            self.db.execute("UPDATE allowed SET say=? WHERE id=? AND ' '||told||' ' NOT LIKE ?", (say, row["id"], f"% {say} %"))

    def _report(self) -> None:
        """One answer for each message, however many pull requests it named. What could not be posted is tried again."""
        messages: dict[str, list[sqlite3.Row]] = {}
        for row in self.db.execute("SELECT * FROM allowed WHERE say<>'' ORDER BY id").fetchall():
            messages.setdefault(row["event_id"], []).append(row)
        for event_id, rows in messages.items():
            if time.monotonic() < self._next.get(-rows[0]["id"], -1e9):
                continue
            words, joint = _SAY[rows[0]["lang"]], "、" if rows[0]["lang"] in ("zh-Hant", "zh-Hans", "ja") else ", "
            lines = [words["which"].format(row["result"], row["result"].split(" / ")[0]) for row in rows if row["say"] == "which"]
            for say in dict.fromkeys(row["say"] for row in rows if row["say"] not in ("which", "again", "waits")):
                lines.append(words[say].format(joint.join(row["result"] if say == "closed" else f"{row['repo'].split('/')[1]}#{row['number']}"
                                                          for row in rows if row["say"] == say)))
            waiting: dict[str, list[str]] = {}
            for row in rows:
                if row["say"] == "waits":
                    waiting.setdefault(_WAITS_FOR[row["lang"]][_reason(row["result"])], []).append(f"{row['repo'].split('/')[1]}#{row['number']}")
            lines += [words["waits"].format(joint.join(names), reason) for reason, names in waiting.items()]
            lines += [words["again"]] * any(row["say"] == "again" for row in rows)
            if self.votes._send(rows[0]["room_id"], "\n".join(lines), event_id, rows[0]["account"]):
                with self.db:
                    self.db.executemany("UPDATE allowed SET told=trim(told||' '||say), say='' WHERE id=? AND say=?",
                                        [(row["id"], row["say"]) for row in rows])
            else:
                self._next[-rows[0]["id"]] = time.monotonic() + SOON_SECONDS

    def _again(self, room_id: str, event_id: str, sender: str, lang: str, ts: int, wording: str) -> None:
        """Ask for a yes once more. It is kept, so that the request is posted even when the room cannot be reached now."""
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO allowed(event_id, room_id, repo, number, account, lang, ts, state, say, wording) "
                            "VALUES(?,?,'',0,?,?,?,'again','again',?)", (event_id, room_id, sender, lang, ts, wording))

    def _newcomer(self, room_id: str, event_id: str, sender: str, lang: str) -> None:
        """Say once why the yes of a new member does not count yet."""
        once = (0, f"new {self.settings.person(sender)}")
        if self.db.execute("SELECT 1 FROM clarified WHERE ask=? AND person=?", once).fetchone():
            return
        if self.votes._send(room_id, _SAY[lang]["new"].format(self.settings.active_days), event_id, sender):
            with self.db:
                self.db.execute("INSERT OR IGNORE INTO clarified VALUES(?,?)", once)

    def _tell(self, row: sqlite3.Row, what: str, *, coordinator: bool = False, tab: str = "", report: bool = True) -> None:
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
        if report and (not coordinator or "is merged" in what):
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


def check_handed(votes: fv.Votes, repo: str, number: int) -> None:
    """The last look before a tab merges one that a member allowed and that was handed to it."""
    allowed = Allowed(votes, GitHub(), fr.Herdr())
    try:
        votes.read_up_to_now()
        row = votes.db.execute("SELECT * FROM allowed WHERE repo=? AND number=? AND state='handed' ORDER BY id DESC LIMIT 1", (repo, number)).fetchone()
        if row is None:
            raise fv.VoteError("no member's yes stands for it")
        if votes.stopped():
            raise fv.VoteError("voting is stopped")
        if allowed._asked_about(repo, number):
            raise fv.VoteError("a question asks about it now: its answers decide")
        if allowed._objected(repo, number):
            raise fv.VoteError("somebody objected")
        pull = allowed.github.check(repo, number, votes.settings)
        if pull.head != row["head"] and not allowed.github.carries(repo, number, pull.base, row["head"], pull.head):
            raise fv.VoteError("the pull request changed after the member's yes; ask again")
    except (fv.VoteError, fv.NotYet) as error:
        fv.sys.exit(f"DO NOT MERGE: {error}")
    votes.log("checked", 0, repo=repo, number=number, commit=pull.head)
    print(f"OK to merge now: gh pr merge {number} -R {repo} --squash --match-head-commit {pull.head}")
