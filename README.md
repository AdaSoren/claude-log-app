# Claude Log Viewer and Grok Bot signals

A small GTK 3 desktop app for Linux that

- lists the Claude Code sessions running here (and those that ended in the last 24 hours),
- shows the selected session's log in readable form and follows it as it grows,
- writes **signals** for the Grok Bots (the user's assistants) to `~/.local/share/grokbot-signals/signals.jsonl`
  when a headless job (`claude -p`) ends without saying it is done, waits for input or
  stalls, or when any session logs a watched error, so the user does not have to ping a bot by hand.

It also ships `grokbot-signal`, a command that Claude sessions (or the user) run to send a signal
themselves: `grokbot-signal done "summary"`.

Needs only what is already installed: Python 3, GTK 3 through PyGObject, and (for the
tray icon, optional) Ayatana AppIndicator.

## Start

```sh
cd claude-log-app
./claude-log-app
```

Options (`./claude-log-app --help`):

| option | what it does |
|---|---|
| `--hidden` | start hidden in the tray (for autostart) |
| `--select NAME_OR_ID` | select a session at start |
| `--tab logs\|signals\|settings` | tab to show at start |
| `--no-watch` | viewer only, no automatic signals |
| `--headless` | no window; only the watcher, printing each signal (needs no display) |
| `--claude-dir`, `--signals-dir`, `--config-dir`, `--state-dir` | use other folders (testing) |

The window minimises to the taskbar as usual. With the tray icon present, closing the
window hides it and the app keeps watching; use the tray menu's **Show** / **Quit**
(set `"closeToTray": false` to make closing quit). Only one copy of the app sends automatic
signals (a lock in the state folder); a second copy opens as a viewer and says so in its
status bar.

### Window

- **Logs** tab. Left: sessions with name, state (`busy` / `idle` from the session file,
  `busy (log)` / `idle (log)` when guessed from the log, `ended`), last activity and
  folder; hover for the full path, session id, pid and log path. Running sessions are on
  top; ended ones are grey. Right: the log of the selected session. Times are local
  time. It shows prompts, Claude's text, the commands it ran (`$ ...`, `Edit <file>`, ...),
  the first lines of tool results, and errors in red. It follows the log while
  you are at the bottom and stays put when you scroll up (**Go to end** jumps back). For
  big logs only the last 512 KB is loaded. **Raw JSON** shows the lines as JSON, each cut
  to 2000 characters.
- **Signals** tab: the latest signals, newest first. Hover a row for the full JSON.
- **Settings** tab: edits `config.json` in place. **Save** checks the JSON and the
  regexes and applies them at once.
- Bottom bar: **Check this run** and **Come look**, plus a note box. These write a signal
  with source `user` for the selected session (or with no session). They are a backup.

## Where files live

| path | what |
|---|---|
| `~/.claude/sessions/<pid>.json` | Claude Code's running sessions (read only) |
| `~/.claude/projects/<cwd, non-alphanumerics -> '-'>/<sessionId>.jsonl` | session logs (read only) |
| `~/.local/share/grokbot-signals/signals.jsonl` | **the signal record** (append only) |
| `~/.config/claude-log-app/config.json` | settings, created with defaults at first start |
| `~/.local/state/claude-log-app/state.json` | what has been signalled, sessions seen, log offsets |
| `~/.local/state/claude-log-app/watcher.lock` | held by the copy that sends automatic signals |
| `~/.local/bin/grokbot-signal` | launcher for `grokbot_signal.py` in this folder |

The app never writes into `~/.claude`.

Each location can be moved with an environment variable (used by the tests):
`CLAUDE_LOG_APP_CLAUDE_DIR`, `GROKBOT_SIGNALS_DIR`, `CLAUDE_LOG_APP_CONFIG_DIR`,
`CLAUDE_LOG_APP_STATE_DIR`. `CLAUDE_LOG_APP_NO_TRAY=1` turns the tray icon off.

## How sessions and logs are found

- **Running**: every `~/.claude/sessions/<pid>.json` whose process is alive. A session
  counts as alive when `/proc/<pid>` exists and is not a zombie, and when the file has
  `procStart`, it must equal the process start time (field 22 of `/proc/<pid>/stat`).
  That way a pid reused by another program does not count. No signal is ever sent to
  any process.
- **Log**: `~/.claude/projects/<cwd with every non-alphanumeric character replaced by
  '-'>/<sessionId>.jsonl`. If that file is missing, all project folders are searched
  for `<sessionId>.jsonl`. Some sessions have no log here. For example, the Rider (ACP)
  integration session showed none while it ran, so it is listed with "?" state.
- **Recently ended**: any `*.jsonl` in a project folder written in the last
  `endedSessionHours` (24). Sessions the app saw running keep their name. Others are
  shown by the first 8 characters of their id, and their folder comes from the log.

## Signals

### Format

One JSON object per line in `~/.local/share/grokbot-signals/signals.jsonl`:

```json
{"time": "2026-12-11T20:21:37+13:00", "kind": "ended", "note": "process ended without a done signal",
 "session": "11111111-aaaa-...", "name": "my-project-04",
 "cwd": "/home/user/projects/my-project", "pid": 1073649, "source": "app", "id": "57a2b8af026f"}
```

| field | meaning |
|---|---|
| `time` | local time, ISO 8601 with UTC offset |
| `kind` | `done`, `stuck`, `needs-answer` (from Claude); `ended`, `idle`, `stalled`, `pattern` (from the app); `check-run`, `come-look` (the user's buttons); or any custom word |
| `note` | one line of text (may be empty) |
| `session` | Claude Code session id, or `""` if unknown |
| `name` | session name as shown by Claude Code (e.g. `claude-log-app-30`), may be `""` |
| `cwd` | the session's working folder |
| `pid` | the session's process id, or `null` |
| `source` | `claude` (grokbot-signal from a session), `app` (automatic), `user` (the user) |
| `id` | random 12-hex-digit id of this signal |
| `events` | only on combined app signals: `[{"kind", "note", "time"}, ...]` |

Every write is a single `write()` of one whole line on a file opened with `O_APPEND`,
so several sessions can signal at the same time without mixing their lines. This was
tested with 40 writers at once. Readers should skip a line that does not parse; that
should never happen, but it costs nothing.

### grokbot-signal

```sh
grokbot-signal done "refactor committed, all tests pass"
grokbot-signal stuck "build fails twice with an unresolved symbol error"
grokbot-signal needs-answer "Keep the old API or remove it?"
grokbot-signal come-look "odd output in bench"   # any custom word works as kind
grokbot-signal done "..." --session <id>          # for another session
grokbot-signal --tail 20                          # show the last 20 signals
```

Inside a Claude Code session it fills in the session from `CLAUDE_CODE_SESSION_ID` (and
`CLAUDE_PID`), which Claude Code sets for its tools. Without those it walks up the
parent processes until it finds a pid listed in `~/.claude/sessions`. Source is then
`claude`. Outside any session it leaves `session` empty and uses source `user`
(override with `--source`). A note that starts with `-` needs `--` first:
`grokbot-signal stuck -- "-x flag broke"`.

Installed by `./install-grokbot-signal.sh` as `~/.local/bin/grokbot-signal`, a two-line
launcher that runs `grokbot_signal.py` from this folder. Re-run the script if the folder
moves.

Claude runs started with a restricted `--allowedTools` list (for example
`Bash(git:*) Bash(dotnet:*)`) also need `Bash(grokbot-signal:*)` in that list, or the call
is refused.

### Automatic signals (source "app")

The watcher runs every 3 s, while the window is open or hidden in the tray.

| kind | when | how it is detected |
|---|---|---|
| `ended` | a headless session's process ended and that session never wrote a `done` signal | A session seen alive (remembered in state.json, so this also works across app restarts) is no longer alive. The pid is re-checked in `/proc` directly, so a session file being rewritten never looks like an exit. |
| `idle` | a running headless session waits for input or permission for more than `idleSeconds` (120 s) | Claude Code 2.1.3xx writes `"status"` in the session file (`"busy"` while working) plus `statusUpdatedAt`. Any status other than `busy` counts as waiting since `statusUpdatedAt`. Session files with no status (older versions, IDE integrations) fall back to the log: if the last conversation entry is an assistant message with `stop_reason: "end_turn"` (or a Claude Code API error message), the turn is over and Claude is waiting. One signal per idle period. None if the session sent a signal of its own (`needs-answer`, `done`, ...) since it went idle. |
| `stalled` | a running, not-idle headless session's log has not grown for `stallSeconds` (900 s) | Log file size, checked every tick. The note includes the last readable line, usually the command that is still running. One signal per log size. A long build that prints nothing for 15 minutes also triggers it. |
| `pattern` | a new log line matches a watched pattern | New lines are rendered as in the viewer and tested against `watchPatterns`. Scanning starts at the end of the log the first time a session is seen, so old history never triggers, and the offset is kept across restarts. The same pattern in the same session fires at most once per `patternCooldownSeconds` (30 min), because API retries repeat the same error. |

**Headless jobs only** (`autoStateSignalsFor`, default `"headless"`): `ended`, `idle` and
`stalled` are sent only for headless jobs, i.e. `claude -p ...` run by a script or an
Agent SDK program. Interactive sessions (terminal `claude`, Rider and other IDE plugins)
get none of them, since closing or leaving those is normal. `pattern` signals, the
buttons and `grokbot-signal` still work for every session. How a session is classified:

- **interactive** first, if the process or one of its ancestors (up to 12 levels, read
  from `/proc/<pid>/cmdline`) is an IDE or ACP host: Rider / other JetBrains IDEs, VS Code,
  Cursor, or an Agent Client Protocol adapter such as `claude-acp`. Only the program names
  and paths of the first few arguments are checked, never prompt text. Rider's `claude-acp`
  runs Claude from `.../Rider.../acp-agents/claude-acp/.../claude --input-format stream-json`
  with entrypoint `sdk-ts` and no log, which used to look like an SDK job, so closing Rider
  sent `ended`;
- **interactive** also if Claude is driven over `--input-format stream-json` without `-p`
  (how IDE / ACP hosts and the Agent SDK talk to it), or the entrypoint is `sdk-ts`;
- **headless** if the process command line has a `-p` or `--print` argument, or the session
  file's or the log's `entrypoint` is `sdk-cli` (`claude -p`) or another `sdk*` value;
- **interactive** if the entrypoint is anything else (`cli` for the terminal, the IDE's own
  value);
- **unknown** if there is no entrypoint anywhere (e.g. an IDE session with no log). Unknown
  counts as not headless.

The session file's `kind` is `"interactive"` even for `claude -p`, so it is not used. The
result is stored as `mode` in the session's `seen` record in `state.json` while it runs
(re-checked on every pass while the process is alive, so sessions recorded by older rules
are corrected),
because the session file is deleted by the time the session's end is noticed. Records
from older versions without `mode` are classified from their log's entrypoint; with no
log either, they get no `ended` signal. Set `"autoStateSignalsFor": "all"` to get the
old behaviour (every session).

The default patterns only look at errors written by Claude Code itself (scope
`errors`: assistant messages flagged `isApiErrorMessage`, and `system` entries with
`subtype: api_error` or `level: error`), plus refused permissions in tool errors:

- usage or rate limit: `usage limit`, `rate limit`, `limit reached/exceeded`, `overloaded`, ...
- login problem: `Not logged in · Please run /login` (seen in a real log), `authentication`
- permission refused (scope `tool_errors`): `requested permissions to use`, `haven't granted it`

No real usage-limit message has been seen in the logs so far, so the limit
pattern is based on the wording Claude Code is known to use. Adjust it if a real one
slips through.

**De-duplication and combining**: every event has a key (`<sid>:ended`,
`<sid>:idle:<since>`, `<sid>:stalled:<size>`, `<sid>:pattern:<name>:<offset>`). A key is
stored in `state.json` once handled and is never signalled again, even after a
restart. A session's events are held for `combineSeconds` (60 s) from the first one and
then written as **one** line. Its `kind` is the most important part (ended > pattern >
stalled > idle), its note joins the parts, and `events` lists them. An event that
resolved during the hold is dropped instead: the session went busy again, the log grew,
or a `done` arrived. So an automatic signal reaches a bot up to about 60 s after the
event.

### notifyCommand (optional hook)

`signals.jsonl` is the primary record. To also push each new signal somewhere (for
example a webhook later), set `notifyCommand` in `~/.config/claude-log-app/config.json`.
It is a shell command string, or an argv list. It runs once per new signal line, with
that signal's JSON on stdin; held events that were combined give one call. It runs
detached and is not waited for. It runs for app signals, the manual buttons, and
`grokbot-signal` calls (grokbot-signal reads the same config). It is unset (`null`) by
default.

```json
"notifyCommand": "curl -s -m 10 -H 'Content-Type: application/json' --data-binary @- https://example.invalid/grokbot-hook"
```

```json
"notifyCommand": ["sh", "-c", "cat >> /tmp/grokbot-hook.log"]
```

### send_webhook.py (optional webhook sender)

`send_webhook.py` can be used as the `notifyCommand`. It POSTs the signal JSON
from stdin to a webhook URL and signs the request with HMAC-SHA256:

- the URL is read from the `GROKBOT_WEBHOOK_URL` environment variable, or from
  `~/.config/claude-log-app/webhook.url` if that is not set;
- the signing secret is read from `~/.config/claude-log-app/webhook.secret`;
- the signature is sent as `X-Grokbot-Signature: t=<timestamp>,v1=<hex>`;
- if the URL, the secret or the input is missing, it exits quietly without sending.

Keep the URL and secret files private (e.g. `chmod 600`); neither is part of this repo.

```json
"notifyCommand": ["/path/to/claude-log-app/send_webhook.py"]
```

#### Routing webhooks per bot

`send_webhook.py` can also send each signal to the Grok Bot that started the job.
A signal may carry `"bot"` (e.g. `"bot-a"`, `"bot-b"`):

- `grokbot-signal --bot bot-b done "..."`, or set `GROKBOT_BOT=bot-b` in the environment the
  Claude job is started with (the flag wins over the environment);
- the app reads `GROKBOT_BOT` from `/proc/<pid>/environ` of each running session and
  remembers it in the session's `seen` record, so automatic signals, including `ended`
  after the process is gone, and the buttons carry it too.

The routing lives in `~/.config/claude-log-app/config.json` (or in
`~/.config/claude-log-app/webhooks.json`, which takes precedence if it exists). The URLs
and secrets stay in your own config and secret files; nothing secret is in this repository:

```json
"webhooks": {
  "bot-a": {"url": "https://example.invalid/bot-a-webhook", "secretFile": "~/.config/claude-log-app/webhook.secret"},
  "bot-b": {"url": "https://example.invalid/bot-b-webhook", "secretFile": "~/.config/claude-log-app/webhook.secret"}
},
"webhookFolderRoutes": [
  {"contains": "project-a", "bot": "bot-a"},
  {"contains": "claude-log-app", "bot": "bot-a"},
  {"contains": "project-b", "bot": "bot-b"}
],
"defaultWebhookBot": "bot-a"
```

1. If the signal has `bot`, that bot's webhook is used (case-insensitive).
2. Otherwise the first `webhookFolderRoutes` entry whose `contains` is found in the
   signal's `cwd` (case-insensitive) picks the bot.
3. Otherwise `defaultWebhookBot`.

If the chosen bot has no `url` (missing or empty), nothing is sent. With no `webhooks`
section at all, the single webhook from `GROKBOT_WEBHOOK_URL` or
`~/.config/claude-log-app/webhook.url` is used. `send_webhook.py --dry-run` reads a signal
on stdin and prints which bot it would go to, without posting.

## config.json

Created with these defaults at first start. Times are in seconds.

| key | default | meaning |
|---|---|---|
| `idleSeconds` | 120 | waiting time before an `idle` signal |
| `stallSeconds` | 900 | unchanged-log time before a `stalled` signal |
| `combineSeconds` | 60 | hold / combine window per session |
| `patternCooldownSeconds` | 1800 | minimum gap between signals for the same pattern and session |
| `autoStateSignalsFor` | `"headless"` | which sessions get automatic `ended` / `idle` / `stalled` signals: `"headless"` (only `claude -p` / SDK jobs) or `"all"` (any other value counts as `"headless"`) |
| `endedSessionHours` | 24 | how long ended sessions stay listed |
| `refreshSeconds` | 3 | session list / watcher interval (applies after restart) |
| `closeToTray` | true | closing the window hides it to the tray (if there is one) |
| `notifyCommand` | null | see above |
| `watchPatterns` | 3 entries | `{"name", "pattern", "regex": bool, "scope": "errors" \| "tool_errors" \| "claude" \| "all", "enabled": bool}`; plain text patterns are case-insensitive |

## Menu entry and autostart

The `.desktop` file in this folder starts the app. Its `Exec`, `Icon` and `Path` lines use the placeholder
`/path/to/claude-log-app`; replace it with the folder where you cloned the repo
(`sed -i "s|/path/to/claude-log-app|$PWD|g" claude-log-app.desktop`). To add it to the Cinnamon menu:

```sh
cp claude-log-app.desktop ~/.local/share/applications/
```

To start it at login, hidden in the tray:

```sh
mkdir -p ~/.config/autostart
sed 's|^Exec=.*|& --hidden|' claude-log-app.desktop > ~/.config/autostart/claude-log-app.desktop
```

(or use Cinnamon's *Startup Applications* with the command
`/path/to/claude-log-app/claude-log-app --hidden`).
For autostart without the window, `./claude-log-app --headless` also works.

## Tests

```sh
python3 -m unittest discover -s tests -v
```

The tests use fake sessions in a temp folder. The fake "Claude process" is a `sleep`
started by the test, and the folders are redirected through the environment variables
above, so real sessions and the real signal file are never touched. The GUI smoke
test builds the real window without showing it, and is skipped without `DISPLAY`.

## Code

- `claude_log_app/paths.py`: locations and their environment overrides
- `claude_log_app/config.py`: config defaults, load and save
- `claude_log_app/signals.py`: signal format, `O_APPEND` writes, reading, notify hook
- `claude_log_app/sessions.py`: running and ended sessions, pid checks, log lookup, calling-session detection
- `claude_log_app/logformat.py`: JSONL entries to readable items, plus the turn state used for idle
- `claude_log_app/watcher.py`: automatic signals, de-duplication, combining, state
- `claude_log_app/gui.py`: window, tabs, tray icon
- `claude_log_app/main.py`: command line
- `grokbot_signal.py`: the `grokbot-signal` command
