#!/usr/bin/env python3
"""Zero-dependency Matrix CLI for bots and coding agents.

Subcommands:
  fish-say rooms
  fish-say find [room] [--all] [--sender TEXT] [--match TEXT] [--limit N] [--since SPEC] [-v] [--json]
  fish-say send <room> [--reply-to EVENT_ID] [--mention USER] [--image PATH] [--file PATH] [--model NAME] [--dry-run] [--force]
                [--topic TEXT] [--notify-tab TAB] [--no-notify] [MESSAGE...]
  fish-say inbox [ITEM...] [--unread] [--all] [--peek] [--json]
  fish-say listen [--once] [--dry-run]
  fish-say findings [FAILURE] [--all] [--scan SPEC] [--issue URL | --live | --done | --ignore WHY | --limit WHY] [--json]

<room> accepts a room ID (!...), local alias (#room, room, or #room:example.org),
a unique case-insensitive substring of a joined room's name, or `all` (same as `--all`) for `find`.

Configuration is loaded from ~/.config/fish-say/config.toml (or $FISH_SAY_CONFIG)
and can be overridden with environment variables (FISH_SAY_HOMESERVER, FISH_SAY_TOKEN,
FISH_SAY_TOKEN_FILE, FISH_SAY_SERVER_NAME, FISH_SAY_BOT_USER_ID, FISH_SAY_MODEL).
"""

from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import dataclasses
import datetime
import hashlib
import html
import http.client
import json
import mimetypes
import os
import re
import sqlite3
import ssl
import struct
import sys
import threading
import tomllib
import urllib.parse
import uuid
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path

import fish_cards
import fish_directions
import fish_files
import fish_findings
import fish_issues
import fish_jobs
import fish_looks
import fish_models
import fish_pages
import fish_progress
import fish_replies
import fish_review
import fish_votes

DEFAULT_CONFIG_PATH = Path.home() / ".config" / "fish-say" / "config.toml"
DEFAULT_USER_AGENT = "fish-say/0.1"
DEFAULT_MAX_LENGTH = 1800
ANSWER_PAGES = 5
# Set by the chat bot on a line that only holds the place of somebody else's answer.
PLACEHOLDER_KEY = "io.github.mkpoli.fish_bot.placeholder"
# The chat bot varies the written forms of its lines for fun, and carries the plain line under this key.
PLAIN_KEY = "io.github.mkpoli.fish_bot.plain"

_URL_RE = re.compile(r"https?://\S+")
_QUOTED_CHAR_RE = re.compile(r"[「『\"'`].?[」』\"'`]")
_CANTONESE_RE = re.compile(
    r"[咗嘅喺冇啲佢㗎喎咁嚟嘢嗰睇搵啩啫]"
    r"|唔(?![唔…\.\s，,。！!？?）)』」])"
    r"|而家|交畀|畀(?:你|我|佢|大家|人|維護者|系統|[A-Za-z])"
    r"|係咪|點解|仲有|仲可以|仲未|記低|寫埋|講返|返去|呢個|呢條|呢部|呢批|呢度|呢邊|呢次"
    r"|點樣|邊個|邊度|幾時|搞掂|執好|執返|整好|用緊|跑緊|開緊|做緊|等緊"
)

_HAN_RE = re.compile(r"[\u4e00-\u9fff]")
_KANA_RE = re.compile(r"[\u3040-\u30ff]")
_HANGUL_RE = re.compile(r"[\uac00-\ud7af]")
_LATIN_WORD_RE = re.compile(r"[A-Za-z]{4,}")
_ZH_HONORIFIC_SUFFIX_RE = re.compile(r"^\s*(?:老師|老师|先生|女士|小姐|同學|同学|師兄|师兄|師姐|师姐|大大|大|兄|君)")
_ZH_INFORMAL_YOU_RE = re.compile(r"(?<!迷)[你妳]")

MODEL_EMOJIS: dict[str, str] = {key: model.sign for key, model in fish_models.MODELS.items()}

_MODEL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("deepseek", re.compile(r"deepseek|reasonix|\bds\b", re.IGNORECASE)),
    ("gemini", re.compile(r"gemini|antigravity|\bagy\b", re.IGNORECASE)),
    ("gpt", re.compile(r"\bgpt\b|gpt[-._\d]|codex|openai|\bo[134](?:-|$)|astra", re.IGNORECASE)),
    ("grok", re.compile(r"grok|x-ai|x\.ai", re.IGNORECASE)),
    ("glm", re.compile(r"\bglm\b|glm[-._\d]|zhipu|z\.ai|z-ai", re.IGNORECASE)),
    ("qwen", re.compile(r"qwen|aliyuncs", re.IGNORECASE)),
    ("kimi", re.compile(r"kimi|moonshot", re.IGNORECASE)),
    ("mimo", re.compile(r"mimo|xiaomi", re.IGNORECASE)),
    ("muse", re.compile(r"\bmuse\b|muse[-._\s]", re.IGNORECASE)),
    ("hunyuan", re.compile(r"hunyuan|\bhy4\b|tencent", re.IGNORECASE)),
    ("ling", re.compile(r"\bling\b|inclusionai", re.IGNORECASE)),
    ("seed", re.compile(r"\bseed\b|seed[-._\d]", re.IGNORECASE)),
    ("dots", re.compile(r"\bdots\d|\bdots\b", re.IGNORECASE)),
    ("abliteration", re.compile(r"abliterat", re.IGNORECASE)),
    ("claude", re.compile(r"claude|anthropic|opus|sonnet|haiku", re.IGNORECASE)),
)

_AGENT_BINARIES: dict[str, str] = {
    "agy": "gemini",
    "antigravity": "gemini",
    "gemini": "gemini",
    "codex": "gpt",
    "reasonix": "deepseek",
    "grok": "grok",
    "kimi": "kimi",
    "claude": "claude",
    "opencode": "",
}

_BOUNDARY_BINARIES = frozenset({"herdr", "tmux", "screen", "sshd", "systemd", "init"})
_PERSONA_WHALE = "🐳"
_TRANSCRIPT_MODEL_RE = re.compile(r'"model"\s*:\s*"([^"]+)"')


@dataclasses.dataclass
class Config:
    homeserver: str = ""
    server_name: str = ""
    token: str = ""
    token_file: Path | None = None
    bot_user_id: str = ""
    user_agent: str = DEFAULT_USER_AGENT
    max_length: int = DEFAULT_MAX_LENGTH
    tz: datetime.tzinfo = datetime.timezone.utc
    # Optional guardrails (all off by default for generic open-source use)
    reject_cantonese: bool = False
    reject_taiwan_wording: bool = False
    reject_vote_counting: bool = False
    require_multilingual_announcements: bool = False
    single_lang_aliases: frozenset[str] = frozenset({"zh", "ja", "ko", "vi", "en"})
    enforce_chinese_reply_courtesy: bool = False
    check_member_asks: bool = False
    crop_place_hint: str = ""
    exclude_text_pattern: re.Pattern[str] | None = None
    exclude_dir_prefixes: tuple[str, ...] = ()
    exclude_reason: str = "excluded by local configuration"
    forbidden_terms: tuple[tuple[re.Pattern[str], str], ...] = ()
    # Model emoji tagging
    model_emoji_enabled: bool = True
    model_emojis: dict[str, str] = dataclasses.field(default_factory=lambda: dict(MODEL_EMOJIS))
    replies: fish_replies.Settings = dataclasses.field(default_factory=fish_replies.Settings)
    findings: fish_findings.Settings | None = None
    cards: fish_cards.Settings | None = None
    issues: fish_issues.Settings | None = None
    pages: fish_pages.Settings | None = None
    looks: fish_looks.Settings | None = None
    jobs: bool = False
    job_owners: Mapping[str, str] = dataclasses.field(default_factory=dict)  # repository: tab
    member_jobs: fish_jobs.Settings | None = None
    review: fish_review.Settings | None = None


def _resolve_tz(offset_hours: float | None) -> datetime.tzinfo:
    if offset_hours is None:
        return datetime.datetime.now().astimezone().tzinfo or datetime.timezone.utc
    return datetime.timezone(datetime.timedelta(hours=offset_hours))


def load_config(config_path: Path | None = None, env: Mapping[str, str] | None = None) -> Config:
    e = os.environ if env is None else env
    path = config_path or Path(e.get("FISH_SAY_CONFIG") or DEFAULT_CONFIG_PATH).expanduser()
    raw: dict = {}
    if path.is_file():
        with path.open("rb") as f:
            raw = tomllib.load(f)

    matrix_cfg = raw.get("matrix", {}) if isinstance(raw.get("matrix"), dict) else {}
    guard_cfg = raw.get("guardrails", {}) if isinstance(raw.get("guardrails"), dict) else {}
    emoji_cfg = raw.get("model_emoji", {}) if isinstance(raw.get("model_emoji"), dict) else {}

    homeserver = (e.get("FISH_SAY_HOMESERVER") or matrix_cfg.get("homeserver") or "").strip().rstrip("/")
    parsed = urllib.parse.urlsplit(homeserver) if homeserver else None
    default_server = (parsed.hostname or "") if parsed else ""
    if default_server.startswith("matrix."):
        default_server = default_server[len("matrix.") :]
    server_name = (e.get("FISH_SAY_SERVER_NAME") or matrix_cfg.get("server_name") or default_server).strip()

    token = (e.get("FISH_SAY_TOKEN") or matrix_cfg.get("token") or "").strip()
    token_file_raw = e.get("FISH_SAY_TOKEN_FILE") or matrix_cfg.get("token_file")
    token_file = Path(token_file_raw).expanduser() if token_file_raw else None

    bot_user_id = (e.get("FISH_SAY_BOT_USER_ID") or matrix_cfg.get("bot_user_id") or "").strip()
    user_agent = str(matrix_cfg.get("user_agent") or DEFAULT_USER_AGENT)
    max_length = int(guard_cfg.get("max_length", DEFAULT_MAX_LENGTH))
    tz_offset = matrix_cfg.get("timezone_offset_hours")
    tz = _resolve_tz(float(tz_offset) if tz_offset is not None else None)

    excl_pat_raw = e.get("FISH_SAY_EXCLUDE_PATTERN") or guard_cfg.get("exclude_text_pattern") or ""
    excl_pat = re.compile(excl_pat_raw, re.IGNORECASE) if excl_pat_raw else None
    excl_dirs_raw = guard_cfg.get("exclude_dir_prefixes") or []
    excl_dirs = tuple(str(x) for x in excl_dirs_raw if x)
    excl_reason = str(guard_cfg.get("exclude_reason") or "excluded by local configuration")

    forbidden_terms_list: list[tuple[re.Pattern[str], str]] = []
    if isinstance(guard_cfg.get("forbidden_terms"), dict):
        for pat_raw, repl in guard_cfg["forbidden_terms"].items():
            if pat_raw:
                forbidden_terms_list.append((re.compile(str(pat_raw), re.IGNORECASE), str(repl)))
    forbidden_terms = tuple(forbidden_terms_list)

    single_lang = frozenset(
        str(x).strip().lstrip("#").casefold()
        for x in guard_cfg.get("single_lang_aliases", ("zh", "ja", "ko", "vi", "en"))
    )

    merged_emojis = dict(MODEL_EMOJIS)
    if isinstance(emoji_cfg.get("map"), dict):
        for k, v in emoji_cfg["map"].items():
            merged_emojis[str(k).casefold()] = str(v)

    return Config(
        homeserver=homeserver,
        server_name=server_name,
        token=token,
        token_file=token_file,
        bot_user_id=bot_user_id,
        user_agent=user_agent,
        max_length=max_length,
        tz=tz,
        reject_cantonese=bool(guard_cfg.get("reject_cantonese", False)),
        reject_vote_counting=bool(guard_cfg.get("reject_vote_counting", False)),
        reject_taiwan_wording=bool(guard_cfg.get("reject_taiwan_wording", False)),
        require_multilingual_announcements=bool(guard_cfg.get("require_multilingual_announcements", False)),
        single_lang_aliases=single_lang,
        enforce_chinese_reply_courtesy=bool(guard_cfg.get("enforce_chinese_reply_courtesy", False)),
        check_member_asks=bool(guard_cfg.get("check_member_asks", False)),
        crop_place_hint=str(guard_cfg.get("crop_place_hint") or "").strip(),
        exclude_text_pattern=excl_pat,
        exclude_dir_prefixes=excl_dirs,
        exclude_reason=excl_reason,
        forbidden_terms=forbidden_terms,
        model_emoji_enabled=bool(emoji_cfg.get("enabled", True)),
        model_emojis=merged_emojis,
        replies=fish_replies.Settings.load(raw["replies"] if isinstance(raw.get("replies"), dict) else {}),
        findings=fish_findings.Settings.load(raw["findings"], merged_emojis.values()) if isinstance(raw.get("findings"), dict) else None,
        cards=fish_cards.Settings.load(raw.get("cards")),
        issues=fish_issues.Settings.load(raw.get("issues")),
        pages=fish_pages.Settings.load(raw.get("pages")),
        looks=fish_looks.Settings.load(raw.get("looks")),
        jobs=raw.get("jobs", {}).get("enabled") is True,
        job_owners={str(repo): str(tab) for repo, tab in ((raw.get("findings") or {}).get("owners") or {}).items()},
        member_jobs=fish_jobs.Settings.load(raw.get("member_jobs")),
        review=fish_review.Settings.load(raw.get("review")),
    )


def classify_model(raw: str | None, known_models: Mapping[str, str] | None = None) -> str | None:
    """Map a model slug, binary name, or API URL to a canonical model family key."""
    if not raw:
        return None
    s = raw.strip()
    if not s:
        return None
    if s.casefold() in ("none", "off", "false", "0"):
        return None
    table = MODEL_EMOJIS if known_models is None else known_models
    if s.casefold() in table:
        return s.casefold()
    for key, pat in _MODEL_PATTERNS:
        if pat.search(s):
            return key
    return None


def _extract_cmdline_model(argv: list[str]) -> str | None:
    for i, tok in enumerate(argv[1:], start=1):
        if tok in ("--model", "-m") and i + 1 < len(argv):
            return argv[i + 1]
        if tok.startswith("--model="):
            return tok.split("=", 1)[1]
    return None


def _read_ancestor_cmdlines(max_depth: int = 16) -> list[list[str]]:
    """Walk /proc/<pid> upwards from parent PID and return argv lists until a session boundary."""
    result: list[list[str]] = []
    pid = os.getppid()
    seen: set[int] = set()
    for _ in range(max_depth):
        if pid <= 1 or pid in seen:
            break
        seen.add(pid)
        proc = Path(f"/proc/{pid}")
        try:
            stat = (proc / "stat").read_text(encoding="utf-8", errors="replace")
            rparen = stat.rfind(")")
            if rparen == -1:
                break
            fields = stat[rparen + 2 :].split()
            ppid = int(fields[1]) if len(fields) > 1 else 0
            raw_cmd = (proc / "cmdline").read_bytes()
        except OSError:
            break
        argv = [part.decode("utf-8", errors="replace") for part in raw_cmd.split(b"\x00") if part]
        if argv:
            base = Path(argv[0]).name.casefold()
            if base in _BOUNDARY_BINARIES:
                break
            result.append(argv)
        pid = ppid
    return result


def _detect_from_antigravity_transcript(
    env: Mapping[str, str], known_models: Mapping[str, str] | None = None
) -> str | None:
    conv_id = (env.get("ANTIGRAVITY_CONVERSATION_ID") or "").strip()
    if not conv_id:
        return None
    app_dir_raw = env.get("ANTIGRAVITY_APP_DATA_DIR")
    base_dir = Path(app_dir_raw).expanduser() if app_dir_raw else (Path.home() / ".gemini" / "antigravity-cli")
    transcript = base_dir / "brain" / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    if not transcript.is_file():
        return None
    try:
        size = transcript.stat().st_size
        with transcript.open("rb") as f:
            if size > 65536:
                f.seek(size - 65536)
            tail = f.read().decode("utf-8", errors="replace")
    except OSError:
        return None
    for line in reversed(tail.splitlines()):
        m = _TRANSCRIPT_MODEL_RE.search(line)
        if m:
            fam = classify_model(m.group(1), known_models)
            if fam:
                return fam
    return None


def _detect_from_claude_env(env: Mapping[str, str], known_models: Mapping[str, str] | None = None) -> str | None:
    for var in (
        "CLAUDE_CODE_SUBAGENT_MODEL",
        "ANTHROPIC_MODEL",
        "ANTHROPIC_DEFAULT_OPUS_MODEL",
        "ANTHROPIC_DEFAULT_SONNET_MODEL",
    ):
        m = classify_model(env.get(var), known_models)
        if m:
            return m
    base_url = env.get("ANTHROPIC_BASE_URL", "")
    if (
        base_url
        and "api.anthropic.com" not in base_url
        and "127.0.0.1" not in base_url
        and "openrouter.ai" not in base_url
    ):
        m = classify_model(base_url, known_models)
        if m:
            return m
    return None


def detect_model(
    explicit: str | None = None,
    env: Mapping[str, str] | None = None,
    ancestors: list[list[str]] | None = None,
    known_models: Mapping[str, str] | None = None,
) -> str | None:
    """Detect which LLM/harness is invoking fish-say."""
    if explicit is not None:
        if explicit.strip().casefold() in ("none", "off", "false", "0", ""):
            return None
        return classify_model(explicit, known_models)

    e = os.environ if env is None else env
    override = e.get("FISH_SAY_MODEL")
    if override is not None:
        if override.strip().casefold() in ("none", "off", "false", "0", ""):
            return None
        return classify_model(override, known_models)

    chain = _read_ancestor_cmdlines() if ancestors is None else ancestors
    for argv in chain:
        if not argv:
            continue
        base = Path(argv[0]).name.casefold()
        if base in ("node", "bun", "python", "python3") and len(argv) > 1:
            alt = Path(argv[1]).name.casefold()
            if alt in _AGENT_BINARIES:
                base = alt
        if base not in _AGENT_BINARIES:
            continue
        cli_model = _extract_cmdline_model(argv)
        if cli_model:
            m = classify_model(cli_model, known_models)
            if m:
                return m
        if base == "claude":
            return _detect_from_claude_env(e, known_models) or "claude"
        if base == "codex":
            return classify_model(e.get("CODEX_MODEL") or e.get("OPENAI_MODEL"), known_models) or "gpt"
        if base in ("agy", "antigravity", "gemini"):
            return (
                classify_model(e.get("GEMINI_MODEL"), known_models)
                or _detect_from_antigravity_transcript(e, known_models)
                or "gemini"
            )
        if base == "reasonix":
            return classify_model(e.get("REASONIX_MODEL"), known_models) or "deepseek"
        if base == "grok":
            return classify_model(e.get("GROK_MODEL"), known_models) or "grok"
        default_family = _AGENT_BINARIES[base]
        if default_family:
            return default_family

    m = _detect_from_claude_env(e, known_models)
    if m:
        return m
    for var in ("GEMINI_MODEL", "CODEX_MODEL", "OPENAI_MODEL", "REASONIX_MODEL", "GROK_MODEL"):
        m = classify_model(e.get(var), known_models)
        if m:
            return m
    if e.get("ANTIGRAVITY_AGENT") or e.get("ANTIGRAVITY_CONVERSATION_ID") or e.get("GEMINI_CLI"):
        return _detect_from_antigravity_transcript(e, known_models) or "gemini"
    if e.get("CODEX_THREAD_ID") or e.get("CODEX_SANDBOX") or e.get("CODEX_CI"):
        return "gpt"
    if e.get("REASONIX_SESSION_ID"):
        return "deepseek"
    if e.get("CLAUDECODE") or e.get("CLAUDE_CODE_ENTRYPOINT") or e.get("CLAUDE_CODE_SESSION_ID"):
        return "claude"
    return None


def apply_model_emoji(
    body: str,
    emoji: str | None,
    known_emojis: Iterable[str] | None = None,
) -> str:
    """Ensure a single clean model emoji at the end of a non-empty message body.

    Strips any trailing persona whale (🐳) or conflicting/duplicate model emoji before
    appending ``emoji`` so outgoing posts never stack icons like ``🐳 ✨``.
    """
    if not body or not emoji:
        return body
    trailing_icons = {_PERSONA_WHALE, emoji}
    trailing_icons.update(e for e in (MODEL_EMOJIS.values() if known_emojis is None else known_emojis) if e)
    # Longest first so variation-selector sequences like "✴️" match before bare prefixes.
    ordered = sorted(trailing_icons, key=len, reverse=True)
    stripped = body.rstrip()
    changed = True
    while changed and stripped:
        changed = False
        for icon in ordered:
            if stripped.endswith(icon):
                stripped = stripped[: -len(icon)].rstrip()
                changed = True
                break
    return f"{stripped} {emoji}" if stripped else emoji


def find_repeated_persona_emoji(text: str) -> int:
    """Return count of 🐳 persona emojis when repeated (>1) in a single message, else 0."""
    cleaned = _URL_RE.sub(" ", text)
    cleaned = _QUOTED_CHAR_RE.sub(" ", cleaned)
    count = cleaned.count(_PERSONA_WHALE)
    return count if count > 1 else 0


def find_forbidden_terms(
    text: str, rules: Iterable[tuple[re.Pattern[str], str]]
) -> list[tuple[str, str]]:
    """Return deduplicated (matched_text, canonical_replacement) pairs for configured forbidden terms."""
    cleaned = _URL_RE.sub(" ", text)
    hits: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for pat, replacement in rules:
        for m in pat.finditer(cleaned):
            pair = (m.group(0), replacement)
            if pair not in seen:
                seen.add(pair)
                hits.append(pair)
    return hits


# Words for whoever runs a site. The user is never called by one of them, only 殿下.
_RUNNER_RE = re.compile(
    r"站主(?![页頁题題體体流机機办辦动動编編力营營张張]|要(?!求|確|确|先|決|决|點|点|看|同意|說|说|親|亲))"
    r"|(?<![車车驛驿])站[长長](?![达達][\d一二三四五六七八九十百千數数兩两]|期(?![望待]))|(?<!出)版主|群主|[運运][營営营]者|管理者|管理[员員]"
    r"|[网網]站的?(?:主人|管理者|所有者|擁有者|拥有者)|管理(?:這個|这个)?[网網]站的人|管理人(?![员員才手數数群口物格力均次工類类文])"
    r"|サイトの?(?:ぬし|オーナー|管理者|運営者|主(?!要|な|力|題|体|たる|に(?![伝聞確言お相渡報頼任])))|サイトを運営(?:している|する)(?:人|方)|オーナー|ウェブマスター"
    r"|운영자|운영진|관리자|웹\s?마스터|주인장|(?:사이트|홈페이지)(?:의)?\s*(?:주인|소유자)|사이트를 운영하는 (?:사람|분)"
    r"|(?<!\w)(?:chủ (?:trang|site|web|sở hữu)|quản trị viên|(?:người )?(?:điều hành|quản lý|quản trị) (?:trang|site|web))"
    r"|(?<![\w-])(?:(?:web|site)[ -]?master|(?:web)?site[ -]admin(?:istrator)?|(?:web)?(?:site|page|repo|repository|project)(?:['’]s)?[ -]owner"
    r"|owners? of (?:the|this|these|your) (?:web)?(?:site|page|repo|repositorie|repository|project)s?|the (?:site['’]s )?owner(?! of\b)"
    r"|(?:person|people) who runs? (?:the|this|these) (?:web)?sites?)s?(?!\w)",
    re.IGNORECASE,
)
# A link ends before the text around it, which often follows without a space.
_LINK_RE = re.compile(r"https?://[^\s\"'“”‘’「」『』<>\u3000-\u9fff\uac00-\ud7af\uff00-\uffef]+")
# What somebody else said: in quotation marks, or a quoted line.
_SAID_RE = re.compile(r"「[^「」]*」|『[^『』]*』|“[^“”]*”|‘[^‘’]*’|\"[^\"\n]*\"|(?<!\w)'[^\n]*?'(?!\w)|^[ \t]*>.*$", re.MULTILINE)
RUNNER_HINT = "殿下 (Japanese 殿下, Korean 전하(殿下), English 殿下, Vietnamese 殿下 (Điện hạ))"


def find_runner_words(text: str) -> list[str]:
    """Words such as 站主 outside links and quotations, each once."""
    cleaned, before = _LINK_RE.sub(" ", text), ""
    while cleaned != before:  # a quotation may hold another
        cleaned, before = _SAID_RE.sub(" ", cleaned), cleaned
    return list(dict.fromkeys(match[0] for match in _RUNNER_RE.finditer(cleaned)))


def find_excluded_project(text: str, cfg: Config, cwd: Path | None = None) -> str | None:
    """Reject messages matching locally configured project exclusions."""
    if cfg.exclude_text_pattern:
        m = cfg.exclude_text_pattern.search(text)
        if m:
            return f"message references excluded project ({m.group(0)!r})"
    if cfg.exclude_dir_prefixes:
        cur = (cwd or Path.cwd()).resolve()
        home = str(Path.home())
        display = str(cur).replace(home, "~", 1) if str(cur).startswith(home) else str(cur)
        for part in cur.parts:
            for prefix in cfg.exclude_dir_prefixes:
                if part == prefix or part.startswith(f"{prefix}-"):
                    return f"working directory is inside excluded project ({display})"
    return None


def missing_announcement_languages(text: str) -> list[str]:
    """Check that a unidirectional non-language-room report includes Chinese, English, Japanese,
    and Korean."""
    cleaned = _URL_RE.sub(" ", text)
    missing: list[str] = []
    if not _HAN_RE.search(cleaned):
        missing.append("Chinese")
    if not _LATIN_WORD_RE.search(cleaned):
        missing.append("English")
    if not _KANA_RE.search(cleaned):
        missing.append("Japanese")
    if not _HANGUL_RE.search(cleaned):
        missing.append("Korean")
    return missing


_YUXI_RE = re.compile(r"(?P<prefix>[\u4e00-\u9fff]{0,4})(?P<term>語系|语系)")
_YUXI_FAMILY_PREFIX_RE = re.compile(
    r"(?:漢藏|汉藏|印歐|印欧|南島|南岛|阿爾泰|阿尔泰|烏拉爾|乌拉尔|亞非|亚非|"
    r"壯侗|壮侗|侗台|侗臺|苗瑤|苗瑶|南亞|南亚|高加索|達羅毗荼|达罗毗荼|"
    r"尼日爾|尼日尔|剛果|刚果|閃含|闪含|通古斯|突厥|蒙古|日琉|朝鮮|朝鲜|"
    r"同一|同|不同|親屬|亲属|跨|孤立)$"
)


def find_cantonese(text: str) -> list[str]:
    """Return deduplicated Cantonese tokens found outside URLs and single-character quotes."""
    cleaned = _URL_RE.sub(" ", text)
    cleaned = _QUOTED_CHAR_RE.sub(" ", cleaned)
    return list(dict.fromkeys(_CANTONESE_RE.findall(cleaned)))


# Words of Taiwan with the word of the mainland. The lookarounds keep out other words that share the characters, such as
# 聯網|路徑, 干預|設計, 仲介|面臨 and 攝影|片段, a police 專案組, and departments named 資訊科學 and the like.
_TAIWAN_WORDS = tuple(
    (re.compile(pattern), instead)
    for pattern, instead in (
        (r"[專专]案(?![組组](?![件成織织合]))", "項目 / 計劃"),
        (r"支援(?!引(?![用擎導导]))", "支持"),
        (r"[軟软][體体](?![動动])", "軟件"),
        (r"[網网]路(?![徑径]|由(?:器|表|[協协設设])|[線线][圖图])", "網絡"),
        (r"[資资][訊讯](?!科[學学]|工程|管理(?:系|[學学]院|局)|[學学][院系]|所|系|中心|[處处局])", "信息"),
        (r"(?<!干)[預预][設设]", "默認"),
        (r"(?<![攝摄電电合投書书])影片(?!段)", "視頻"),
        (r"[連连][結结](?![構构果束尾])", "鏈接"),
        (r"(?<![仲媒簡简])介面(?![臨临向對对])", "界面"),
        (r"伺服器", "服務器"),
        (r"[螢萤]幕", "屏幕"),
    )
)
# Everyday words in Japanese and mixed-script Korean too, where a heading can be all Han.
_SHARED_WORD_RE = re.compile(r"支援|連結")
# A link whose path or query goes on in Han, as /wiki/專案 does.
_HAN_LINK_RE = re.compile(_LINK_RE.pattern + r"(?:(?<=[/=_:-])[\u3400-\u9fff]+[^\s\"'“”‘’「」『』<>\u3000-\u9fff\uac00-\ud7af\uff00-\uffef]*)*")
_TITLE_RE = re.compile(r"《[^《》]*》|〈[^〈〉]*〉|(?<![A-Za-z])'[^'\n]*'(?![A-Za-z])|\"(?:[^\"\n]|\n(?!\n))*\"")
# Characters that neither Japanese nor mixed-script Korean writes today.
_CHINESE_ONLY_RE = re.compile(r"[這这們们嗎吗您將與并为从已]")
_FOREIGN_LETTER_RE = re.compile(r"[\u3041-\u3096\u30a1-\u30fa\u30fc\uac00-\ud7af]")
_PROSE_RE = re.compile(r"[，。；！？,;]|[：:](?!\s*[】\]]?\s*$)")


def _without_shared_words(text: str) -> str:
    """Take the shared words out of the lines in Japanese and Korean and out of a heading above such a line."""
    kept: list[str] = []
    below_is_foreign = False
    for line in reversed(text.split("\n")):
        if not line.strip():
            continue
        letters, marked = len(_FOREIGN_LETTER_RE.findall(line)), _CHINESE_ONLY_RE.search(line)
        # A Chinese sentence may name a word in kana or hangul.
        foreign = letters and not (marked and letters * 2 <= len(_HAN_RE.findall(line)))
        below_is_foreign = bool(foreign or (below_is_foreign and not marked and not _PROSE_RE.search(line)))
        kept.append(_SHARED_WORD_RE.sub(" ", line) if below_is_foreign else line)
    return "\n".join(reversed(kept))


def find_taiwan_wording(text: str) -> list[tuple[str, str]]:
    """Words of Taiwan in the Chinese of a post, each with the word to use, outside links, quotations and titles."""
    cleaned = _HAN_LINK_RE.sub(" ", text)
    for _ in range(8):  # a quotation may hold another
        before, cleaned = cleaned, _TITLE_RE.sub(" ", _SAID_RE.sub(" ", cleaned))
        if cleaned == before:
            break
    cleaned = _without_shared_words(cleaned)
    return list(dict.fromkeys((match[0], instead) for pattern, instead in _TAIWAN_WORDS for match in pattern.finditer(cleaned)))


def refuse_taiwan_wording(text: str, cfg: Config, way_out: str = "") -> None:
    hits = find_taiwan_wording(text) if cfg.reject_taiwan_wording else []
    if hits:
        sys.exit(
            f"refusing Taiwan wording ({'; '.join(f'{found} -> {instead}' for found, instead in hits)}): Chinese posts use the "
            f"words of the mainland, in Traditional too. Put a name or a member's own words in quotation marks or 《》{way_out}"
        )


# An opinion counted aloud. What a question itself says of its votes is another matter: that is not about what somebody said.
_COUNTED_RE = re.compile(
    r"[記记算計计加添](?:[作做為为成上下入了您你妳的這这該该此]|進|进){0,3}(?:[一1１]\s?[張张]?\s?(?:贊成|赞成|反對|反对|同意|支持)?|(?:贊成|赞成|反對|反对|同意|支持))票"
    r"|[您你妳][的這这]{0,2}[一1１]\s?票(?:已經|已经|已|也)?(?:收到|[記记算計计])"
    r"|[1１一]\s?票(?:として|と(?:して)?(?:数え|記録|カウント)|を?(?:入れ|記録|カウント|追加|いただき))"
    r"|(?:한|1|一)\s?[표票](?:로|를|을)?\s?(?:記錄|計算|追加|기록|계산|집계|셈|세|추가|반영)"
    r"|\b(?:count(?:s|ed|ing)?|not(?:e|es|ed|ing)|record(?:s|ed|ing)?|log(?:s|ged|ging)?|register(?:s|ed|ing)?)\b[^.!?,;\n]{0,40}\bas (?:a|an|one|1|your) (?:\w+ )?vote\b"
    r"|\b(?:counted|noted|recorded|logged|registered) your (?:\w+ )?vote\b|\byour (?:\w+ )?vote (?:is|was|has been) (?:counted|noted|recorded|logged|registered)\b"
    r"|\b(?:ghi|tính|đếm)\b[^.!?\n]{0,15}\b(?:một|1) phiếu", re.IGNORECASE)
_CLAUSE_RE = re.compile(r"[，,。.!！?？;；、\n]+")
# What stands before the counting and takes it back, or makes it a rule for everybody.
_NOT_COUNTED_RE = re.compile(r"(?:不(?![同錯错])|沒(?!問)|没(?!问)|[別别未勿每]|\bnot\b|n['’]t\b|\bnever\b|\bno longer\b|\beach\b|\bevery\b|không|đừng|chưa|mỗi|各自|一人|1人|한\s?사람|마다)"
                             r"(?:(?!\bbut\b|但|而是).)*$", re.IGNORECASE)
# In Japanese and Korean the verb is taken back after it.
_NOT_AFTER_RE = re.compile(r"^.{0,8}?(?:ません|ない|ず(?:に|、|$)|지\s?(?:않|마|못)|안\s)")


def find_counted_opinion(text: str) -> list[str]:
    """Words that tell a member their opinion was taken down as a vote, outside quotations."""
    for _ in range(8):  # a quotation may hold another
        before, text = text, _SAID_RE.sub(" ", text)
        if text == before:
            break
    return list(dict.fromkeys(
        match[0] for clause in _CLAUSE_RE.split(text) for match in _COUNTED_RE.finditer(clause)
        if not _NOT_COUNTED_RE.search(clause[:match.start()]) and not _NOT_AFTER_RE.search(clause[match.end():])))


def find_locale_yuxi(text: str) -> list[str]:
    """Return deduplicated uses of 語系/语系 that do not name a linguistic language family."""
    cleaned = _URL_RE.sub(" ", text)
    cleaned = _QUOTED_CHAR_RE.sub(" ", cleaned)
    hits: list[str] = []
    for m in _YUXI_RE.finditer(cleaned):
        if _YUXI_FAMILY_PREFIX_RE.search(m.group("prefix")):
            continue
        hits.append(m.group(0))
    return list(dict.fromkeys(hits))


_GLYPHOTHECA_NAME_RE = re.compile(r"集字[淵渊][藪薮]|Glyphotheca", re.IGNORECASE)
_GLYPHOTHECA_DIRECT_SITE_RE = re.compile(
    r"(?:集字[淵渊][藪薮]|Glyphotheca)\s*(?:"
    r"\]?\s*[（(]\s*(?:https?://)?han\.mkpo\.li(?![.a-zA-Z0-9_-])"
    r"|(?:的|の|의)?\s*(?:訓讀頁|训读页|訓読ページ|韻書頁|韵书页|二重[語语形]|避[諱讳]字表?|清化[觀观観][風风]|"
    r"度量衡頁|方言字頁|喃字頁|[釋释釈]文頁|IVD|[異异][體体]字序列|站|網[站页頁]|主[頁页]|專[頁页]|[頁页]面|ページ)"
    r"|\s+(?:website|site)\b"
    r")",
    re.IGNORECASE,
)
_GLYPHOTHECA_HAN_INPUT_SIGNAL_RE = re.compile(
    r"han\.mkpo\.li(?![.a-zA-Z0-9_-])|\bhan[- ]?input\b|漢字苑|汉字苑|字苑[網网]?|漢字檢索|汉字检索|漢字検索|"
    r"訓讀頁|训读页|訓読ページ|朝鮮韻書|朝鲜韵书|清化[觀观観][風风]|避[諱讳]字表?|二重[語语形]|"
    r"/(?:hun|kr-rhymes|shiwen|doublets|thanh-hoa|taboo|variation|units|nom)\b",
    re.IGNORECASE,
)
_GLYPHOTHECA_DISAMBIG_RE = re.compile(
    r"(?:(?:不是|並非|并非|僅為|仅为|只是|只[作是]為)[^。！？!?\n]{0,16}(?:網[站页頁]|站名|工具|han\.mkpo\.li|han[- ]?input|漢字苑|汉字苑|字苑|漢字檢索|汉字检索|大?群|社群|社區|社区|空間|空间))"
    r"|(?:(?:勿|不要|別|别|切勿)[將把稱称呼]?[^。！？!?\n]{0,20}(?:稱|称|叫|作|當|当|集字[淵渊][藪薮]|Glyphotheca))"
    r"|(?:\b(?:never|do not|don't|not)\b[^.!?\n]{0,30}(?:call|name|refer|han\.mkpo\.li|han[- ]?input|glyphotheca))"
    r"|(?:(?:集字[淵渊][藪薮]|Glyphotheca)[^。！？!?\n]{0,24}(?:是|為|为|僅為|仅为|は|는|\bis\b)[^。！？!?\n]{0,24}"
    r"(?:大?群|社群|社區|社区|空間|空间|コミュニティ|커뮤니티|\b(?:community|space|group)\b))",
    re.IGNORECASE,
)
_GLYPHOTHECA_GROUP_ONLY_RE = re.compile(
    r"(?:集字[淵渊][藪薮]|Glyphotheca)[^。！？!?\n]{0,16}(?:大?群|社群|社區|社区|空間|空间|コミュニティ|커뮤니티|\b(?:community|space|group)\b)",
    re.IGNORECASE,
)


def find_glyphotheca_site_misuse(text: str) -> list[str]:
    """Flag calling han.mkpo.li (or its pages) 集字淵藪/Glyphotheca instead of 漢字苑 / Han Input."""
    if not text or not _GLYPHOTHECA_NAME_RE.search(text):
        return []
    hits: list[str] = []
    for sentence in re.split(r"[\n。！？!?]+|\.(?=\s|$)", text):
        if not sentence or not _GLYPHOTHECA_NAME_RE.search(sentence):
            continue
        if _GLYPHOTHECA_DISAMBIG_RE.search(sentence):
            continue
        direct = [m.group(0) for m in _GLYPHOTHECA_DIRECT_SITE_RE.finditer(sentence)]
        if direct:
            hits.extend(direct)
        elif _GLYPHOTHECA_HAN_INPUT_SIGNAL_RE.search(sentence) and not _GLYPHOTHECA_GROUP_ONLY_RE.search(sentence):
            m = _GLYPHOTHECA_NAME_RE.search(sentence)
            if m:
                hits.append(m.group(0))
    return list(dict.fromkeys(hits))


def check_chinese_reply_courtesy(text: str, target_names: list[str]) -> list[str]:
    """Require @ mention, an honorific instead of bare name, and 您 instead of 你/妳 in Chinese replies."""
    cleaned = _URL_RE.sub(" ", text)
    cleaned = _QUOTED_CHAR_RE.sub(" ", cleaned)
    if not _HAN_RE.search(cleaned) or _KANA_RE.search(cleaned) or _HANGUL_RE.search(cleaned):
        return []
    issues: list[str] = []
    usable_names = [n.strip() for n in target_names if n and n.strip() and not n.startswith("@")]
    if usable_names and "@" not in cleaned:
        issues.append(f"missing @ mention (address as @{usable_names[0]}老師 / @{usable_names[0]}老师)")
    for name in usable_names:
        pat = re.compile(re.escape(name))
        for m in pat.finditer(cleaned):
            after = cleaned[m.end() :]
            if not _ZH_HONORIFIC_SUFFIX_RE.match(after):
                issues.append(f"bare name {name!r} without honorific (use @{name}老師 or @{name}老师)")
                break
    if _ZH_INFORMAL_YOU_RE.search(cleaned):
        issues.append("informal 你/妳 (use 您)")
    return issues


# A post that hands work to chat members, says it cannot be done, or asks them something.
_HANDOVER_RE = re.compile(
    r"(?:請|请|麻煩|麻烦|有勞|有劳|拜託|拜托|哪位)[^。！？!?\n]{0,16}(?:登入|登錄|登录|手動|手动)"
    r"|ログイン[^。！？!?\n]{0,24}(?:ください|お願い|いただけ)"
    r"|(?:どなたか|手動で)[^。！？!?\n]{0,30}(?:ください|お願い|いただけ)"
    r"|(?:로그인|수동|手動)[^.!?\n]{0,25}(?:주세요|부탁|주시)"
    r"|\b(?:please|(?:could|can|would) (?:you|someone|somebody|anyone|a \w+|any \w+))\b[^.!?\n]{0,80}"
    r"\b(?:log(?:ging)? ?in|sign(?:ing)? ?in|by hand|manually|clear the flag)\b",
    re.IGNORECASE,
)
# Signing in to use a feature, or once more after an update, is no work handed over.
_SIGN_IN_AGAIN_RE = re.compile(
    r"(?:重新|再次|再度)(?:登入|登錄|登录)|(?:登入|登錄|登录)(?:後|后|以後|以后)?(?:即可|就能|就可以|便可)"
    r"|(?:再度|もう一度)ログイン|다시 ?로그인|\b(?:log|sign) ?in (?:again|to (?:see|view|read|use|try))\b",
    re.IGNORECASE,
)
_CANNOT_RE = re.compile(
    r"(?:我們|我们|我|本鯨|本鲸|程式|程序|工具(?![欄栏列條条])|目前|暫時|暂时)[^。！？!?\n]{0,12}"
    r"(?:[改加動动刪删寫写存讀读打看辦办做]不(?:了|到|開|开|進|进|動|动)|無法|无法|沒辦法|没办法)(?![^。！？!?\n]{0,16}的?(?:問題|问题|錯誤|错误))"
    r"|(?:こちら|私たち|現在)[^。！？!?\n]{0,24}(?:できません|開けません)"
    r"|(?:저희|現在|현재)[^.!?\n]{0,24}(?:할 수 없|못 ?합니다)"
    r"|\b(?:we|I|the publisher|the tool) (?:can(?:'|’)?t|cannot|could(?:n(?:'|’)?t| not)|(?:are|am|is|was|were) unable|ha(?:ve|s) no way)\b"
    r"|\bit (?:cannot|can(?:'|’)?t) be (?:done|fixed|changed|opened)\b",
    re.IGNORECASE,
)
_QUESTION_RE = re.compile(
    r"[嗎吗呢][？?]|(?<![「『（(\"'\s])(?:？(?![」』）)\"']|ヘルプ|アイコン|マーク)|\?(?=\s|$))|(?:でしょう|です|ます)か[。\s]"
    r"|(?:對不對|对不对|是不是|好不好|可不可以)[：:。\s]*$"
    r"|(?:請|请)(?:您|各位|大家|老師|老师)?[^。！？!?\n]{0,6}(?:核對|核对|確認一下|确认一下|看看|認一|认一)",
)
_CROP_WORD_RE = re.compile(
    r"標字|标字|字頭|字头|切圖|切图|裁切|切框|切字|紅框|红框|書影|书影|切り抜き|\bcrops?\b", re.IGNORECASE
)
_ITEM_RE = re.compile(
    r"(?m)^[ \t・•*\-]*(?:(?:[A-Z]|\d{1,4}|[①-⑳])[ \t]*(?:[.．、:：)）]|號|号)|[（(](?:[A-Z]|\d{1,3})[)）]|[①-⑳])"
    r"|(?m:^[ \t]*[・•*\-][ \t]*\d{1,4}[ \t]*$)"
)
_COUNT = r"[\d〇零一二三四五六七八九十百千]+"
_PLACE_PARTS = (
    ("book", re.compile(r"[《『“][^》』”\n]+[》』”]|[\u3400-\u9fff]{2,}(?<![這这那哪本每各該该整一])[卷冊册]")),
    ("卷", re.compile(rf"[卷冊册]\s*(?:{_COUNT}|[上中下首末])|{_COUNT}\s*[卷冊册]|不分卷|\b(?:juan|vol(?:ume)?)\b\.?\s*\w", re.IGNORECASE)),
    ("page", re.compile(rf"{_COUNT}\s*[頁页葉叶]|[頁页葉叶]\s*\d|\b(?:pages?|pp?\.|folio|f\.)\s*\d", re.IGNORECASE)),
    # A crop's id finds the character as well as its line does.
    ("line", re.compile(rf"第\s*{_COUNT}\s*[行列]|\d\s*行|\b(?:line|column)\s*\d|\b(?!img|dsc)[a-z]{{1,4}}\d{{4,}}\b", re.IGNORECASE)),
    ("link", re.compile(r"https?://")),
)


def find_member_asks(text: str) -> list[tuple[str, str]]:
    """Return (kind, matched text) for what a post asks of chat members or says cannot be done."""
    cleaned = _URL_RE.sub(" ", text)
    asked = _SIGN_IN_AGAIN_RE.sub(" ", cleaned)
    found = []
    for kind, pattern in (("handover", _HANDOVER_RE), ("cannot", _CANNOT_RE), ("question", _QUESTION_RE)):
        source = asked if kind == "handover" else cleaned
        match = pattern.search(source)
        if match:
            start = max(0, match.start() - 12) if kind == "question" else match.start()
            found.append((kind, " ".join(source[start : match.end()].split())))
    return found


def unlocated_crops(text: str) -> list[str]:
    """For a question about pictured crops, say which items lack a book, 卷, page, line or link.

    The book and its 卷 may stand once above a list. Page, line and link belong to each item."""
    if not _CROP_WORD_RE.search(_URL_RE.sub(" ", text)):
        return []
    starts = [m.start() for m in _ITEM_RE.finditer(text)]
    head = text[: starts[0]] if starts else ""
    ends = [*starts[1:], len(text)]
    items = [text[a:b] for a, b in zip(starts, ends, strict=True)] if starts else [text]
    out = []
    for item in items:
        missing = [
            name for name, pattern in _PLACE_PARTS
            if not pattern.search(item if name == "link" else _URL_RE.sub(" ", item)) and not (name in ("book", "卷") and pattern.search(head))
        ]
        if missing:
            label = item.strip()[:8].split("\n")[0] if starts else "the crop"
            out.append(f"{label}: {', '.join(missing)}")
    return out


class MatrixClient:
    def __init__(self, cfg: Config) -> None:
        if not cfg.homeserver:
            sys.exit(
                f"missing Matrix homeserver; set [matrix].homeserver in {DEFAULT_CONFIG_PATH} or FISH_SAY_HOMESERVER"
            )
        self.cfg = cfg
        self.token = self._read_token(cfg)
        parsed = urllib.parse.urlsplit(cfg.homeserver)
        self.host = parsed.hostname or ""
        self.use_tls = parsed.scheme == "https"
        self.port = parsed.port or (443 if self.use_tls else 80)
        self._tls = threading.local()
        self._ssl_ctx = ssl.create_default_context() if self.use_tls else None

    @staticmethod
    def _read_token(cfg: Config) -> str:
        if cfg.token:
            return cfg.token
        if cfg.token_file:
            if not cfg.token_file.is_file():
                sys.exit(f"missing token file: {cfg.token_file}")
            return cfg.token_file.read_text(encoding="utf-8").strip()
        sys.exit(
            f"missing Matrix access token; set [matrix].token_file in {DEFAULT_CONFIG_PATH} or FISH_SAY_TOKEN"
        )

    def _conn(self, timeout: float = 20.0) -> http.client.HTTPConnection:
        conn = getattr(self._tls, "conn", None)
        if conn is not None and conn.sock is not None:
            conn.timeout = timeout
            conn.sock.settimeout(timeout)
            return conn
        if self.use_tls:
            conn = http.client.HTTPSConnection(self.host, self.port, timeout=timeout, context=self._ssl_ctx)
        else:
            conn = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
        self._tls.conn = conn
        return conn

    def _reset_conn(self) -> None:
        conn = getattr(self._tls, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        self._tls.conn = None

    def request(
        self,
        method: str,
        path: str,
        *,
        data: bytes | None = None,
        content_type: str | None = None,
        timeout: float = 20.0,
    ) -> tuple[int, bytes]:
        headers = {"Authorization": f"Bearer {self.token}", "User-Agent": self.cfg.user_agent}
        if content_type is not None:
            headers["Content-Type"] = content_type
        for attempt in range(2):
            conn = self._conn(timeout)
            try:
                conn.request(method, path, body=data, headers=headers)
                resp = conn.getresponse()
                raw = resp.read()
                return resp.status, raw
            except (http.client.HTTPException, OSError):
                self._reset_conn()
                if attempt == 1:
                    raise
        raise AssertionError("unreachable")

    def api(self, method: str, path: str, body: dict | None = None, *, allow_error: bool = False) -> dict | None:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        status, raw = self.request(
            method,
            path,
            data=data,
            content_type="application/json" if data is not None else None,
        )
        if status >= 400:
            if allow_error:
                return None
            detail = raw.decode("utf-8", errors="replace")
            sys.exit(f"HTTP {status} {method} {path}: {detail}")
        return json.loads(raw.decode("utf-8"))

    def room_meta(self, rid: str) -> tuple[str, str, str]:
        rq = urllib.parse.quote(rid, safe="")
        name_res = self.api("GET", f"/_matrix/client/v3/rooms/{rq}/state/m.room.name", allow_error=True)
        alias_res = self.api("GET", f"/_matrix/client/v3/rooms/{rq}/state/m.room.canonical_alias", allow_error=True)
        name = (name_res or {}).get("name", "")
        alias = (alias_res or {}).get("alias", "")
        return (rid, alias, name)

    def list_rooms(self) -> list[tuple[str, str, str]]:
        rooms = (self.api("GET", "/_matrix/client/v3/joined_rooms") or {}).get("joined_rooms", [])
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            return list(pool.map(self.room_meta, rooms))

    def room_members(self, rid: str) -> dict[str, str]:
        rq = urllib.parse.quote(rid, safe="")
        members_res = self.api("GET", f"/_matrix/client/v3/rooms/{rq}/joined_members", allow_error=True)
        members = (members_res or {}).get("joined", {})
        return {uid: str(info.get("display_name") or uid) for uid, info in members.items()}

    def _resolve_alias(self, alias: str) -> str | None:
        aq = urllib.parse.quote(alias, safe="")
        res = self.api("GET", f"/_matrix/client/v3/directory/room/{aq}", allow_error=True)
        return res.get("room_id") if res else None

    def resolve_room(self, spec: str) -> str:
        if spec.startswith("!"):
            return spec
        if spec.startswith("#"):
            full = spec if ":" in spec else f"{spec}:{self.cfg.server_name}"
            rid = self._resolve_alias(full)
            if rid:
                return rid
            sys.exit(f"room alias not found: {full}")
        if self.cfg.server_name and re.fullmatch(r"[A-Za-z0-9._-]+", spec):
            rid = self._resolve_alias(f"#{spec.lower()}:{self.cfg.server_name}")
            if rid:
                return rid
        needle = spec.casefold()
        rows = self.list_rooms()
        exact = [
            row
            for row in rows
            if row[1].lstrip("#").split(":", 1)[0].casefold() == needle or row[2].casefold() == needle
        ]
        if len(exact) == 1:
            return exact[0][0]
        matches = [
            row
            for row in rows
            if needle in row[2].casefold() or needle in row[1].lstrip("#").split(":", 1)[0].casefold()
        ]
        if len(matches) == 1:
            return matches[0][0]
        if not matches:
            sys.exit(f"no joined room matching {spec!r}; run `fish-say rooms`")
        shown = "\n".join(f"  {rid}  {alias or '-'}  {name}" for rid, alias, name in matches)
        sys.exit(f"ambiguous room {spec!r}:\n{shown}")

    def is_single_lang_room(self, room_spec: str, rid: str) -> bool:
        low = room_spec.strip().lstrip("#").split(":", 1)[0].casefold()
        if low in self.cfg.single_lang_aliases:
            return True
        _, alias, _ = self.room_meta(rid)
        alias_local = alias.lstrip("#").split(":", 1)[0].casefold()
        return alias_local in self.cfg.single_lang_aliases

    def upload_media(self, path: Path) -> tuple[str, str, int, tuple[int, int] | None]:
        if not path.is_file():
            sys.exit(f"missing image: {path}")
        raw = path.read_bytes()
        mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        return self.upload(path.name, mime, raw), mime, len(raw), _image_size(raw)

    def upload(self, name: str, mime: str, raw: bytes) -> str:
        """Upload bytes under a name and return their mxc address."""
        q = urllib.parse.urlencode({"filename": name})
        status, resp_raw = self.request(
            "POST",
            f"/_matrix/media/v3/upload?{q}",
            data=raw,
            content_type=mime,
            timeout=30.0 + len(raw) / 200_000,
        )
        if status >= 400:
            detail = resp_raw.decode("utf-8", errors="replace")
            sys.exit(f"HTTP {status} POST media upload: {detail}")
        return json.loads(resp_raw.decode("utf-8"))["content_uri"]


def linked_mentions(body: str, user_ids: list[str], members: Mapping[str, str]) -> str | None:
    """Link visible @names to the same users allowed by m.mentions."""
    names = {uid: name.strip().removeprefix("@") for uid, name in members.items()}
    counts = Counter(names.values())
    targets = {uid: uid for uid in user_ids}
    for uid in user_ids:
        name = names.get(uid)
        if name and counts[name] == 1 and not re.fullmatch(r"[^\s:]+:\S+", name):
            targets["@" + name] = uid
    if not targets:
        return None

    # Consume longer room names whole, even when ambiguous or outside the recipient list.
    visible = {label for label in targets if label in body}
    if not visible:
        return None
    visible.update("@" + name for name in counts if name and "@" + name in body)
    labels = "|".join(re.escape(label) for label in sorted(visible, key=len, reverse=True))
    pattern = re.compile(r"(?i:https?)://\S+|(?<![\w@])(?P<name>" + labels + r")")
    parts = []
    linked = False
    start = 0
    for match in pattern.finditer(body):
        label = match.group()
        if match["name"]:
            uid = targets.get(label)
            if uid is None:
                continue
            tail = body[match.end():]
            if re.match(r"\w|:[\w\[]|[.-]\w", tail) and not _ZH_HONORIFIC_SUFFIX_RE.match(tail):
                continue
            href = "https://matrix.to/#/" + urllib.parse.quote(uid, safe="@:")
            linked = True
        else:
            # A pasted Matrix link must never become a second mention.
            try:
                host = urllib.parse.urlsplit(label).hostname
            except ValueError:
                continue
            if not host or host.rstrip(".") == "matrix.to":
                continue
            href = label
        parts.append(html.escape(body[start:match.start()]))
        parts.append(f'<a href="{html.escape(href)}">{html.escape(label)}</a>')
        start = match.end()
    if not linked:
        return None
    parts.append(html.escape(body[start:]))
    return "".join(parts).replace("\n", "<br>")


def _resolve_mention(spec: str, members: dict[str, str]) -> tuple[str, str]:
    s = spec.strip()
    if s.startswith("@") and ":" in s:
        return s, members.get(s, s)
    needle = s.lstrip("@").casefold()
    exact = [(uid, name) for uid, name in members.items() if name.casefold() == needle]
    if len(exact) == 1:
        return exact[0]
    partial = [(uid, name) for uid, name in members.items() if needle in name.casefold() or needle in uid.casefold()]
    if len(partial) == 1:
        return partial[0]
    if not partial:
        sys.exit(f"no room member matching --mention {spec!r}")
    shown = ", ".join(f"{name} ({uid})" for uid, name in partial[:6])
    sys.exit(f"ambiguous --mention {spec!r}: {shown}")


def parse_since(spec: str, tz: datetime.tzinfo) -> int:
    """Parse relative duration (30m, 6h, 2d) or local date/time into epoch milliseconds."""
    s = spec.strip()
    m = re.fullmatch(r"(\d+)\s*([smhdw])", s, re.IGNORECASE)
    if m:
        amount = int(m.group(1))
        unit = m.group(2).lower()
        seconds = amount * {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}[unit]
        dt = datetime.datetime.now(tz) - datetime.timedelta(seconds=seconds)
        return int(dt.timestamp() * 1000)
    now = datetime.datetime.now(tz)
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d", "%m-%d %H:%M", "%H:%M"):
        try:
            dt = datetime.datetime.strptime(s, fmt)
            if fmt == "%m-%d %H:%M":
                dt = dt.replace(year=now.year)
            elif fmt == "%H:%M":
                dt = dt.replace(year=now.year, month=now.month, day=now.day)
            dt = dt.replace(tzinfo=tz)
            return int(dt.timestamp() * 1000)
        except ValueError:
            continue
    sys.exit(f"invalid --since value {spec!r} (use e.g. 6h, 2d, 2026-12-04, 12-04 14:00, or 14:00)")


def _image_size(data: bytes) -> tuple[int, int] | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 24:
        return struct.unpack(">II", data[16:24])
    if data[:6] in (b"GIF87a", b"GIF89a") and len(data) >= 10:
        return struct.unpack("<HH", data[6:10])
    if data.startswith(b"\xff\xd8"):
        i = 2
        while i + 9 < len(data):
            if data[i] != 0xFF:
                break
            marker = data[i + 1]
            if marker in (0xC0, 0xC1, 0xC2):
                h, w = struct.unpack(">HH", data[i + 5 : i + 9])
                return (w, h)
            if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
                i += 2
                continue
            seg_len = struct.unpack(">H", data[i + 2 : i + 4])[0]
            i += 2 + seg_len
    return None


def bot_answer(client: MatrixClient, rid: str, event_id: str, own: str) -> tuple[str, str] | None:
    """The newest reply of the chat bot itself to a message, as its event ID and text. Posts of the tabs carry a mark and
    do not count, nor does a line that only says a tab will answer. The post goes out when the room cannot be read."""
    newest = None
    if not own:
        return newest
    rq, eq = urllib.parse.quote(rid, safe=""), urllib.parse.quote(event_id, safe="")
    only = urllib.parse.quote(json.dumps({"types": ["m.room.message"], "senders": [own]}, separators=(",", ":")), safe="")
    with contextlib.suppress(OSError, ValueError, http.client.HTTPException):
        seen = client.api("GET", f"/_matrix/client/v3/rooms/{rq}/context/{eq}?limit=0", allow_error=True) or {}
        token = seen.get("end")
        for _ in range(ANSWER_PAGES):
            if not token:
                break
            page = client.api("GET", f"/_matrix/client/v3/rooms/{rq}/messages?dir=f&limit=100&filter={only}&from={urllib.parse.quote(token, safe='')}",
                              allow_error=True) or {}
            for event in page.get("chunk") or []:
                content = event.get("content") or {}
                relates = content.get("m.relates_to")
                above = relates.get("m.in_reply_to") if isinstance(relates, dict) else None
                if (event.get("type") == "m.room.message" and event.get("sender") == own and not any(content.get(mark) is True for mark in (fish_replies.RELAY_KEY, PLACEHOLDER_KEY))
                        and isinstance(above, dict) and above.get("event_id") == event_id and "m.new_content" not in content):
                    newest = (str(event.get("event_id") or ""), _said(content, own, own)[:300])
            token = page.get("end")
    return newest


def _said(content: dict, sender: str, bot_id: str) -> str:
    """What a message says: of the bot's own the plain line, which alone is worth reading by a program."""
    plain = content.get(PLAIN_KEY) if bot_id and sender == bot_id else None
    return plain if isinstance(plain, str) else str(content.get("body") or "")


# 100 messages a page. A busy room passes 2,500 messages in two days.
MAX_SINCE_PAGES = 500


def _fetch_room_messages(
    client: MatrixClient,
    rid: str,
    room_label: str,
    *,
    limit: int,
    since_ms: int | None,
    sender_q: str | None,
    match_q: str | None,
    whole: bool = False,
) -> list[dict]:
    """A room's messages, newest first. With `whole`, a page that fails or a history that goes on past every page is an
    error, where a search takes what it got."""
    rq = urllib.parse.quote(rid, safe="")
    names = client.room_members(rid)

    msg_filter = urllib.parse.quote(json.dumps({"types": ["m.room.message"]}, separators=(",", ":")), safe="")
    collected: list[dict] = []
    from_token: str | None = None
    max_pages = MAX_SINCE_PAGES if whole or since_ms is not None else max(10, (limit + 99) // 100 + 4)
    scanned = 0
    complete = since_ms is None

    for _ in range(max_pages):
        page_limit = 100 if since_ms is not None else min(100, max(1, limit - scanned))
        qs = f"dir=b&limit={page_limit}&filter={msg_filter}"
        if from_token:
            qs += f"&from={urllib.parse.quote(from_token, safe='')}"
        data = client.api("GET", f"/_matrix/client/v3/rooms/{rq}/messages?{qs}", allow_error=not whole)
        if not data:
            break
        chunk = data.get("chunk", [])
        if not chunk and since_ms is None:
            break
        hit_cutoff = False
        for ev in chunk:
            if ev.get("type") != "m.room.message":
                continue
            ts_ms = ev.get("origin_server_ts", 0)
            if since_ms is not None and ts_ms < since_ms:
                hit_cutoff = True
                break
            scanned += 1
            sender = ev.get("sender", "")
            dname = names.get(sender, sender)
            content = ev.get("content") or {}
            body, shown = _said(content, sender, client.cfg.bot_user_id), str(content.get("body") or "")
            filename = str(content.get("filename") or "")
            if sender_q and sender_q not in sender.casefold() and sender_q not in dname.casefold():
                continue
            if match_q and match_q not in body.casefold() and match_q not in shown.casefold() and match_q not in filename.casefold():
                continue
            relates = content.get("m.relates_to") or {}
            reply_to = (relates.get("m.in_reply_to") or {}).get("event_id") if isinstance(relates, dict) else None
            collected.append(
                {
                    "room_id": rid,
                    "room": room_label,
                    "event_id": ev.get("event_id", ""),
                    "ts_ms": ts_ms,
                    "sender": sender,
                    "display_name": dname,
                    "body": body,
                    "reply_to": reply_to,
                    **({"shown": shown} if shown != body else {}),
                }
            )
        if hit_cutoff or (since_ms is None and scanned >= limit):
            complete = True
            break
        next_token = data.get("end")
        if not next_token or next_token == from_token:
            complete = True
            break
        from_token = next_token
    else:
        if whole:
            sys.exit(f"{room_label} has more messages than one read takes")

    if not complete:
        print(f"{room_label}: reading stopped after {scanned} messages; older ones may be missing",
              file=sys.stderr)
    return collected


def cmd_rooms(args: argparse.Namespace, cfg: Config) -> None:
    client = MatrixClient(cfg)
    for rid, alias, name in client.list_rooms():
        print(f"{rid}\t{alias or '-'}\t{name}")


def cmd_models(args: argparse.Namespace, cfg: Config) -> None:
    rows = [{"key": key, "name": fish_models.MODELS[key].name if key in fish_models.MODELS else key, "sign": sign}
            for key, sign in cfg.model_emojis.items() if sign]
    if args.json:
        print(json.dumps(rows, ensure_ascii=False))
    else:
        for row in rows:
            print(f"{row['sign']}\t{row['name']}")


def cmd_find(args: argparse.Namespace, cfg: Config) -> None:
    client = MatrixClient(cfg)
    search_all = args.all or (args.room is not None and args.room.casefold() == "all")
    if not search_all and not args.room:
        sys.exit("specify a room or pass --all")
    sender_q = args.sender.casefold() if args.sender else None
    match_q = args.match.casefold() if args.match else None
    since_ms = parse_since(args.since, cfg.tz) if args.since else None

    if search_all:
        rooms = client.list_rooms()
        targets = [(rid, alias.split(":", 1)[0] if alias else (name or rid)) for rid, alias, name in rooms]
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            futs = [
                pool.submit(
                    _fetch_room_messages,
                    client,
                    rid,
                    label,
                    limit=args.limit,
                    since_ms=since_ms,
                    sender_q=sender_q,
                    match_q=match_q,
                )
                for rid, label in targets
            ]
            rows: list[dict] = []
            for fut in futs:
                rows.extend(fut.result())
    else:
        rid = client.resolve_room(args.room)
        rows = _fetch_room_messages(
            client,
            rid,
            args.room,
            limit=args.limit,
            since_ms=since_ms,
            sender_q=sender_q,
            match_q=match_q,
        )

    rows.sort(key=lambda r: r["ts_ms"])
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return
    for r in rows:
        ts = datetime.datetime.fromtimestamp(r["ts_ms"] / 1000, cfg.tz).strftime("%m-%d %H:%M")
        body = " ".join(r["body"].splitlines())
        if not args.verbose:
            body = body[:160]
        reply_tag = f" [reply:{r['reply_to']}]" if (args.verbose and r["reply_to"]) else ""
        if search_all:
            print(f"{r['room']}\t{r['event_id']}\t{ts}\t{r['display_name']}\t{body}{reply_tag}")
        else:
            print(f"{r['event_id']}\t{ts}\t{r['display_name']}\t{body}{reply_tag}")


def cmd_inbox(args: argparse.Namespace, cfg: Config) -> None:
    fish_replies.cmd_inbox(args, cfg)


def cmd_listen(args: argparse.Namespace, cfg: Config) -> None:
    fish_replies.cmd_listen(args, cfg, MatrixClient(cfg), _messages_since(cfg))


def _messages_since(cfg: Config) -> Callable[[int], list[dict]]:
    """Every joined room's messages since a time. It has a connection of its own beside the listener's sync."""
    client = MatrixClient(cfg)

    def read(since_ms: int) -> list[dict]:
        try:
            rows: list[dict] = []
            for rid, alias, name in client.list_rooms():
                label = alias.split(":", 1)[0] if alias else (name or rid)
                try:
                    rows += _fetch_room_messages(client, rid, label, limit=0, since_ms=since_ms, sender_q=None, match_q=None, whole=True)
                except SystemExit as error:
                    # A room that is closed to this account stays closed; any other failure is worth another try.
                    if not str(error).startswith("HTTP 403 "):
                        raise
                    print(f"findings: {fish_replies.clean_line(label)} may not be read", file=sys.stderr)
            return rows
        except (SystemExit, http.client.HTTPException) as error:
            raise OSError(f"the rooms could not be read: {error}") from None

    return read


def cmd_findings(args: argparse.Namespace, cfg: Config) -> None:
    fish_findings.cmd_findings(args, cfg, _messages_since(cfg), lambda spec: parse_since(spec, cfg.tz))


def cmd_review(args: argparse.Namespace, cfg: Config) -> None:
    fish_review.cmd_review(args, cfg, lambda: MatrixClient(cfg), lambda spec: parse_since(spec, cfg.tz))


def cmd_direction(args: argparse.Namespace, cfg: Config) -> None:
    fish_directions.cmd_direction(args, cfg, lambda: MatrixClient(cfg), lambda client, spec: client.resolve_room(spec))


def cmd_ask_merge(args: argparse.Namespace, cfg: Config) -> None:
    client = MatrixClient(cfg)
    person = None
    if args.to:
        person, args.to = _resolve_mention(args.to, client.room_members(client.resolve_room(args.room)))
        if not args.to or args.to.startswith("@"):
            sys.exit("not asked: that member has no display name to address")

    def post(room_id: str, body: str, images: list[str], notify_tab: str | None, sent: Callable[[str], None]) -> None:
        cmd_send(argparse.Namespace(
            room=room_id, message=[body], image=images, notify_tab=notify_tab, reply_to=args.reply_to, mention=[person] if person else None, model=None,
            no_model_emoji=False, dry_run=False, allow_cantonese=False, allow_yuxi=False, allow_terms=False,
            single_lang=person is not None, force=False, topic=None, no_notify=False, cards_seen=getattr(args, "cards_seen", None)), cfg, client, sent)

    fish_votes.cmd_ask_merge(args, cfg, client, post)


def cmd_job(args: argparse.Namespace, cfg: Config) -> None:
    """The bot reads the line of a job out in the room, so its words are those of a post."""
    for text in (args.title or "", args.line):
        refuse_taiwan_wording(text, cfg)
    fish_progress.cmd_job(args, cfg)


PLACES_KEY = "io.github.mkpoli.fish_say.places"
PLACE_FIELDS = ("page", "line", "nth", "id", "reading", "gloss")
MAX_PLACE_ITEMS = 64
MAX_PLACES_BYTES = 40_000  # a Matrix event may hold 64 KiB


def read_places(path: Path) -> list[dict]:
    """The sources of a picture's items, from the list the review sheet was drawn from, with only what says where
    each character stands. Raises ValueError when a reader could not be told the place of an item."""
    try:
        listed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ValueError(f"{path}: {error}") from None
    if not isinstance(listed, list) or not listed:
        raise ValueError(f"{path}: expected a list of items")
    if len(listed) > MAX_PLACE_ITEMS:
        raise ValueError(f"{path}: {len(listed)} items; at most {MAX_PLACE_ITEMS} fit in one post, so send the sheets separately")
    items = []
    for item in listed:
        places = item.get("places") if isinstance(item, dict) else None
        if not isinstance(places, list) or not places or item.get("n") is None:
            raise ValueError(f"{path}: every item needs its label `n` and its `places`")
        kept = [{key: place[key] for key in PLACE_FIELDS if place.get(key)} if isinstance(place, dict) else {} for place in places]
        if not all(place.get("page") or place.get("id") for place in kept):
            raise ValueError(f"{path}: item {item['n']} has a place with neither a page nor a crop id")
        items.append({"n": str(item["n"]), "places": kept})
    if len(json.dumps(items, ensure_ascii=False).encode()) > MAX_PLACES_BYTES:
        raise ValueError(f"{path}: too long for one post; send the sheets separately")
    return items


def message_keys(room_id: str, payloads: list[dict], files: list[bytes]) -> list[str]:
    """One key for each message of a send, the same when the command is run again: an upload gets a new address each time,
    and the mark for the chat bot depends on whether the listener runs. `files` holds what the last messages carry."""
    keys: list[str] = []
    for payload, data in zip(payloads, [b""] * (len(payloads) - len(files)) + files, strict=True):
        kept = {name: value for name, value in payload.items() if name not in ("url", fish_replies.RELAY_KEY)}
        text = json.dumps([room_id, kept, hashlib.sha256(data).hexdigest()], sort_keys=True, ensure_ascii=False)
        digest = hashlib.sha256(text.encode()).hexdigest()
        keys.append(f"{digest}-{sum(key.startswith(digest) for key in keys)}")
    return keys


def cmd_send(args: argparse.Namespace, cfg: Config, client: MatrixClient | None = None,
             sent: Callable[[str], None] | None = None) -> None:
    client = client or MatrixClient(cfg)
    rid = client.resolve_room(args.room)
    if args.message == ["-"] or (not args.message and not sys.stdin.isatty()):
        body = sys.stdin.read().strip()
    else:
        body = " ".join(args.message).strip()
    image_paths = [Path(p).expanduser() for p in (args.image or [])]
    try:
        documents = [fish_files.read_document(Path(p).expanduser()) for p in (getattr(args, "file", None) or [])]
    except fish_files.FileError as error:
        sys.exit(f"not sent: {error}")
    if not body and not image_paths and not documents:
        sys.exit("empty message")
    places: list[dict] = []
    if getattr(args, "places", None):
        if not image_paths:
            sys.exit("--places describes a picture; pass it with --image")
        try:
            places = read_places(Path(args.places).expanduser())
        except ValueError as error:
            sys.exit(str(error))

    if body and not args.force:
        whale_count = find_repeated_persona_emoji(body)
        if whale_count:
            sys.exit(
                f"refusing to send repeated whale emoji {_PERSONA_WHALE} (found {whale_count}) — "
                "use at most one 🐳 (or omit it and let fish-say append the single model emoji), or pass --force"
            )
    # Not lifted by --force: the user has asked never to be called so.
    if body and not getattr(args, "other_site", False):
        runners = find_runner_words(body)
        if runners:
            sys.exit(f"not sent: {', '.join(repr(word) for word in runners)}. The user is never called that. Write {RUNNER_HINT}. "
                     "Put a member's own words in quotation marks. Pass --other-site only when it means somebody at another site or is part of another word")
    if cfg.forbidden_terms and body and not args.allow_terms and not args.force:
        bad_terms = find_forbidden_terms(body, cfg.forbidden_terms)
        if bad_terms:
            detail = "; ".join(f"{found!r} -> use {repl}" for found, repl in bad_terms)
            sys.exit(
                f"refusing to send non-canonical term ({detail}) — fix the project/term name, or pass --allow-terms"
            )

    use_model_emoji = cfg.model_emoji_enabled and not args.no_model_emoji
    model = detect_model(explicit=args.model, known_models=cfg.model_emojis) if use_model_emoji else None
    model_emoji = cfg.model_emojis.get(model) if model else None
    if body and model_emoji:
        body = apply_model_emoji(body, model_emoji, known_emojis=cfg.model_emojis.values())

    excluded = find_excluded_project("\n".join([body, *(document.name for document in documents)]), cfg)
    if excluded and not args.force:
        sys.exit(f"refusing to post via fish-say: {excluded} — {cfg.exclude_reason}")
    if cfg.max_length > 0 and len(body) > cfg.max_length and not args.force:
        sys.exit(f"message is {len(body)} chars (limit is {cfg.max_length}); shorten or pass --force")
    if cfg.reject_cantonese and body and not args.allow_cantonese and not args.force:
        hits = find_cantonese(body)
        if hits:
            sys.exit(
                f"refusing to send Cantonese phrasing ({', '.join(hits)}) — rewrite in standard written Chinese "
                "(標準書面語 / 现代汉语), or pass --allow-cantonese"
            )
    if body and not args.force:
        refuse_taiwan_wording(body, cfg, ", or pass --force")
    counted = find_counted_opinion(body) if cfg.reject_vote_counting and not args.force else []
    if counted:
        sys.exit(f"refusing {', '.join(counted)}: an opinion is not one vote among others. Say 知道了 and what is done with it now, such as "
                 "知道了，這就按您說的分開; say what happens next only when it is true. --force lets a quotation through")
    if body and not args.allow_yuxi and not args.force:
        yuxi_hits = find_locale_yuxi(body)
        if yuxi_hits:
            sys.exit(
                f"refusing to send 語系/语系 for locale/language ({', '.join(yuxi_hits)}) — "
                "語系 means language family (e.g. 漢藏語系); use 語言/語種/界面語言/語言版本 instead, or pass --allow-yuxi"
            )
    # Not lifted by --force: 集字淵藪｜Glyphotheca is strictly the community space name, never han.mkpo.li.
    if body and not args.allow_terms:
        glyphotheca_hits = find_glyphotheca_site_misuse(body)
        if glyphotheca_hits:
            sys.exit(
                f"refusing to send 集字淵藪/Glyphotheca as a site name ({', '.join(glyphotheca_hits)}) — "
                "集字淵藪｜Glyphotheca is ONLY the community group/space name, NEVER han.mkpo.li; "
                "use 漢字苑/汉字苑 (略稱「字苑」、俗稱「字苑網」) / Han Input / han.mkpo.li, or pass --allow-terms"
            )
    if cfg.require_multilingual_announcements and body and not args.reply_to and not args.single_lang and not args.force:
        if not client.is_single_lang_room(args.room, rid):
            missing = missing_announcement_languages(body)
            if missing:
                sys.exit(
                    f"unidirectional report in non-language room is missing: {', '.join(missing)} — "
                    "include Chinese, English, Japanese, and Korean, or pass --single-lang"
                )

    # A post written by another command, such as a merge question, has no --checked and is not held.
    guarded = cfg.check_member_asks and body and hasattr(args, "checked")
    if guarded and not (args.checked or "").strip():
        asks = find_member_asks(body)
        if asks:
            detail = "; ".join(f"{kind}: {found!r}" for kind, found in asks)
            sys.exit(
                f"not sent, because it leaves work or a question to chat members ({detail}). "
                "Try to do or answer it yourself first: use the project's own API, publisher or data, and fix the tool "
                "if it refuses. Before a question, let two other models answer it and check each other. Then post what "
                'was done, or pass --checked "what was tried and what stays open"'
            )
    if (guarded and image_paths and not args.no_location
            and any(kind == "question" for kind, _ in find_member_asks(body))):
        unlocated = unlocated_crops(body)
        if unlocated:
            sys.exit(
                "not sent, because members cannot look these crops up. Missing: " + "; ".join(unlocated[:8]) + ". "
                "Give each item its book, 卷, page, line and a link to the page or crop; "
                "pass --no-location only for a picture that comes from no book"
                + (f". {cfg.crop_place_hint}" if cfg.crop_place_hint else "")
            )

    # Not lifted by --force: members would be shown the wrong drawing.
    if cfg.cards is not None and body:
        try:
            fish_cards.Gate(cfg.cards).check(body, getattr(args, "cards_seen", None) or "")
        except fish_cards.CardError as error:
            sys.exit(f"not sent: {error}")

    relates = None
    mention_user_ids: list[str] = []
    target_names: list[str] = []
    members: dict[str, str] | None = None
    if args.reply_to:
        if not args.reply_to.startswith("$"):
            sys.exit(f"invalid event id: {args.reply_to!r}")
        rq = urllib.parse.quote(rid, safe="")
        eq = urllib.parse.quote(args.reply_to, safe="")
        target_ev = client.api("GET", f"/_matrix/client/v3/rooms/{rq}/event/{eq}", allow_error=True)
        if target_ev is None and not args.force:
            sys.exit(f"reply target {args.reply_to} not found in {rid} (pass --force to send anyway)")
        # Not lifted by --force: the member would get two answers. A post by another command has no such option.
        if hasattr(args, "bot_answer_seen") and (answered := bot_answer(client, rid, args.reply_to, cfg.bot_user_id)) and answered[0] != args.bot_answer_seen:
            sys.exit(f"not sent: the chat bot has answered this message by itself. It said: {answered[1]!r}. "
                     "Send only what adds to that or corrects it; a line that you are on it would be a second answer. "
                     f"Then pass --bot-answer-seen '{answered[0]}'")
        relates = {"m.in_reply_to": {"event_id": args.reply_to}}
        if isinstance(target_ev, dict):
            reply_sender = str(target_ev.get("sender") or "")
            if reply_sender and reply_sender != cfg.bot_user_id:
                members = client.room_members(rid)
                mention_user_ids.append(reply_sender)
                dname = members.get(reply_sender, "")
                if dname:
                    target_names.append(dname)
    for spec in args.mention or []:
        if members is None:
            members = client.room_members(rid)
        uid, dname = _resolve_mention(spec, members)
        if uid not in mention_user_ids:
            mention_user_ids.append(uid)
        if dname and dname not in target_names:
            target_names.append(dname)
    if cfg.enforce_chinese_reply_courtesy and body and target_names and not args.force:
        courtesy_issues = check_chinese_reply_courtesy(body, target_names)
        if courtesy_issues:
            sys.exit(
                f"refusing disrespectful Chinese reply ({'; '.join(courtesy_issues)}) — "
                "address Chinese users with @<name>老師 / @<name>老师 and use 您 (pass --force to override)"
            )

    payloads: list[dict] = []
    if body:
        text_payload: dict = {"msgtype": "m.text", "body": body}
        if relates:
            text_payload["m.relates_to"] = relates
        if mention_user_ids:
            text_payload["m.mentions"] = {"user_ids": mention_user_ids}
            formatted = linked_mentions(body, mention_user_ids, members or {})
            if formatted:
                text_payload.update(format="org.matrix.custom.html", formatted_body=formatted)
        payloads.append(text_payload)
    for idx, image_path in enumerate(image_paths):
        if args.dry_run:
            if not image_path.is_file():
                sys.exit(f"missing image: {image_path}")
            raw = image_path.read_bytes()
            mime = mimetypes.guess_type(image_path.name)[0] or "application/octet-stream"
            uri, size, dims = f"mxc://dry-run/{image_path.name}", len(raw), _image_size(raw)
        else:
            uri, mime, size, dims = client.upload_media(image_path)
        info: dict = {"mimetype": mime, "size": size}
        if dims:
            info["w"], info["h"] = dims
        img_payload: dict = {
            "msgtype": "m.image",
            "body": image_path.name,
            "filename": image_path.name,
            "url": uri,
            "info": info,
        }
        if places:
            img_payload[PLACES_KEY] = places
        if relates and idx == 0 and (not body or getattr(args, "reply_image", False)):
            img_payload["m.relates_to"] = relates
        payloads.append(img_payload)
    for document in documents:
        file_payload: dict = {
            "msgtype": "m.file",
            "body": document.name,
            "filename": document.name,
            "url": f"mxc://dry-run/{document.name}" if args.dry_run else client.upload(document.name, document.mime, document.data),
            "info": {"mimetype": document.mime, "size": document.size},
        }
        if relates and not payloads:
            file_payload["m.relates_to"] = relates
        payloads.append(file_payload)

    origin: fish_replies.Origin | None = None
    store: fish_replies.Store | None = None
    topic = " ".join((args.topic or "").split())
    if topic and len(topic) < 2:
        sys.exit("--topic needs at least two characters")
    if not args.no_notify:
        try:
            origin = fish_replies.origin_of(os.environ, fish_replies.Herdr(), args.notify_tab or "")
        except ValueError as error:
            sys.exit(str(error))
        if origin is None and topic:
            sys.exit("--topic needs a herdr tab to notify; run from one or pass --notify-tab")
    relay = False
    if origin is not None:
        # The record is a convenience; the post goes out whether or not it can be kept.
        try:
            store = fish_replies.Store(fish_replies.state_dir() / "replies.db")
            relay = store.taking_replies()
        except (OSError, sqlite3.Error, ValueError) as error:
            print(f"answers to this post will not be reported: {error}", file=sys.stderr)
    if relay:
        for payload in payloads:
            payload[fish_replies.RELAY_KEY] = True

    if getattr(args, "scheduled", False):
        for payload in payloads:
            payload[fish_replies.SCHEDULED_KEY] = True

    if args.dry_run:
        preview: dict = {"room_id": rid, "payloads": payloads}
        if origin is not None:
            preview["answers_to"] = origin.tab or origin.pane
        if model:
            preview["model"] = model
            preview["model_emoji"] = model_emoji
        print(json.dumps(preview, ensure_ascii=False, indent=2))
        return
    rq = urllib.parse.quote(rid, safe="")
    room_name = args.room
    if store is not None:
        with contextlib.suppress(OSError, ValueError, http.client.HTTPException):
            _, alias, name = client.room_meta(rid)
            room_name = name or alias or args.room
    # Also without a tab to notify, a second run must be recognised.
    files = [*(path.read_bytes() for path in image_paths), *(document.data for document in documents)]
    sends, messages, txns = store, message_keys(rid, payloads, files), [uuid.uuid4().hex for _ in payloads]
    try:
        sends = sends or fish_replies.Store(fish_replies.state_dir() / "replies.db")
        txns = sends.begin_send(messages)
    except (OSError, sqlite3.Error):
        sends = None
    for payload, txn in zip(payloads, txns, strict=True):
        try:
            res = client.api("PUT", f"/_matrix/client/v3/rooms/{rq}/send/m.room.message/{txn}", payload) or {}
        except (OSError, http.client.HTTPException) as error:
            sys.exit(f"no answer from the server ({type(error).__name__}); the message may have arrived. " + (
                f"Run the same command again within {fish_replies.UNFINISHED_SECONDS // 60} minutes: what has arrived is not posted twice"
                if sends else "Look in the room before you send it again"))
        eid = res.get("event_id", "")
        print(f"https://matrix.to/#/{rid}/{eid}")
        if store is not None and origin is not None and eid:
            try:
                store.add_post(eid, rid, room_name, origin, topic, str(payload["body"]), relay)
            except (OSError, sqlite3.Error) as error:
                print(f"answers to this post will not be reported: {error}", file=sys.stderr)
        if sent is not None and eid:
            sent(eid)
    if sends is not None:
        with contextlib.suppress(sqlite3.Error):
            sends.end_send(messages)


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="fish-say", description="Zero-dependency Matrix CLI for bots and coding agents")
    p.add_argument("--config", help=f"Path to TOML config file (default: {DEFAULT_CONFIG_PATH})")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_rooms = sub.add_parser("rooms", help="List joined Matrix rooms")
    p_rooms.set_defaults(func=cmd_rooms)

    p_models = sub.add_parser("models", help="Show the sign of each model")
    p_models.add_argument("--json", action="store_true")
    p_models.set_defaults(func=cmd_models)

    p_find = sub.add_parser("find", help="Find recent messages and their event IDs")
    p_find.add_argument("room", nargs="?", help="Room ID, #alias/alias, name substring, or 'all'")
    p_find.add_argument("--all", action="store_true", help="Search across all joined rooms")
    p_find.add_argument("--sender", help="Filter by sender display name or Matrix ID")
    p_find.add_argument("--match", help="Filter by body or filename substring")
    p_find.add_argument("--limit", type=int, default=80, help="Messages to scan per room (default 80)")
    p_find.add_argument("--since", help="Scan back to duration or local time (e.g. 6h, 2d, 12-04 14:00)")
    p_find.add_argument("-v", "--verbose", action="store_true", help="Show full body and reply target event IDs")
    p_find.add_argument("--json", action="store_true", help="Output JSON")
    p_find.set_defaults(func=cmd_find)

    p_send = sub.add_parser("send", help="Send a text, pictures and/or documents to a Matrix room")
    p_send.add_argument("room", help="Room ID, #alias/alias, or name substring")
    p_send.add_argument("--reply-to", help="Matrix event ID ($...) to reply to (auto-populates m.mentions)")
    p_send.add_argument("--mention", action="append", help="User display name or Matrix ID to include in m.mentions (repeatable)")
    p_send.add_argument("--image", action="append", help="Path to an image file to upload and send as m.image (repeatable)")
    p_send.add_argument("--file", action="append", metavar="PATH", help=f"A plain document ({', '.join(sorted(fish_files.KINDS))}; "
                        f"at most {fish_files.MAX_BYTES // 1_000_000} MB) to send as m.file (repeatable)")
    p_send.add_argument("--places", metavar="ITEMS_JSON", help="The items of the picture with their page, line, crop id, 反切 and 釋文, "
                        "kept in the post so that the bot can say where an item comes from")
    p_send.add_argument("--model", help="Override detected caller model for emoji tag (e.g. deepseek, gemini, gpt, claude, or 'none')")
    p_send.add_argument("--no-model-emoji", action="store_true", help="Do not append a model emoji tag")
    p_send.add_argument("--dry-run", action="store_true", help="Resolve room and print payload without sending")
    p_send.add_argument("--allow-cantonese", action="store_true", help="Allow Cantonese phrasing when reject_cantonese is enabled")
    p_send.add_argument("--allow-yuxi", action="store_true", help="Allow 語系/语系 when genuinely discussing language families")
    p_send.add_argument("--allow-terms", action="store_true", help="Allow terms matching [guardrails.forbidden_terms]")
    p_send.add_argument("--other-site", action="store_true", help="站長, owner, 管理人 and the like mean somebody at another site, never the user")
    p_send.add_argument("--checked", metavar="TEXT", help="What was tried before asking members or saying it cannot be done (not posted)")
    p_send.add_argument("--no-location", action="store_true", help="The pictured items come from no book, so they have no page to name")
    p_send.add_argument("--cards-seen", metavar="MARK", help="You have looked at the cards the IDS bot will post; the mark is printed with them")
    p_send.add_argument("--scheduled", action="store_true", help="The post comes by timer, such as a daily report; it gets no translation on QQ")
    p_send.add_argument("--bot-answer-seen", metavar="EVENT", help="You have read the chat bot's own answer to the message, and this post adds to it or corrects it")
    p_send.add_argument("--single-lang", action="store_true", help="Bypass multilingual requirement for non-language-room announcements")
    p_send.add_argument("--force", action="store_true", help="Bypass length, language, exclusion, courtesy, and reply-target checks")
    p_send.add_argument("--reply-image", action="store_true", help="Let the first picture answer the post too")
    p_send.add_argument("--topic", help="Also report messages in the room that contain this phrase, for three days")
    p_send.add_argument("--notify-tab", metavar="TAB", help="Report answers to another herdr tab (label, agent name, pane or session ID)")
    p_send.add_argument("--no-notify", action="store_true", help="Do not record this post or report answers to it")
    p_send.add_argument("message", nargs="*", help="Message text, or '-' / stdin")
    p_send.set_defaults(func=cmd_send)

    p_job = sub.add_parser("job", help="Write one line on how far your job is; the chat bot answers members from it")
    p_job.add_argument("job", help="Name of the job; REPO#NUMBER when it has an issue or a pull request")
    p_job.add_argument("line", help=f"What is done, what comes next, what it waits for: up to {fish_progress.MAX_LINE} characters, in plain Chinese as to a member, without names of members")
    p_job.add_argument("--state", choices=fish_progress.STATES, help="ready: made or merged, not yet live or sent. sent: live or handed over")
    p_job.add_argument("--issue", metavar="REPO#N", help="Its issue or pull request")
    p_job.add_argument("--title", help="What the job is, in a few words")
    p_job.add_argument("--reply-to", metavar="EVENT", help="The member's message it began with")
    p_job.add_argument("--answers", metavar="EVENT", help="The question that no job was known for")
    p_job.set_defaults(func=cmd_job)

    p_jobs = sub.add_parser("jobs", help="Show the jobs and their lines")
    p_jobs.add_argument("--all", action="store_true", help="Also those that were sent or stopped, and those whose issue was closed")
    p_jobs.add_argument("--json", action="store_true", help="Output JSON")
    p_jobs.set_defaults(func=fish_progress.cmd_jobs)

    p_inbox = sub.add_parser("inbox", help="Read chat answers to posts made with fish-say")
    p_inbox.add_argument("ids", nargs="*", type=int, metavar="ITEM", help="Item numbers (default: unread answers for this tab)")
    p_inbox.add_argument("--unread", action="store_true", help="Unread answers for every tab, left unread")
    p_inbox.add_argument("--all", action="store_true", help="Every answer kept, read or not")
    p_inbox.add_argument("--peek", action="store_true", help="Do not mark as read")
    p_inbox.add_argument("--json", action="store_true", help="Output JSON")
    p_inbox.set_defaults(func=cmd_inbox)

    p_listen = sub.add_parser("listen", help="Follow the rooms and notify herdr tabs of answers")
    p_listen.add_argument("--once", action="store_true", help="One pass, then stop")
    p_listen.add_argument("--dry-run", action="store_true", help="One pass that prints what it would do and changes nothing")
    p_listen.set_defaults(func=cmd_listen)

    p_findings = sub.add_parser("findings", help="Failures of the chat bot and of agents, one entry per cause")
    p_findings.add_argument("finding", nargs="?", type=int, metavar="FAILURE")
    p_findings.add_argument("--all", action="store_true", help="Closed, ignored and outside failures too")
    p_findings.add_argument("--scan", metavar="SPEC", help="First read the log and the rooms back to this time (e.g. 7d)")
    p_findings.add_argument("--json", action="store_true", help="Output JSON")
    step = p_findings.add_mutually_exclusive_group()
    step.add_argument("--issue", metavar="URL", help="An issue or pull request covers it")
    step.add_argument("--live", action="store_true", help="The fix is live; the members are to be told")
    step.add_argument("--done", action="store_true", help="The members were told")
    step.add_argument("--ignore", metavar="WHY", help="Not a failure")
    step.add_argument("--limit", metavar="WHY", help="A limit that protects people; it stays")
    p_findings.set_defaults(func=cmd_findings)

    p_review = sub.add_parser("review", help="Everything said in the rooms, put up in batches to be read and looked over")
    p_review.set_defaults(func=cmd_review)
    does = p_review.add_subparsers(dest="action")
    does.add_parser("status", help="How far each room is read, and the open batches")
    r_show = does.add_parser("show", help="Print a part of a batch")
    r_show.add_argument("batch", type=int)
    r_show.add_argument("--part", type=int, default=1)
    r_done = does.add_parser("done", help="Close a batch that was read")
    r_done.add_argument("batch", type=int)
    r_done.add_argument("--note", default="", help="What was found in each room, by its number (R1, R2), and where it went")
    r_done.add_argument("--nothing", nargs="+", default=[], metavar="ROOM", help="Rooms with nothing to take up")
    r_message = does.add_parser("message", help="One message whole, with its link")
    r_message.add_argument("message", help="Its number, or event ID")
    r_found = does.add_parser("found", help="Put something on the list of failures, which tells its owner")
    r_found.add_argument("message", help="The number of the message it shows in, or event ID")
    r_found.add_argument("--title", help="The matter in one line, without a member's name")
    r_found.add_argument("--repo", help="The repository it belongs to, as in [findings.owners]")
    r_found.add_argument("--issue", metavar="URL", help="An issue or pull request covers it")
    r_found.add_argument("--same", type=int, metavar="FAILURE", help="Another sighting of this entry")
    r_start = does.add_parser("start", help="Set once where the reading begins")
    r_start.add_argument("--since", required=True, metavar="TIME")
    r_tick = does.add_parser("tick", help="Run by the timer: collect, put up batches, tell a tab")
    r_tick.add_argument("--dry-run", action="store_true", help="Save nothing and tell nobody")
    r_tick.add_argument("--since", metavar="TIME", help="With --dry-run: as if the reading began here")
    r_tick.add_argument("--now", action="store_true", help="Make a batch of what there is, without waiting for the hours to pass")

    p_way = sub.add_parser("direction", help="A member's answer about data, to be applied once nobody has objected for a while")
    p_way.add_argument("direction", nargs="?", type=int)
    p_way.add_argument("--room", help="With --event: the room it stands in")
    p_way.add_argument("--event", metavar="EVENT", help="The member's answer. With a number: a later answer that changes the direction; the time runs anew from it")
    p_way.add_argument("--what", help="What will be done, in a few words")
    p_way.add_argument("--notify-tab", help="Who applies it, when it is another tab")
    p_way.add_argument("--all", action="store_true", help="Closed ones too")
    ends = p_way.add_mutually_exclusive_group()
    ends.add_argument("--done", action="store_true", help="It was applied")
    ends.add_argument("--drop", action="store_true", help="It will not be applied, or the owner decided")
    p_way.set_defaults(func=cmd_direction)

    p_ask = sub.add_parser("ask-merge", help="Ask a room whether a finished pull request should be merged")
    p_ask.add_argument("room", help="Room ID, #alias/alias, or name substring")
    p_ask.add_argument("pr", help="Pull request, as owner/repository#number or its link")
    p_ask.add_argument("--image", required=True, help="One picture of the change (PNG or JPEG)")
    p_ask.add_argument("--link", help="A page that opens for members (default: the pull request, when it is public)")
    p_ask.add_argument("--lang", choices=fish_votes.LANGUAGES, help="Language of the question (default: the room's)")
    p_ask.add_argument("--to", metavar="NAME", help="Address one member, in their language only (others may still answer)")
    p_ask.add_argument("--reply-to", metavar="EVENT", help="Post the question as a reply to this message ($...)")
    p_ask.add_argument("--notify-tab", metavar="TAB", help="Tell another herdr tab the result")
    p_ask.add_argument("--cards-seen", metavar="MARK", help="You have looked at the cards the IDS bot will post; the mark is printed with them")
    p_ask.add_argument("--dry-run", action="store_true", help="Check everything and print the question without posting")
    p_ask.add_argument("text", nargs="+", help="What changes for a reader, in one or two plain sentences; in a room without one language, "
                       "four quoted sentences: Chinese, Korean, Japanese, English")
    p_ask.set_defaults(func=cmd_ask_merge)

    p_asks = sub.add_parser("asks", help="List open merge questions, or show one with its answers")
    p_asks.add_argument("ask", nargs="?", type=int, metavar="QUESTION")
    p_asks.add_argument("--all", action="store_true", help="Closed questions too")
    p_asks.set_defaults(func=fish_votes.cmd_asks)

    p_check = sub.add_parser("merge-check", help="Repeat every condition right before a merge approved by a vote")
    p_check.add_argument("ask", metavar="QUESTION", help="Its number, or owner/repository#number for one that a member allowed unasked")
    p_check.set_defaults(func=lambda args, cfg: fish_votes.cmd_merge_check(args, cfg, MatrixClient(cfg)))

    p_settle = sub.add_parser("settle", help="Coordinator tab: decide a question the vote could not settle")
    p_settle.add_argument("ask", type=int, metavar="QUESTION")
    p_settle.add_argument("answer", choices=("yes", "no", "withdraw"), help="withdraw closes a question nobody answered; it may be asked again")
    p_settle.set_defaults(func=lambda args, cfg: fish_votes.cmd_settle(args, cfg, MatrixClient(cfg)))

    p_result = sub.add_parser("job-result", help="Show the result of a member's work, as a quote to check")
    p_result.add_argument("number", type=int, metavar="WORK")
    p_result.add_argument("draft", nargs="?", type=int, metavar="DRAFT")
    p_result.set_defaults(func=fish_jobs.cmd_result)

    p_answer = sub.add_parser("job-answer", help="Answer the member with a result you have checked, and end the work")
    p_answer.add_argument("number", type=int, metavar="WORK")
    p_answer.add_argument("text", help="Your own words, or - to read them from standard input")
    p_answer.add_argument("--checked", required=True, metavar="HOW", help="What you compared with the files themselves")
    p_answer.add_argument("--picture", action="store_true", help="Post the picture of the result too")
    p_answer.set_defaults(func=fish_jobs.cmd_answer)

    p_member_jobs = sub.add_parser("member-jobs", help="Work that chat members asked for: what runs and what waits")
    p_member_jobs.add_argument("number", nargs="?", type=int, metavar="WORK")
    p_member_jobs.set_defaults(func=fish_jobs.cmd_jobs)

    p_allow = sub.add_parser("job-allow", help="Coordinator tab: let waiting work start, or refuse it")
    p_allow.add_argument("number", type=int, metavar="WORK")
    p_allow.add_argument("answer", choices=("yes", "no"))
    p_allow.add_argument("--why", choices=fish_jobs.REFUSALS, help="With no: the reason the member is told")
    p_allow.set_defaults(func=fish_jobs.cmd_allow)

    p_stop = sub.add_parser("job-stop", help="End a member's work and close its tab")
    p_stop.add_argument("number", type=int, metavar="WORK")
    p_stop.set_defaults(func=fish_jobs.cmd_stop)

    p_start = sub.add_parser("job-start", help="Used by the listener: open the session of one work")
    p_start.add_argument("number", type=int, metavar="WORK")
    p_start.set_defaults(func=fish_jobs.cmd_start)

    p_tools = sub.add_parser("job-tools", help="Used by a session: its tools, over standard input and output")
    p_tools.add_argument("number", type=int, metavar="WORK")
    p_tools.set_defaults(func=lambda args, cfg: fish_jobs.cmd_tools(args, cfg, MatrixClient(cfg)))

    p_votes = sub.add_parser("votes", help="Stop or restart voting, or show whether it is on")
    p_votes.add_argument("action", choices=("stop", "start", "status"))
    p_votes.set_defaults(func=fish_votes.cmd_votes)

    raw_argv = sys.argv[1:] if argv is None else argv
    config_override: str | None = None
    if len(raw_argv) >= 2 and raw_argv[0] == "--config":
        config_override = raw_argv[1]
        raw_argv = raw_argv[2:]
    elif raw_argv and raw_argv[0].startswith("--config="):
        config_override = raw_argv[0].split("=", 1)[1]
        raw_argv = raw_argv[1:]

    if raw_argv and raw_argv[0] in ("rooms", "find", "send", "ask-merge"):
        parsers = {"rooms": p_rooms, "find": p_find, "send": p_send, "ask-merge": p_ask}
        args = parsers[raw_argv[0]].parse_intermixed_args(raw_argv[1:])
    else:
        args = p.parse_args(raw_argv)
    cfg = load_config(Path(config_override).expanduser() if config_override else None)
    try:
        args.func(args, cfg)
    except fish_replies.SchemaError as error:
        # The service is set not to restart after this status.
        print(error, file=sys.stderr)
        sys.exit(78)


if __name__ == "__main__":
    main()
