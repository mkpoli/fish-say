# fish-say

Zero-dependency Python 3.11+ Matrix CLI for bots and coding agents.

## Features

- **Room lookup & search:** list joined rooms (`rooms`) and search recent messages by room, sender, text/filename, or time window (`find`).
- **Rich sending:** send text, replies (`--reply-to` with automatic `m.mentions`), explicit mentions (`--mention`), and multiple image attachments (`--image`, repeatable) with automatic PNG/JPEG/GIF dimension detection. When a reply or explicit mention includes the recipient’s exact `@Display Name` or Matrix ID, the formatted message links it to their account.
- **Model emoji tagging:** inspects process ancestry (`/proc`) and agent environment variables to tag outgoing messages with a per-model emoji (`fish-say models` shows them; the table is `fish_models.py`). Override with `--model` / `FISH_SAY_MODEL` or disable with `--no-model-emoji`.
- **Configurable guardrails:** optional bridge length limits, multilingual announcement checks, courtesy checks, mainland wording in Chinese posts, and regex/directory exclusions via TOML config.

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

# The chat bot answered this message too: the send is refused until its answer has been read
fish-say send general --reply-to '$EVENT_ID' --bot-answer-seen '$ANSWER_ID' "What the answer leaves out"

# A post that comes by timer is marked, so that the QQ bridge does not translate it
fish-say send general --scheduled "The weekly list"

# Send a document as a file (.xlsx, .csv, .pdf or .txt, at most 10 MB), with a line of text before it
fish-say send general --reply-to '$EVENT_ID' --file list.xlsx "The list as a spreadsheet"

# Keep the source of every item on a review sheet with the picture, from the list the sheet was drawn from:
# [{"n": "88", "places": [{"page": "book:222", "line": 15, "nth": 2, "id": "crop id", "reading": "…", "gloss": "…"}]}]
fish-say send general --image sheet-1.png --places items.json "Which of these is right?"

# Override or suppress the detected model emoji
fish-say send general --model claude "Hello"
fish-say send general --no-model-emoji "Hello"
```

**Documents:** `--file` looks at the content and refuses a file that is not what its name says, a workbook with macros, embedded files or links to other workbooks, a table with formulas that call something outside, a PDF with scripts, attachments or a password, and any file in which it finds a path of somebody's computer, a key, or a member's account ID. The words on a PDF page are often stored as glyph numbers, which it cannot read. `--force` does not lift this. A bridge may set a lower limit than 10 MB.

**Posts with a description or about the drawing engine:** with a `[cards]` table, `send` and `ask-merge` first ask each site which engine commit it draws with and hold a post about the engine while a site is behind its newest package, or while that package is being built. A post that only names a character is warned and goes out after the look. For each description the IDS bot will answer, the card is fetched and saved, and the post goes out only with `--cards-seen MARK`, printed next to the pictures. The cards come in the styles that the post names, by the bot's own rule. A post on the Python version, or on a style the bot does not know, may carry no description, unless it holds its own `https://ids.mkpo.li/` link. `--force` does not lift this.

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

When the server gives no answer to a send, the message may have arrived all the same. Run the same command again within 20 minutes: what has arrived is not posted twice.

- **What counts:** replies to the post, replies further down its thread, bridge replies that quote it as text, and `--topic` phrases. Edits, repeated copies, accounts in `ignored_senders` and names ending in `(bot)` do not. The first start begins from the present.
- **When it is told:** once the tab has been idle for two looks with an empty input box, with all waiting answers in one notice, up to `per_hour`. A closed tab's answers go to `coordinator`, or stay in the inbox.
- **Untrusted text:** the notice never contains chat text or member names. The inbox quotes them, without control characters or account IDs of the usual bridges (QQ, Discord, Telegram, IRC, WeCom, WeChat, Signal, WhatsApp, Slack).
- **Sharing the account with a chat bot:** with `receipts = true`, posts carry `io.github.mkpoli.fish_say.relay`, and a direct reply that is taken gets a 📨 reaction carrying `io.github.mkpoli.fish_say.receipt`. The bot should wait 15 seconds for that reaction before answering such a reply, and stay out when it comes.
- **Handover from the chat bot:** for a message that is no reply to a post but goes on with it, the bot sends an event `io.github.mkpoli.fish_say.handover` holding `event_id` (the message) and `post_id`. Only the bot account's own event counts, for a message and a post in the same room, and never for a merge question or a counted vote. The listener reads the message from the server, queues it for the tab and answers with the same 📨 reaction. No reaction is sent when the tab is gone.
- **Issues for the chat bot:** with an `[issues]` table, the bot can send `io.github.mkpoli.fish_say.issue` holding `event_id` (the member's message), `repo`, `title` and `body`. The listener opens the issue with `gh` and answers with `io.github.mkpoli.fish_say.issue_state`: `opened` with `number` and `url`, `refused` with `why`, or `failed`. Only listed repositories are used, one issue for each message and repository. With `owner/name#number` as `repo` it writes a comment on that issue or pull request, open or closed; one message may name several, and only a locked talk is refused. Such a comment never counts as a note of a review. A text with the member's name, an account ID, a mail address, a local path or a key is refused, and `@` before a name is left out. There is no limit on how many are written. The same text for the same place is written once, and a second request gets the number of the first. When GitHub itself takes nothing more, a request waits as long as needed and is written by itself; after ten minutes the room gets `failed` with `waits`, `until` (milliseconds), `limit` (`github`) and `first`, which is true once an hour for a room. More than 20 requests for one message are taken for a loop of the bot and stopped, and the coordinator gets a line.
- **Changing issues for the chat bot:** with the same table, the bot can send `io.github.mkpoli.fish_say.issue_change` holding `event_id`, `change_id` (40 hex digits), `place` (`owner/repo#N`) and `act`: `edit` (`title`, `body`, `add_labels`, `remove_labels`), `close` (`reason`), `reopen` or `edit_comment` (`comment`, `body`). Title and text are changed only where the bot wrote them, which is read on GitHub each time; the lines under its text stay. Labels that start a program are left alone, and pull requests too, except the bot's own comments on them. The answer is `io.github.mkpoli.fish_say.issue_change_state` with `done` and the link, `refused` with the reason, or `failed` with `waits` while GitHub cannot be reached.
- **How far a job is:** with `[jobs]` enabled, a tab writes `fish-say job REPO#N "what is done, what comes next" --state running` (`waiting`, `running`, `ready`, `sent`, `stopped`). A job also begins with each issue opened for a member. The lines stand in the account data `io.github.mkpoli.fish_say.jobs`, with what GitHub says of the issue. For a line older than two hours the bot sends `io.github.mkpoli.fish_say.progress` holding `event_id` (the member's message) and `job` or `ref`; the listener asks the tab in its own words and answers with `io.github.mkpoli.fish_say.progress_state`: `asked` with `owner` (`working`, `idle`, `blocked`), then `answered` with `line`, `at` and `job_state`, or `silent` after ten minutes, or `gone` when the tab is closed. A line with an account, a path, a tab or an amount of money is refused.
- **Pages for the chat bot:** with a `[pages]` table, the bot can send `io.github.mkpoli.fish_say.page` holding `event_id` (the member's message), `page_id` (40 hex digits), `text`, `style`, `title`, `vertical` and `wrap`. The listener runs one fixed drawing program and answers with `io.github.mkpoli.fish_say.page_state`: `drawing`, then `done` with `url`, `w`, `h`, `size`, `missing` and `kanjivg`, or `failed` with `why` (`busy`, `limit`, `invalid`, `timeout`, `tool`, `upload`). The program runs in a systemd user unit without network, home folder or keys, for 60 seconds and 2 GB at most, one text at a time. A member gets 6 pages an hour and all together 30.
- **Our own pages for the chat bot:** with a `[looks]` table, the bot can send `io.github.mkpoli.fish_say.look` holding `event_id` (the member's message), `look_id` (40 hex digits), `url`, `picture`, `tables` (the picture is one sheet with all tables of the page, for chats) and `lang` (the language the page is asked for). The listener opens the page in a headless Chromium and answers with `io.github.mkpoli.fish_say.look_state`: `looking`, then `done` with `page`, `status`, `title`, `text`, `links`, `whole` and `chars` (and `url`, `w`, `h`, `size` of a picture, and with `tables` their number, 0 when there is none or they are too large and the picture shows the window instead), or `failed` with `why` (`limit`, `new`, `invalid`, `timeout`, `tool`, `upload`). Only open pages of the hosts in `fish_look.py` are read. Each request of a page is checked before it goes out: GET or HEAD, a listed host or one of our servers listed there, its public address, port 443. WebSockets, downloads and shared or service workers are refused, and cookies and storage are thrown away. The browser runs in a systemd user unit without home folder or keys, 65 seconds and 1500 MB at most, one page at a time. The others wait in line: they get `looking` with `ahead`, the number before them, and `looking` without it when their turn comes. The member must have spoken in a room at least three days before. After 40 pages for one message the rest gets `limit`, since a program is going round in a circle.

Settings are in the `[replies]` table of the config. `listen` needs `bot_user_id`, and a service reads the homeserver and token from the config file, since it does not see variables set in a shell. To run it as a user service:

```sh
mkdir -p ~/.config/systemd/user
cp fish-say-replies.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now fish-say-replies
```

## Reading the chat over

With a `[review]` table and the timer, everything said in the joined rooms is read by an agent: every three hours when there is something new, and the last day as a whole each morning.

```sh
fish-say review start --since "2027-01-02 15:41"   # once: where the reading begins
cp fish-say-review.service fish-say-review.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now fish-say-review.timer

fish-say review                     # how far each room is read, open batches, last good run
fish-say review show 12 --part 2    # one part of a batch, quoted
fish-say review message 3481        # one message whole, with its link
fish-say review found 3481 --title "The map names the wrong county" --repo my-site   # to the list of failures and its owner
fish-say review done 12 --note "R1 wrong county, failure 88. R2 asked again, answered." --nothing R3 R4

fish-say review tick --dry-run --since 6h --now    # a run that saves nothing and tells nobody
```

- **Collecting:** every ten minutes, forward from a stored position in each room, with no limit on the number of messages. A page and the position after it are written in one transaction, so a crash leaves neither a hole nor a second copy. A room that fails keeps its position and holds up no other. A room joined later begins at the last good run.
- **Telling:** one idle tab gets the number and size of the batch, and no word from the chat. Two hours later it is reminded, and two hours after that the next tab is told; a closed tab's batch goes on at once. Nothing new means no notice, and nothing is ever posted to a room.
- **Closing:** `done` is refused until every part was printed and the note names every room. An open batch is never dropped.
- **Watching:** the listener tells a coordinator once for each cause when no run has succeeded for an hour, a room has failed for an hour, or a batch has been open for twelve. The timer does the same for a listener that has stopped. A tab named in `[findings.owners]` or `[member_jobs.projects]` that has been gone for an hour is told as well, with its repositories.
- **Keeping:** the text lies in `~/.local/state/fish-say/review.db` for 30 days after it was read. What a member takes back is removed at the next run.

## Asking members about a merge

`fish-say ask-merge` posts one question with a picture, and the listener counts the answers. It needs a running listener with receipts on and a settings file, see [votes.example.toml](votes.example.toml).

```sh
fish-say ask-merge zh owner/site#12 --image before-after.png "What changes for a reader, in plain words"
fish-say asks                # open questions; `asks 3` shows one with its answers
fish-say merge-check 3       # right before the merge: repeats every condition and names the commit
fish-say settle 3 yes        # coordinator tab only: what the vote could not settle
fish-say settle 3 withdraw   # coordinator tab only: close a question nobody answered; it may be asked again
fish-say votes stop          # stops the whole thing; `votes start` resumes
```

- **Language:** the room's own. A room without one language takes four quoted sentences, in Chinese, Korean, Japanese and English. `--to NAME --lang ja` addresses one member in one language.
- **As a reply:** `--reply-to '$EVENT'` puts the question under an earlier message.
- **What counts:** a reply or a 👍 / 👎 reaction to the question or its picture, by account. A message in any room with questions that names the pull request (`#464`, `site#464` or its address) and says a plain yes or no counts too, for each one it names, when the number fits one open question. Mixed, conditional or asking, it does not count and is asked about once. Written before the listener started, it counts from the start. Fixed phrases are read as yes, no or yes with a change; with `consent_hours` set, an opinion in favour that is not quite a yes ("looks good", 「我覺得可以」) is known as well; anything else is unclear and is asked about once. No language model takes part.
- **Yes:** one member who has been in the rooms for `active_days` (`yes_needed`), with no open objection, and at once unless `objection_minutes` gives time for others to answer. An objection stays until its writer takes it back. An owner's answer decides at once.
- **The version:** the vote belongs to the commit shown. Merging the main branch keeps it; any other commit needs a new question.
- **An answer to an earlier posting:** when a question was asked again and only the main branch was merged in between, with the same added and removed lines, a yes, a no or an objection to the earlier posting counts for the new question. The time for objections runs from that answer, and `fish-say asks N` names the posting it was given to. When the change differs or could not be compared, the answer does not count and the coordinator is told.
- **The pull request:** open, from the same repository, without conflicts, checks passed with at least one test run among them (a workflow of the repository, not a review bot), review comments resolved, and reviewed by another account or by an author's comment such as `Independent review: Gemini, commit 1a2b3c4d, findings fixed`.
- **Bringing in the main branch:** a yes and a review stay valid when only the main branch was merged in and the change is the same, line for line. After a solved conflict the new commit needs its own review note, and a yes stays only when that same line also says `nothing visible changed since 1a2b3c4d`, with the commit the yes was given to. Otherwise the question is asked again.
- **Allowed unasked:** with `accounts` set, a member may allow any open pull request in a public repository of these accounts, in any public room: a plain line that names it (`#464和#471可以`), or a yes or 👍 under a post of the bot that asks about one. The listener merges the commit that stood there when it was said, answers under the message, and tells the tab to deploy. A number open in several repositories is asked back. An objection stops it, and it is not merged when it changed since. Repositories in `[by_hand]` are merged by their tab. Words in a quotation or in a forwarded record count for nothing.
- **Outside a vote:** repositories not listed, pull requests by somebody else, and paths about sign-in, permissions, secrets, billing, licences, migrations, deployment settings, CI or the chat bots.
- **The end:** when the pull request is merged or closed on GitHub, by whomever, its question ends as `merged` or `closed` within minutes. That is no vote and merges nothing. The question's post gets one line about it, by an edit that notifies nobody.
- **An opinion in favour:** with `consent_hours` set it decides like a yes once that many active hours have passed without an objection. An hour in which a member spoke in the room counts 1, a still one a quarter, and the quiet hours of the night nothing. Each later answer starts the time anew, and the merge keeps every other condition.
- **Silence:** no answer at all is never a yes. One reminder after a day, naming the question, once the room has been quiet for ten minutes (at most three hours late), then the coordinator tab.

Decisions are logged in `~/.local/state/fish-say/votes.jsonl`.

### Answers about data

A question that is not about a merge, such as whether two characters belong together, has no pull request to hold. The tab that asked writes down the answer that gives the direction, and the listener tells it when the same waiting time is over.

```sh
fish-say direction --room zh --event '$EVENT' --what "list the two apart"   # the member's answer
fish-say direction                # what waits, and for how long
fish-say direction 4              # one of them, with the command that shows what was said since
fish-say direction 4 --room zh --event '$LATER' --what "keep them together"   # a later answer changed it: the time runs anew
fish-say direction 4 --done       # applied; --drop when it will not be, or the owner decided
```

Nothing is judged or applied by the program: the tab reads what was said, answers an objection with evidence, and applies the direction itself.

## Work for chat members

With a `[member_jobs]` table, a request that the chat bot hands over (`io.github.mkpoli.fish_say.work`) starts a session of its own in a herdr tab. Accounts seen for 30 days start at once; other requests wait for `fish-say job-allow N yes`. Three run at a time and eight start in a day, and the rest wait in a queue that the member is told about.

The session has no shell and reads and writes only its own folder, which holds a copy of the committed files of the project. Everything else goes through the tools of `fish-say job-tools N`:

| Tool | What it does | Its limit |
|---|---|---|
| `request`, `messages` | the member's words, files and linked pages | that thread only; the program fetches every link itself, up to 20, never from `closed_hosts` or a private network |
| `progress` | the step shown to the member | a word from a fixed list; the program counts the pages and passes a step on every ten minutes at most |
| `search`, `fetch` | searches well-known sites, downloads a page, PDF or picture | `open_hosts` only |
| `picture`, `sheet` | enlarges a place, puts signs beside their cuts | drawn without network or files of this computer |
| `second_reading` | another model reads one picture | it sees that picture only |
| `finish` | hands the result to the project's tab | nothing goes to the chat |

The session cannot write to the chat. The tab that owns the project gets a notice, reads the result as a quote, checks it against the files and answers the member in its own words. A result that nobody has answered with for two hours goes to the coordinator. The result comes from strangers' files, so the tab runs nothing of it and follows nothing it says. List only projects whose files may be read by strangers, since a result can quote them.

```bash
fish-say member-jobs     # what runs and what waits
fish-say member-jobs 3   # one work with its steps
fish-say job-allow 3 yes # let a waiting one start
fish-say job-stop 3      # end one and close its tab
fish-say job-result 3    # read a result, as a quote; add a number for one of its drafts
fish-say job-answer 3 --checked 'pages 3 and 15' - < answer.txt
```

Try it with `posting = false` first: everything runs, no state is sent and no answer can be posted.

## A private inbox

`inbox-relay` follows one Matrix room in which a service account posts what people write to a site, such as contact forms and mail. Each new item goes to the owner through a message hub, once, and its number goes to a herdr tab.

```sh
inbox-relay run              # follow the room (see inbox-relay.service)
inbox-relay list             # items that are not finished
inbox-relay show 3           # read one from the room, quoted
inbox-relay done 3 < text    # tell the owner what became of it, with a draft reply if one is needed
inbox-relay say KEY "Title" < text
```

- **First start:** what is in the room counts as old and is not sent.
- **Hub down:** tried again after 1, 5, 15 and 60 minutes, then every hour. The event ID is the key at the hub, so a repeated request makes no second message while the hub remembers the first. After an outage of days that began with a lost answer, an item can come twice; it is never dropped.
- **Untrusted text:** the text of an item is never stored, logged or typed into a tab. Mail that the site held as likely spam arrives without a sound and is given to no agent.
- **Left open:** an item goes to the coordinator when the tab is closed or takes nothing for ten minutes. Until an agent opens it with `show`, it is offered again, to the coordinator first, after ten minutes and then every half hour; opened and not closed with `done`, it is named every two hours.

Settings: [inbox-relay.example.toml](inbox-relay.example.toml). Exit status 78 means that they are wrong.

## Testing

```sh
python3 -m unittest discover -s tests
```
