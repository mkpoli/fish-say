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

## Answers in the chat

A post sent from a [herdr](https://herdr.dev) tab is recorded in `~/.local/state/fish-say/replies.db`. While `fish-say listen` runs, that tab gets a short notice when somebody answers, and `fish-say inbox` prints the answers.

```sh
fish-say send general --topic "seal script" "Which seal script form is right?"  # also report messages naming the phrase
fish-say send general --notify-tab reviewer "Posted for another tab"            # tab label, agent name, pane or session ID
fish-say send general --no-notify "Nobody needs to follow this one"

fish-say inbox              # unread answers for this tab, then marks them read
fish-say inbox 12 13        # by item number
fish-say inbox --unread     # every tab's unread answers, left unread

fish-say listen --dry-run   # one pass over the rooms that sends, types and saves nothing
```

- **What counts:** replies to the post, replies further down its thread, bridge replies that quote it as text, and `--topic` phrases. Edits, repeated copies, accounts in `ignored_senders` and names ending in `(bot)` do not. The first start begins from the present.
- **When it is told:** once the tab has been idle for two looks with an empty input box, with all waiting answers in one notice, up to `per_hour`. A closed tab's answers go to `coordinator`, or stay in the inbox.
- **Untrusted text:** the notice never contains chat text or member names. The inbox quotes them, without control characters or account IDs of the usual bridges (QQ, Discord, Telegram, IRC, WeCom, WeChat, Signal, WhatsApp, Slack).
- **Sharing the account with a chat bot:** with `receipts = true`, posts carry `io.github.mkpoli.fish_say.relay`, and a direct reply that is taken gets a 📨 reaction carrying `io.github.mkpoli.fish_say.receipt`. The bot should wait 15 seconds for that reaction before answering such a reply, and stay out when it comes.

Settings are in the `[replies]` table of the config. `listen` needs `bot_user_id`, and a service reads the homeserver and token from the config file, since it does not see variables set in a shell. To run it as a user service:

```sh
mkdir -p ~/.config/systemd/user
cp fish-say-replies.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now fish-say-replies
```

## Testing

```sh
python3 -m unittest discover -s tests
```
