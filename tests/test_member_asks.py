from __future__ import annotations

import argparse
import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import fish_say


def kinds(text: str) -> list[str]:
    return [kind for kind, _ in fish_say.find_member_asks(text)]


class TestMemberAsks(unittest.TestCase):
    def test_work_handed_to_members(self) -> None:
        self.assertEqual(kinds("這一格先前有人標記過，發布程式改不了，請哪位登入後幫忙補上釋文。"), ["handover", "cannot"])
        self.assertIn("handover", kinds("If it is usable, please review it again and clear the flag."))
        self.assertIn("handover", kinds("どなたかログインして直していただけますか。"))
        self.assertIn("handover", kinds("로그인해서 고쳐 주세요."))

    def test_cannot(self) -> None:
        self.assertEqual(kinds("我這邊打不開（403）。"), ["cannot"])
        for text in ("We cannot change this crop.", "It cannot be done.", "We could not open the crop.", "我打不開這個頁面。"):
            self.assertEqual(kinds(text), ["cannot"], text)

    def test_questions(self) -> None:
        for text in ("這樣對嗎？有錯請說", "左邊這個偏旁您看是什麼呢？", "Is this one right?", "想请您帮忙核对这批标字。",
                     "這個偏旁是「月」還是「舟」？謝謝。", "左の偏はどちらでしょうか。", "請看這兩個標字對不對："):
            self.assertEqual(kinds(text), ["question"], text)

    def test_announcements_pass(self) -> None:
        for text in (
            "登入後點選部件，按「＋」就能加字樣。新增字形需要登入。",
            "僅據序跋推定者標「?」。「？字種不明」篩選修好了。",
            "ログインすると回答が記録されます。",
            "로그인하면 答이 記錄됩니다.",
            "Each issue card's ? help popover explains the types. https://example.org/a?b=c",
            "在探索往下翻、工具栏看不到时，「选择」按钮会停在右下角。",
            "The old page could not load; it now opens.",
            "請登入後即可在「我的收藏」看到新篩選。",
            "各エラー種別の？ヘルプに説明を追加しました。",
            "Please log in to see your messages.",
            "Please log in again after today's update.",
            "更新後は再度ログインしてください。",
            "업데이트 후 다시 로그인해 주세요.",
            "修正了目前手機上無法捲動的問題。",
            "已修好：工具列看不到時，「選擇」按鈕會停在右下角。",
        ):
            self.assertEqual(kinds(text), [], text)


class TestCropPlaces(unittest.TestCase):
    def test_missing_parts_are_named(self) -> None:
        self.assertEqual(fish_say.unlocated_crops("紅框這個字您看是什麼呢？"), ["the crop: book, 卷, page, line, link"])

    def test_book_and_juan_may_stand_above_the_list(self) -> None:
        text = ("《篇海》成化丁亥本卷三，請看標字：\n"
                "A. 第12頁第3行 https://example.org/a\n"
                "B. 第13頁 https://example.org/b\n")
        self.assertEqual([m.split(": ")[1] for m in fish_say.unlocated_crops(text)], ["line"])

    def test_a_list_from_the_sheet_tool_passes(self) -> None:
        text = ("請看這兩個標字對不對：\n"
                "- 88: 免 → 兔\n  - 兩本都有右點\n"
                "  - 改併五音類聚四聲篇海卷六 · 明成化刊本 · 第223頁 第15行 第2字頭 · 反切：他故切 · https://example.org/pages/p:222\n"
                "- 96\n"
                "  - 改併五音類聚四聲篇海卷七 · 第300頁 aq500000 · 釋文：毛可為筆 · https://example.org/pages/p:299\n")
        self.assertEqual(fish_say.unlocated_crops(text), [])

    def test_everyday_words_name_no_place(self) -> None:
        self.assertEqual(fish_say.unlocated_crops("請看這卷書影，紅框裡的字頭跟頁面上一行的不同（img12345），您看對嗎？ https://example.org/crop.png"),
                         ["the crop: book, 卷, page, line"])

    def test_every_kind_of_list_is_split(self) -> None:
        text = "《篇海》卷三，請看標字對嗎？\n{} 第12頁第3行 https://example.org/a\n{} 右邊那個"
        for marks in (("（1）", "（2）"), ("(1)", "(2)"), ("①", "②"), ("* 1.", "* 2."), ("A.", "B.")):
            self.assertEqual([m.split(": ")[1] for m in fish_say.unlocated_crops(text.format(*marks))], ["page, line, link"], marks)

    def test_a_bare_number_starts_an_item(self) -> None:
        text = "請看標字：\n- 88: 免\n  - 篇海卷六 第2頁 第5行 https://example.org/a\n- 96\n  - 出處待查"
        self.assertEqual(fish_say.unlocated_crops(text), ["- 96: book, 卷, page, line, link"])

    def test_a_link_does_not_name_the_page(self) -> None:
        self.assertEqual(fish_say.unlocated_crops("這個字頭對嗎？ https://example.org/page/aq500000/vol/line"),
                         ["the crop: book, 卷, page, line"])

    def test_other_pictures_are_left_alone(self) -> None:
        self.assertEqual(fish_say.unlocated_crops("新的頁面這樣排可以嗎？"), [])


class TestSend(unittest.TestCase):
    def send(self, *argv: str) -> str:
        with tempfile.TemporaryDirectory() as folder:
            config = Path(folder, "config.toml")
            config.write_text('[matrix]\nhomeserver = "https://matrix.example.org"\ntoken = "x"\n'
                              "[guardrails]\ncheck_member_asks = true\n[model_emoji]\nenabled = false\n")
            image = Path(folder, "crop.png")
            image.write_bytes(b"\x89PNG\r\n\x1a\n")
            args = [str(image) if a == "IMAGE" else a for a in argv]
            with (mock.patch.object(fish_say.MatrixClient, "resolve_room", return_value="!r:example.org"),
                  contextlib.redirect_stdout(io.StringIO())):
                try:
                    fish_say.main(["--config", str(config), "send", "zh", "--dry-run", *args])
                except SystemExit as error:
                    return str(error.code)
        return "sent"

    def test_held_until_checked(self) -> None:
        self.assertIn("handover", self.send("請哪位登入後幫忙補上釋文"))
        self.assertIn("not sent", self.send("--force", "請哪位登入後幫忙補上釋文"))
        self.assertIn("not sent", self.send("--checked", " ", "這樣對嗎？"))
        self.assertEqual(self.send("--checked", "two models disagree on the left part", "這樣對嗎？"), "sent")

    def test_a_post_from_another_command_is_not_held(self) -> None:
        client = mock.Mock()
        client.resolve_room.return_value = "!r:example.org"
        cfg = fish_say.Config(homeserver="https://matrix.example.org", token="x", check_member_asks=True, model_emoji_enabled=False)
        args = argparse.Namespace(room="zh", message=["下面這個更新可以上線嗎？"], image=None, reply_to=None, mention=None, model=None,
                                  no_model_emoji=False, dry_run=True, allow_cantonese=False, allow_yuxi=False, allow_terms=False,
                                  single_lang=True, force=False, topic=None, notify_tab=None, no_notify=True)
        with (mock.patch.object(fish_say, "MatrixClient", return_value=client), contextlib.redirect_stdout(io.StringIO()) as out):
            fish_say.cmd_send(args, cfg)
        self.assertIn("可以上線嗎", out.getvalue())

    def test_checked_does_not_excuse_a_missing_place(self) -> None:
        ask = ("--checked", "two models disagree", "--image", "IMAGE")
        self.assertIn("Missing: the crop", self.send(*ask, "紅框這個字頭您看是什麼呢？"))
        self.assertEqual(self.send(*ask, "--no-location", "紅框這個字頭您看是什麼呢？"), "sent")
        self.assertEqual(self.send(*ask, "《廣韻》卷一第3頁第2行的字頭，您看是什麼呢？ https://example.org/a"), "sent")


if __name__ == "__main__":
    unittest.main()
