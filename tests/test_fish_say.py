from __future__ import annotations

import argparse
import contextlib
import datetime
import io
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import state_folder  # noqa: F401

import fish_say



class VoteCountingTest(unittest.TestCase):
    def test_an_opinion_told_to_be_a_vote_is_found_in_each_language(self):
        for text in ("收到，作／做记一票「分」，谢谢您！", "好的，這就算您一票", "記作一票", "已計入1票", "您這一票收到了", "1票として数えました", "한 표로 기록했습니다",
                     "I counted that as one vote", "Noted as your vote", "Your opinion counts as a vote.", "Your vote has been counted", "收到，您的意見已計入贊成票。",
                     "不錯，這就記一票", "您的一票已記", "您的意見已記為支持票。",
                     "I am noting your opinion as a vote.", "I counted your opinion as a vote for not merging.",
                     "I counted your opinion as one vote but have not changed anything yet.", "您的意見已記作一票支持不同的方案。", "不同意見也記一票", "đã ghi một phiếu"):
            self.assertTrue(fish_say.find_counted_opinion(text), text)

    def test_other_words_pass(self):
        for text in ("知道了，這就按您說的分開", "她說「記一票」", "> 记一票\n知道了", "一票難求", "這張郵票是1票", "賛成は1人で十分", "a note about the vote", "投票還開着", "每人投一票。", "I did not count your opinion as a vote.", "您的意見不會記作一票", "1票として数えません", "計票還沒結束",
                     "The listener counts one vote for each person", "投下您的一票", "每人計一票。", "Each ballot counts as one vote.",
                     "I no longer count your opinion as a vote.", "한 표로 기록하지 마세요.", "她說「先寫「分開」，再記一票」。", "記一下這個字",
                     "One yes from a member of 3 days or more is enough"):
            self.assertEqual(fish_say.find_counted_opinion(text), [], text)


class TestModelDetection(unittest.TestCase):
    def test_explicit_overrides(self) -> None:
        self.assertEqual(fish_say.detect_model(explicit="ds"), "deepseek")
        self.assertEqual(fish_say.detect_model(explicit="DeepSeek"), "deepseek")
        self.assertEqual(fish_say.detect_model(explicit="gemini"), "gemini")
        self.assertEqual(fish_say.detect_model(explicit="gpt"), "gpt")
        self.assertEqual(fish_say.detect_model(explicit="claude"), "claude")
        self.assertIsNone(fish_say.detect_model(explicit="none"))

    def test_proxy_lanes_inside_claude_code(self) -> None:
        self.assertEqual(
            fish_say.detect_model(
                env={
                    "CLAUDECODE": "1",
                    "CLAUDE_CODE_SUBAGENT_MODEL": "deepseek-flash[1m]",
                    "ANTHROPIC_BASE_URL": "https://api.deepseek.com/anthropic",
                },
                ancestors=[["bash", "-c", "fish-say"], ["claude", "--model", "deepseek-flash[1m]"]],
            ),
            "deepseek",
        )
        self.assertEqual(
            fish_say.detect_model(
                env={
                    "CLAUDECODE": "1",
                    "CLAUDE_CODE_SUBAGENT_MODEL": "gpt-6.3-astra",
                    "ANTHROPIC_BASE_URL": "http://127.0.0.1:8317",
                },
                ancestors=[["bash", "-c", "fish-say"], ["claude", "--model", "gpt-6.3-astra"]],
            ),
            "gpt",
        )
        self.assertEqual(
            fish_say.detect_model(
                env={"CLAUDE_CODE_SUBAGENT_MODEL": "glm-5.3"},
                ancestors=[["claude"]],
            ),
            "glm",
        )

    def test_native_claude_and_nested_codex(self) -> None:
        self.assertEqual(
            fish_say.detect_model(
                env={"CLAUDECODE": "1", "CLAUDE_CODE_SANDBOXED": "1"},
                ancestors=[["bash", "-c", "fish-say"], ["claude", "--dangerously-skip-permissions"]],
            ),
            "claude",
        )
        self.assertEqual(
            fish_say.detect_model(
                env={"CLAUDECODE": "1", "CLAUDE_CODE_SUBAGENT_MODEL": "deepseek-flash[1m]"},
                ancestors=[["bash", "-c", "fish-say"], ["codex", "exec"], ["claude", "--model", "deepseek-flash[1m]"]],
            ),
            "gpt",
        )

    def test_manual_shell_returns_none(self) -> None:
        self.assertIsNone(
            fish_say.detect_model(
                env={"CLAUDE_CODE_SANDBOXED": "1"},
                ancestors=[["fish"]],
            )
        )

    def test_antigravity_transcript_model_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            conv_id = "conv-test-123"
            logs_dir = Path(tmp) / "brain" / conv_id / ".system_generated" / "logs"
            logs_dir.mkdir(parents=True)
            (logs_dir / "transcript.jsonl").write_text(
                '{"step_index":1,"model":"claude-opus-4-6"}\n',
                encoding="utf-8",
            )
            env = {
                "ANTIGRAVITY_AGENT": "1",
                "ANTIGRAVITY_APP_DATA_DIR": tmp,
                "ANTIGRAVITY_CONVERSATION_ID": conv_id,
            }
            self.assertEqual(fish_say.detect_model(env=env, ancestors=[["agy"]]), "claude")
            self.assertEqual(fish_say.detect_model(env=env, ancestors=[]), "claude")

            (logs_dir / "transcript.jsonl").write_text(
                '{"step_index":1,"model":"claude-opus-4-6"}\n'
                '{"step_index":2,"model":"gemini-4-neon-medium"}\n',
                encoding="utf-8",
            )
            self.assertEqual(fish_say.detect_model(env=env, ancestors=[["agy"]]), "gemini")

    def test_apply_model_emoji_replaces_trailing_icons(self) -> None:
        self.assertEqual(fish_say.apply_model_emoji("hello", "✨"), "hello ✨")
        self.assertEqual(fish_say.apply_model_emoji("hello ✨", "✨"), "hello ✨")
        self.assertEqual(fish_say.apply_model_emoji("hello 🐳", "✨"), "hello ✨")
        self.assertEqual(fish_say.apply_model_emoji("hello 🐳 ✨", "✨"), "hello ✨")
        self.assertEqual(fish_say.apply_model_emoji("hello 🐋", "✨"), "hello ✨")
        self.assertEqual(fish_say.apply_model_emoji("hello ✴️", "🌀"), "hello 🌀")
        self.assertEqual(fish_say.apply_model_emoji("", "✨"), "")

    def test_find_repeated_persona_emoji(self) -> None:
        self.assertEqual(fish_say.find_repeated_persona_emoji("你好 🐳\nEnglish"), 0)
        self.assertEqual(fish_say.find_repeated_persona_emoji("你好 🐳\n한국어 🐳\n日本語 🐳\nEN 🐳"), 4)
        self.assertEqual(fish_say.find_repeated_persona_emoji("引用「🐳」和正文 🐳"), 0)


class TestConfigAndGuardrails(unittest.TestCase):
    def test_load_config_toml(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(
                """
[matrix]
homeserver = "https://matrix.example.org"
token = "tok123"
timezone_offset_hours = 9

[guardrails]
max_length = 1000
reject_cantonese = true
exclude_text_pattern = "\\\\bSECRET\\\\b"
exclude_dir_prefixes = ["private-proj"]

[guardrails.forbidden_terms]
"罕用字[圖图図][典集]" = "珍字集覽 / 珍字集覧"

[model_emoji]
enabled = true

[model_emoji.map]
custom = "🦉"
""".strip(),
                encoding="utf-8",
            )
            cfg = fish_say.load_config(cfg_path, env={})
            self.assertEqual(cfg.homeserver, "https://matrix.example.org")
            self.assertEqual(cfg.server_name, "example.org")
            self.assertEqual(cfg.token, "tok123")
            self.assertEqual(cfg.max_length, 1000)
            self.assertTrue(cfg.reject_cantonese)
            self.assertEqual(cfg.model_emojis["custom"], "🦉")
            self.assertIsNotNone(fish_say.find_excluded_project("mentions SECRET here", cfg))
            self.assertIsNone(fish_say.find_excluded_project("clean text", cfg))
            self.assertIsNotNone(
                fish_say.find_excluded_project("clean text", cfg, cwd=Path("/tmp/private-proj-branch"))
            )
            self.assertEqual(
                fish_say.find_forbidden_terms("罕用字圖典與罕用字図典已上線", cfg.forbidden_terms),
                [("罕用字圖典", "珍字集覽 / 珍字集覧"), ("罕用字図典", "珍字集覽 / 珍字集覧")],
            )
            self.assertEqual(
                fish_say.find_forbidden_terms("珍字集覽與珍字集覧已上線", cfg.forbidden_terms),
                [],
            )

    def test_multilingual_and_cantonese_helpers(self) -> None:
        self.assertEqual(
            fish_say.missing_announcement_languages("中文 日本語です 한국어 English text"),
            [],
        )
        self.assertIn("Japanese", fish_say.missing_announcement_languages("中文 한국어 English text"))
        self.assertEqual(fish_say.find_cantonese("而家搞掂咗"), ["而家", "搞掂", "咗"])
        self.assertEqual(fish_say.find_cantonese("現在已經完成了"), [])

    def test_find_locale_yuxi(self) -> None:
        self.assertTrue(fish_say.find_locale_yuxi("補齊全10種語系"))
        self.assertTrue(fish_say.find_locale_yuxi("多語系翻譯與語系檔拆分"))
        self.assertTrue(fish_say.find_locale_yuxi("支持10种语系"))
        self.assertEqual(fish_say.find_locale_yuxi("漢藏語系與印歐語系屬於不同語系"), [])
        self.assertEqual(fish_say.find_locale_yuxi("補齊全10種介面語言與語言版本"), [])

    def test_taiwan_wording_is_found_with_the_word_to_use(self) -> None:
        post = "【字形大圖譜更新】已合併上線全公開專案更新帳本與每日總計工具：支援跨公開專案彙整完整變更紀錄（#3549）。"
        self.assertEqual(fish_say.find_taiwan_wording(post), [("專案", "項目 / 計劃"), ("支援", "支持")])
        for word in ("專案", "支援", "軟體", "網路", "資訊", "預設", "影片", "連結", "介面", "伺服器", "螢幕",
                     "软体", "网路", "资讯", "预设", "连结", "萤幕"):
            self.assertEqual([found for found, _ in fish_say.find_taiwan_wording(f"這個{word}已更新")], [word])

    def test_mainland_wording_and_other_words_pass(self) -> None:
        for text in ("項目、計劃、支持、軟件、網絡、信息、默認、視頻、鏈接、界面、服務器、屏幕",
                     "聯網路徑、仲介面臨、攝影片段、軟體動物、相連結構、分支援引", "中央研究院資訊科學研究所",
                     "不應干預設計流程", "人物簡介面板", "網路由器", "互聯網路線圖", "專案組已成立"):
            self.assertEqual(fish_say.find_taiwan_wording(text), [], text)

    def test_taiwan_wording_in_quotations_titles_and_links_passes(self) -> None:
        for text in ("您說的「專案『支援』」已經改好", "《資訊網路專案》已收入", "> 這個專案支援嗎\n支持的",
                     "見 https://example.org/專案", "見 https://example.org/wiki/foo-專案", "https://example.org/中文/專案?title=Help:專案 已改",
                     "會員說'專案'。", '他說："這個專案\n支援搜尋"'):
            self.assertEqual(fish_say.find_taiwan_wording(text), [], text)
        self.assertEqual(fish_say.find_taiwan_wording("見 https://example.org/a，專案已更新"), [("專案", "項目 / 計劃")])

    def test_taiwan_wording_looks_only_at_the_chinese_of_a_post_in_four_languages(self) -> None:
        rest = "檢索 支援을 넓혔습니다。連結도 고쳤습니다。\n\n【検索支援】\n連結の支援を広げました。\n\nSearch support is wider."
        self.assertEqual(fish_say.find_taiwan_wording("支持更多檢索。\n\n" + rest), [])
        self.assertEqual(fish_say.find_taiwan_wording("支援更多檢索。\n\n" + rest), [("支援", "支持")])
        self.assertEqual(fish_say.find_taiwan_wording("支援更多檢索。\n" + rest), [("支援", "支持")])
        for text in ("【検索支援】\n\n検索を改善しました。", "【技術 支援】\n\n검색을 개선했습니다.", "技術的支援\n検索を改善しました。", "【支援：】\n検索を改善しました。"):
            self.assertEqual(fish_say.find_taiwan_wording(text), [], text)
        for text, count in (("這個專案支援ひらがな檢索。", 2), ("專案新增ひらがな檢索。", 1), ("已支援・連結匯出", 2)):
            self.assertEqual(len(fish_say.find_taiwan_wording(text)), count, text)

    def test_taiwan_wording_before_a_word_it_runs_into(self) -> None:
        for text in ("這個工具支援用戶登入", "支援引用文獻", "部分支援", "支援引擎"):
            self.assertEqual(fish_say.find_taiwan_wording(text), [("支援", "支持")], text)
        for text, word in (("專案組件", "專案"), ("網路由我們維護", "網路"), ("資訊管理功能", "資訊")):
            self.assertEqual([found for found, _ in fish_say.find_taiwan_wording(text)], [word])

    def test_taiwan_wording_in_deeply_nested_titles_ends_soon(self) -> None:
        started = time.monotonic()
        fish_say.find_taiwan_wording("《" * 50_000 + "專案" + "》" * 50_000)
        self.assertLess(time.monotonic() - started, 5)

    def test_taiwan_wording_holds_a_post_only_when_switched_on(self) -> None:
        def send(guard: bool, force: bool = False) -> str:
            client = mock.Mock()
            client.resolve_room.return_value = "!r:example.org"
            cfg = fish_say.Config(homeserver="https://matrix.example.org", token="x", reject_taiwan_wording=guard, model_emoji_enabled=False)
            args = argparse.Namespace(room="zh", message=["專案已更新。"], image=None, reply_to=None, mention=None, model=None,
                                      no_model_emoji=False, dry_run=True, allow_cantonese=False, allow_yuxi=False, allow_terms=False,
                                      single_lang=True, force=force, topic=None, notify_tab=None, no_notify=True)
            with contextlib.redirect_stdout(io.StringIO()) as out:
                try:
                    fish_say.cmd_send(args, cfg, client)
                except SystemExit as error:
                    return str(error.code)
            return out.getvalue()

        self.assertIn("專案 -> 項目 / 計劃", send(True))
        self.assertIn("專案已更新", send(True, force=True))
        self.assertIn("專案已更新", send(False))

    def test_the_line_of_a_job_is_held_to_the_same_words(self) -> None:
        cfg = fish_say.Config(reject_taiwan_wording=True)
        with mock.patch.object(fish_say.fish_progress, "cmd_job") as write:
            for line, title in (("匯出連結已備好", None), ("已完成", "網路字典"), ("支援更多檢索", "検索ツール")):
                with self.assertRaises(SystemExit):
                    fish_say.cmd_job(argparse.Namespace(line=line, title=title), cfg)
            write.assert_not_called()
            fish_say.cmd_job(argparse.Namespace(line="鏈接已備好", title=None), cfg)
            write.assert_called_once()

    def test_find_glyphotheca_site_misuse(self) -> None:
        self.assertTrue(fish_say.find_glyphotheca_site_misuse("補入集字淵藪訓讀頁：https://han.mkpo.li/hun"))
        self.assertTrue(fish_say.find_glyphotheca_site_misuse("集字淵藪（han.mkpo.li）連上四個新專頁"))
        self.assertTrue(fish_say.find_glyphotheca_site_misuse("Glyphotheca (han.mkpo.li) launched four new pages"))
        self.assertTrue(fish_say.find_glyphotheca_site_misuse("Glyphotheca website: https://han.mkpo.li — community update."))
        self.assertTrue(fish_say.find_glyphotheca_site_misuse("Glyphotheca is Han Input."))
        self.assertTrue(fish_say.find_glyphotheca_site_misuse("集字淵藪就是漢字檢索。"))
        self.assertTrue(fish_say.find_glyphotheca_site_misuse("Glyphotheca: https://han.mkpo.li新版上線"))
        self.assertTrue(fish_say.find_glyphotheca_site_misuse("集字渊薮的避讳字表新增條目"))
        self.assertTrue(fish_say.find_glyphotheca_site_misuse("集字淵藪新增《清化觀風》喃字對照（/thanh-hoa）"))
        self.assertTrue(fish_say.find_glyphotheca_site_misuse("集字淵藪訓讀頁不是空的，已補48條"))
        self.assertTrue(fish_say.find_glyphotheca_site_misuse("集字淵藪（han.mkpo.li）只是新增四頁"))
        self.assertTrue(fish_say.find_glyphotheca_site_misuse("Glyphotheca is our community. Han Input is called Glyphotheca."))
        self.assertEqual(
            fish_say.find_glyphotheca_site_misuse("補入漢字苑（han.mkpo.li）訓讀頁：https://han.mkpo.li/hun"),
            [],
        )
        self.assertEqual(
            fish_say.find_glyphotheca_site_misuse("字苑網（han.mkpo.li）避諱字表更新"),
            [],
        )
        self.assertEqual(
            fish_say.find_glyphotheca_site_misuse("歡迎來到集字淵藪｜Glyphotheca社群！"),
            [],
        )
        self.assertEqual(
            fish_say.find_glyphotheca_site_misuse("集字淵藪的工具分享活動今晚在社群舉行。"),
            [],
        )
        self.assertEqual(
            fish_say.find_glyphotheca_site_misuse("han.mkpo.li is Han Input, never Glyphotheca."),
            [],
        )
        self.assertEqual(
            fish_say.find_glyphotheca_site_misuse("請勿將漢字檢索稱為集字淵藪訓讀頁。"),
            [],
        )
        self.assertEqual(
            fish_say.find_glyphotheca_site_misuse("Glyphotheca mirrors at han.mkpo.li.example.org"),
            [],
        )
        self.assertEqual(
            fish_say.find_glyphotheca_site_misuse("集字淵藪是本社群大群的名稱，https://han.mkpo.li 應稱作漢字苑（字苑）。"),
            [],
        )
        self.assertEqual(
            fish_say.find_glyphotheca_site_misuse("Glyphotheca is this community space; https://han.mkpo.li is Han Input."),
            [],
        )

    def test_parse_since(self) -> None:
        tz = datetime.timezone.utc
        now_ms = int(datetime.datetime.now(tz).timestamp() * 1000)
        since_ms = fish_say.parse_since("2h", tz)
        self.assertAlmostEqual(now_ms - since_ms, 7200 * 1000, delta=5000)


if __name__ == "__main__":
    unittest.main()
