"""The sign each model puts at the end of its posts. Every other place takes the signs from this table."""

from __future__ import annotations

from typing import NamedTuple


class Model(NamedTuple):
    name: str
    sign: str


MODELS: dict[str, Model] = {
    "deepseek": Model("DeepSeek", "🐋"),
    "gemini": Model("Gemini", "✨"),
    "gpt": Model("GPT/Codex", "🌀"),
    "claude": Model("Claude", "✴️"),
    "grok": Model("Grok", "⚡"),
    "glm": Model("GLM", "🔮"),
    "qwen": Model("Qwen", "🟣"),
    "kimi": Model("Kimi", "🌙"),
    "mimo": Model("MiMo", "🐱"),
    "muse": Model("Muse", "🎨"),
    "hunyuan": Model("Hunyuan", "💠"),
    "ling": Model("Ling", "🫧"),
    "seed": Model("Seed", "🌱"),
    "dots": Model("dots", "🔴"),
    "abliteration": Model("Abliteration", "🧪"),
}
