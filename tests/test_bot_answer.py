"""A post that answers what the chat bot has answered: held until its answer has been read."""

import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import fish_follows
import fish_replies
import fish_say

OWN = "@fish:example.org"


def said(event_id: str, body: str, to: str = "$ask", sender: str = OWN, ago: int = 3600, **more: object) -> dict:
    return {"type": "m.room.message", "event_id": event_id, "sender": sender, "origin_server_ts": fish_replies.now_ms() - ago * 1000,
            "content": {"body": body, "m.relates_to": {"m.in_reply_to": {"event_id": to}}, **more}}


class BotAnswerTests(unittest.TestCase):
    def send(self, chunk: list[dict], *argv: str, fails: bool = False) -> tuple[str, list[dict]]:
        sent: list[dict] = []

        def api(client, method, path, body=None, **_):
            if method == "PUT":
                sent.append(body)
                return {"event_id": "$new"}
            if "/context/" in path:
                if fails:
                    raise TimeoutError
                return {"end": "a"}
            if "/messages?" in path:
                return {"chunk": chunk, "end": "b"} if "from=a" in path else {"chunk": []}  # The last page has no end.
            event = path.rpartition("/event/")[2].replace("%24", "$")
            return next((one for one in chunk if one["event_id"] == event), {"sender": "@someone:example.org"})

        with (tempfile.TemporaryDirectory() as folder, mock.patch.object(fish_say.MatrixClient, "resolve_room", return_value="!r:example.org"),
              mock.patch.object(fish_say.MatrixClient, "api", api), mock.patch.object(fish_say.MatrixClient, "room_members", return_value={}),
              mock.patch.object(sys, "stdin", io.StringIO()), contextlib.redirect_stdout(io.StringIO()) as out):
            config = Path(folder) / "config.toml"
            config.write_text(f'[matrix]\nhomeserver = "https://matrix.example.org"\ntoken = "x"\nbot_user_id = "{OWN}"\n[model_emoji]\nenabled = false\n')
            try:
                fish_say.main(["--config", str(config), "send", "zh", "--no-notify", *argv])
            except SystemExit as error:
                return str(error.code), sent
        return out.getvalue(), sent

    def test_the_evening_of_27_december(self) -> None:
        """「順」 was answered by the bot at 19:12, and a tab said at 19:17 that it was looking into it."""
        done = said("$hers", "对上了：避讳字形从「未编码」改成了 U+2944E")
        told, sent = self.send([done], "--reply-to", "$ask", "收到，正在对U+2944E")
        self.assertEqual(sent, [])
        self.assertIn("改成了 U+2944E", told)
        for option in ("--adds", "--corrects", "--news"):
            self.assertIn(f"{option} '$hers'", told)
        told, sent = self.send([done], "--reply-to", "$ask", "--force", "收到，正在对U+2944E")
        self.assertEqual(sent, [])

    def test_the_post_that_goes_on_is_marked(self) -> None:
        first = said("$hers", "对上了：避讳字形从「未编码」改成了 U+2944E")
        for option, kind, opening in (("--adds", "adds", "↳ 补充："), ("--corrects", "corrects", "↳ 更正：")):
            with self.subTest(option):
                _, sent = self.send([first], "--reply-to", "$ask", option, "$hers", "另一形也查到了，说明在第36页")
                self.assertEqual(sent[0]["body"], opening + "另一形也查到了，说明在第36页")
                self.assertEqual(sent[0][fish_follows.KEY], {"event": "$hers", "kind": kind})
                self.assertEqual(sent[0]["m.relates_to"], {"m.in_reply_to": {"event_id": "$hers"}})
                self.assertEqual(sent[0]["m.mentions"], {"user_ids": ["@someone:example.org"]})

    def test_news_has_no_mark(self) -> None:
        _, sent = self.send([said("$hers", "記下了")], "--reply-to", "$ask", "--news", "$hers", "已經上線了")
        self.assertEqual((sent[0]["body"], sent[0]["m.relates_to"]["m.in_reply_to"]["event_id"]), ("已經上線了", "$ask"))
        self.assertNotIn(fish_follows.KEY, sent[0])
        told, sent = self.send([said("$hers", "The page is live.")], "--reply-to", "$ask", "--news", "$hers", "The page is live")
        self.assertEqual(sent, [])
        self.assertIn("only repeats", told)

    def test_news_is_a_change_some_time_after_the_answer(self) -> None:
        for ago, body in ((3600, "第36頁也有這個字"), (3600, "One more source is on page 36"), (300, "已經上線了")):
            told, sent = self.send([said("$hers", "記下了", ago=ago)], "--reply-to", "$ask", "--news", "$hers", body)
            self.assertEqual(sent, [], body)
            self.assertIn("--adds '$hers'", told)
        for body in ("已經改好上線了", "PR 已合并", "公開しました", "반영했습니다", "Trang đã lên", "It is merged"):
            self.assertEqual(len(self.send([said("$hers", "記下了")], "--reply-to", "$ask", "--news", "$hers", body)[1]), 1, body)

    def test_the_old_option_names_the_new_ones(self) -> None:
        told, sent = self.send([], "--reply-to", "$ask", "--bot-answer-seen", "$hers", "x")
        self.assertEqual(sent, [])
        for option in ("--adds '$hers'", "--corrects '$hers'", "--news '$hers'"):
            self.assertIn(option, told)

    def test_a_repetition_is_refused(self) -> None:
        """Two posts of 27 December, six seconds apart."""
        first = said("$hers", "是我看漏了，526 早就开着，这两条都在里面，不用再开新的")
        for more in ([], ["--force"]):
            told, sent = self.send([first], "--reply-to", "$ask", "--adds", "$hers", *more, "是我看漏了，526 早就开着")
            self.assertEqual(sent, [])
            self.assertIn("only repeats", told)

    def test_a_reply_to_the_bots_own_answer_goes_on_from_it(self) -> None:
        first = said("$hers", "記在 #526 了")
        told, sent = self.send([first], "--reply-to", "$hers", "編號其實是 #562")
        self.assertEqual(sent, [])
        _, sent = self.send([first], "--reply-to", "$hers", "--corrects", "$hers", "編號其實是 #562")
        self.assertEqual((sent[0]["body"], sent[0]["m.mentions"]["user_ids"]), ("↳ 更正：編號其實是 #562", ["@someone:example.org"]))

    def test_a_reply_to_a_marked_second_post_goes_on_from_the_first(self) -> None:
        chunk = [said("$hers", "記在 #526 了"), said("$two", "↳ 補充：第36頁也有", to="$hers", **{fish_follows.KEY: {"event": "$hers", "kind": "adds"}})]
        self.assertEqual(self.send(chunk, "--reply-to", "$two", "第36頁也有")[1], [])
        self.assertEqual(self.send(chunk, "--reply-to", "$two", "--adds", "$two", "第36頁也有")[1], [])
        _, sent = self.send(chunk, "--reply-to", "$two", "--adds", "$two", "圖版在第40頁")
        self.assertEqual((sent[0]["m.relates_to"]["m.in_reply_to"]["event_id"], sent[0]["m.mentions"]["user_ids"]), ("$hers", ["@someone:example.org"]))

    def test_a_newer_answer_has_to_be_read_too(self) -> None:
        for second in (said("$two", "bb cc"), said("$two", "bb cc", to="$one", **{fish_follows.KEY: {"event": "$one", "kind": "adds"}})):
            chunk = [said("$one", "aa"), second]
            told, sent = self.send(chunk, "--reply-to", "$ask", "--adds", "$one", "dd")
            self.assertEqual(sent, [])
            self.assertIn("$two", told)
            _, sent = self.send(chunk, "--reply-to", "$ask", "--adds", "$two", "dd")
            self.assertEqual(sent[0][fish_follows.KEY]["event"], "$one")

    def test_only_one_of_the_three(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.send([], "--reply-to", "$ask", "--adds", "$a", "--news", "$a", "x"), ("2", []))

    def test_other_posts_do_not_hold_it(self) -> None:
        others = [said("$1", "a post of a tab", **{fish_replies.RELAY_KEY: True}), said("$6", "等負責的夥伴答覆您", **{fish_say.PLACEHOLDER_KEY: True}), said("$2", "somebody else", sender="@a:example.org"),
                  said("$3", "another question", to="$other"), said("$4", "* edited", **{"m.new_content": {"body": "edited"}}),
                  {"type": "m.room.message", "event_id": "$5", "sender": OWN, "content": {"body": "no reply"}}]
        _, sent = self.send(others, "--reply-to", "$ask", "x")
        self.assertEqual(len(sent), 1)

    def test_a_room_that_cannot_be_read_does_not_stop_a_post(self) -> None:
        _, sent = self.send([], "--reply-to", "$ask", "x", fails=True)
        self.assertEqual(len(sent), 1)

    def test_a_post_that_is_no_reply_is_not_held(self) -> None:
        _, sent = self.send([said("$hers", "a")], "x")
        self.assertEqual(len(sent), 1)


class FollowTests(unittest.TestCase):
    def test_the_language_decides_the_opening(self) -> None:
        for body, adds, corrects in (("另一個字也查到了", "↳ 補充：", "↳ 更正："), ("另一个字也查到了", "↳ 补充：", "↳ 更正："), ("もう一字も見つかりました", "↳ 補足：", "↳ 訂正："),
                                     ("다른 글자도 찾았습니다", "↳ 보충: ", "↳ 정정: "), ("Chữ kia cũng đã tìm thấy", "↳ Bổ sung: ", "↳ Đính chính: "),
                                     ("The other one is found", "↳ Addition: ", "↳ Correction: ")):
            with self.subTest(body):
                self.assertEqual(fish_follows.follow(body, "adds", ["#1"]), adds + body)
                self.assertEqual(fish_follows.follow(body, "corrects", ["#1"]), corrects + body)

    def test_names_and_quotations_do_not_decide_the_language(self) -> None:
        for body, opening in (("@민수 The archive is searchable.", "↳ Addition: "), ("這個字的日文訓讀是「やま」。", "↳ 補充："), ("這個字在日文裏的訓讀寫作やま。", "↳ 補充："),
                              ("「山」です", "↳ 補足："), ("漢字字体比較表を更新。", "↳ 補足："), ("現在の漢字字体比較表を更新。", "↳ 補足："), ("「やま」", "↳ 補足：")):
            with self.subTest(body):
                self.assertEqual(fish_follows.follow(body, "adds", ["#1"]), opening + body)

    def test_one_letter_sign_or_word_left_out_corrects(self) -> None:
        for body, answer in (("Use B.", "Use A."), ("The value is -5.", "The value is 5."), ("The value is \u22125.", "The value is 5."),
                             ("It is in the list.", "It is not in the list."), ("是 3.5", "是 3.6"), ("數值是-5", "數值是5"), ("Use foo_bar.", "Use foo-bar.")):
            with self.subTest(body):
                fish_follows.follow(body, "corrects", [answer])

    def test_two_answers_put_together_are_nothing_new(self) -> None:
        for kind in ("corrects", "news"):
            with self.assertRaisesRegex(ValueError, "only repeats"):
                fish_follows.follow("The patch is merged. The page is live.", kind, ["The page is live.", "The patch is merged."])
            with self.assertRaisesRegex(ValueError, "only repeats"):
                fish_follows.follow("The patch is merged; the page is live.", kind, ["The page is live.", "The patch is merged."])
            fish_follows.follow("The patch is merged. The table is live.", kind, ["The page is live.", "The patch is merged."])

    def test_a_word_in_a_link_is_no_change(self) -> None:
        self.assertFalse(fish_follows.is_news("One more source: https://example.org/live", 3_600_000))
        self.assertFalse(fish_follows.is_news("One more source: https://example.org/更新", 3_600_000))
        self.assertTrue(fish_follows.is_news("It is live: https://example.org/a", 3_600_000))
        self.assertTrue(fish_follows.is_news("https://example.org/a已經上線了", 3_600_000))

    def test_a_mention_is_nothing_new(self) -> None:
        for kind in ("adds", "corrects", "news"):
            for name in ("@alice:example.org ", "@Alice, "):
                with self.subTest(kind=kind, name=name), self.assertRaisesRegex(ValueError, "only repeats"):
                    fish_follows.follow(name + "The page is live.", kind, ["The page is live."])

    def test_an_opening_written_by_hand_is_not_doubled(self) -> None:
        for own in ("補充：", "↳ 補充：", "↳補充 ", "更正："):
            self.assertEqual(fish_follows.follow(own + "另一個字也查到了", "adds", ["好"]), "↳ 補充：另一個字也查到了")
        self.assertEqual(fish_follows.follow("補充資料在第三頁", "adds", ["好"]), "↳ 補充：補充資料在第三頁")

    def test_a_small_correction_passes(self) -> None:
        answer = "這個字的左旁是手，右旁是毛，出自廣韻卷三"
        for body in ("這個字的左旁是手，右旁是毛，出自集韻卷三", "這個字的左旁是手，右旁是毛，出自廣韻卷三第5頁"):
            fish_follows.follow(body, "corrects", [answer])
        with self.assertRaisesRegex(ValueError, "only repeats"):
            fish_follows.follow(answer, "corrects", [answer])

    def test_a_new_number_link_or_attachment_is_new(self) -> None:
        answer = "這個字已經收進珍字集覽了"
        for body in (answer + "：R+0005", answer + " https://example.org/a"):
            fish_follows.follow(body, "adds", [answer])
        fish_follows.follow(answer, "adds", [answer], attached=True)
        for body in (answer, "@渚老師，" + answer, answer + "喔"):
            with self.subTest(body), self.assertRaises(ValueError):
                fish_follows.follow(body, "adds", [answer])

    def test_one_apology_is_enough(self) -> None:
        with self.assertRaisesRegex(ValueError, "sorry already"):
            fish_follows.follow("對不起，應該是第5頁", "corrects", ["抱歉，是第3頁"])
        fish_follows.follow("對不起，應該是第5頁", "corrects", ["是第3頁"])

    def test_no_words(self) -> None:
        with self.assertRaisesRegex(ValueError, "needs words"):
            fish_follows.follow("", "adds", ["a"], attached=True)


if __name__ == "__main__":
    unittest.main()
