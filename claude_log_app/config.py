"""Configuration file ~/.config/claude-log-app/config.json.

The file is created with the defaults below the first time the app starts.
Missing keys fall back to the defaults, so an old or hand-trimmed file keeps
working. The app's Settings tab edits the same file.
"""

import copy
import json
import os

from . import paths

# Watched patterns. Each entry:
#   name    - short label used in the signal note
#   pattern - plain text (case-insensitive substring) or, with "regex": true,
#             a Python regular expression
#   scope   - which rendered log text to test:
#               "errors"      API error messages written by Claude Code itself
#                             (synthetic assistant messages flagged
#                             isApiErrorMessage, and system entries with
#                             level "error")
#               "tool_errors" tool results flagged is_error
#               "claude"      Claude's own text replies
#               "all"         everything readable (text, commands, results)
#   enabled - optional, default true
#
# The defaults are deliberately narrow so the Grok Bots are not pinged by, say, a grep
# whose output happens to contain the words "rate limit".
DEFAULT_PATTERNS = [
    {
        "name": "usage or rate limit",
        "pattern": r"(?i)(usage|rate|session|weekly|5-hour)[ -]?limit|limit (reached|exceeded)|out of (extra )?usage|overloaded",
        "regex": True,
        "scope": "errors",
    },
    {
        "name": "login problem",
        "pattern": r"(?i)not logged in|please run /login|authentication",
        "regex": True,
        "scope": "errors",
    },
    {
        "name": "permission refused",
        "pattern": r"(?i)requested permissions? to use|haven't granted it|permission (was |has been )?denied by (the )?user",
        "regex": True,
        "scope": "tool_errors",
    },
]

DEFAULT_CONFIG = {
    # Seconds a running session must sit idle / waiting before an "idle" signal.
    "idleSeconds": 120,
    # Seconds a busy session's log may stay unchanged before a "stalled" signal.
    "stallSeconds": 900,
    # App signals for one session that arrive within this many seconds of the
    # first are combined into one line.
    "combineSeconds": 60,
    # The same watched pattern in the same session is signalled at most once
    # per this many seconds (API retries repeat the same error many times).
    "patternCooldownSeconds": 1800,
    # Which sessions get the automatic "ended", "idle" and "stalled" signals:
    #   "headless" - only headless jobs (`claude -p` / --print, Agent SDK);
    #                interactive terminal and IDE (e.g. Rider) sessions get none
    #   "all"      - every session (the behaviour before this setting existed)
    # Watched-pattern signals, the buttons and grokbot-signal always work.
    "autoStateSignalsFor": "headless",
    # Ended sessions stay in the list this long (by last log write).
    "endedSessionHours": 24,
    # Session list refresh and watcher tick.
    "refreshSeconds": 3,
    # Closing the window hides it to the tray icon (when a tray icon is
    # available) so watching continues. false = closing quits.
    "closeToTray": True,
    # Optional hook: a shell command (string) or argv list run once per new
    # signal with the signal JSON on stdin. null = off.
    "notifyCommand": None,
    "watchPatterns": DEFAULT_PATTERNS,
}


def load_config(create: bool = False) -> dict:
    """Return the configuration merged over the defaults.

    create=True writes the default file if none exists (the app does this so
    the user can find and edit it; grokbot-signal never creates it).
    A broken file is reported through the "_error" key instead of raising, so
    a typo never stops signals from being written.
    """
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    path = paths.config_file()
    if not path.exists():
        if create:
            save_config(cfg)
        return cfg
    try:
        with open(path, encoding="utf-8") as f:
            user = json.load(f)
        if not isinstance(user, dict):
            raise ValueError("top level must be a JSON object")
        cfg.update(user)
    except (OSError, ValueError) as e:
        cfg["_error"] = f"{path}: {e}"
    return cfg


def save_config(cfg: dict) -> None:
    """Write the config atomically (temp file + rename)."""
    path = paths.config_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    clean = {k: v for k, v in cfg.items() if not k.startswith("_")}
    tmp = path.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(clean, f, indent=2)
        f.write("\n")
    os.replace(tmp, path)
