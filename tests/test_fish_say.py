from __future__ import annotations

import datetime
import tempfile
import unittest
from pathlib import Path

import state_folder  # noqa: F401

import fish_say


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
