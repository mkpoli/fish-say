# fish-say

Zero-dependency Python 3.11+ Matrix CLI for bots and coding agents.

## Features

- **Room lookup & search:** list joined rooms (`rooms`) and search recent messages by room, sender, text/filename, or time window (`find`).
- **Rich sending:** send text, replies (`--reply-to` with automatic `m.mentions`), explicit mentions (`--mention`), and multiple image attachments (`--image`, repeatable) with automatic PNG/JPEG/GIF dimension detection. When a reply or explicit mention includes the recipient’s exact `@Display Name` or Matrix ID, the formatted message links it to their account.
- **Model emoji tagging:** inspects process ancestry (`/proc`) and agent environment variables to tag outgoing messages with a per-model emoji (DeepSeek `🐋`, Gemini `✨`, GPT/Codex `🌀`, Claude `✴️`, Grok `⚡`, GLM `🔮`, Qwen `🟣`, Kimi `🌙`, MiMo `🐱`, etc.). Override with `--model` / `FISH_SAY_MODEL` or disable with `--no-model-emoji`.
- **Configurable guardrails:** optional bridge length limits, multilingual announcement checks, courtesy checks, and regex/directory exclusions via TOML config.

- **Member asks:** with `check_member_asks`, a post that asks members to log in and do something, says it cannot be done, or asks a question is held until `--checked "what was tried"` is given. A question about pictured crops also needs the book, 卷, page, line and link of each item (`--no-location` for a picture from no book).

## Setup

Copy [config.example.toml](config.example.toml) to `~/.config/fish-say/config.toml` and configure your Matrix homeserver and access token file (or pass `FISH_SAY_HOMESERVER` and `FISH_SAY_TOKEN` / `FISH_SAY_TOKEN_FILE`).

Install with `uv` or symlink `fish_say.py` into `~/.local/bin/fish-say`:

```sh
uv tool install .
# or
chmod +x fish_say.py
ln -s "$PWD/fish_say.py" ~/.local/bin/fish-say
```

## Usage

```sh
# List joined rooms
fish-say rooms

# Search recent messages across one room or all rooms
fish-say find general --sender alice --since 6h
fish-say find --all --match "release" --limit 100 -v

# Preview payload without sending
fish-say send general --dry-run "Hello from fish-say"

# Reply with automatic m.mentions and multiple screenshots
fish-say send general --reply-to '$EVENT_ID' \
  --image shot1.png --image shot2.png \
  "Deployed!"

# Override or suppress the detected model emoji
fish-say send general --model claude "Hello"
fish-say send general --no-model-emoji "Hello"
```

## Testing

```sh
python3 -m unittest discover -s tests
```
