"""File locations.

Every location can be redirected with an environment variable so the app and
grokbot-signal can be tested against fake sessions in a temp directory without
touching the real ~/.claude or the real signal file:

    CLAUDE_LOG_APP_CLAUDE_DIR   default ~/.claude                       (read only)
    GROKBOT_SIGNALS_DIR           default ~/.local/share/grokbot-signals    (signals.jsonl)
    CLAUDE_LOG_APP_CONFIG_DIR   default ~/.config/claude-log-app        (config.json)
    CLAUDE_LOG_APP_STATE_DIR    default ~/.local/state/claude-log-app   (state.json, lock)

These are functions, not constants, so a change to the environment (for
example by a command-line option or a test) takes effect immediately.
"""

import os
from pathlib import Path


def _env_path(var: str, default: str) -> Path:
    value = os.environ.get(var)
    return Path(value if value else default).expanduser()


def claude_dir() -> Path:
    """Claude Code's own directory. The app only ever reads from it."""
    return _env_path("CLAUDE_LOG_APP_CLAUDE_DIR", "~/.claude")


def sessions_dir() -> Path:
    """~/.claude/sessions/<pid>.json: one file per running Claude Code process."""
    return claude_dir() / "sessions"


def projects_dir() -> Path:
    """~/.claude/projects/<mangled cwd>/<sessionId>.jsonl: the session logs."""
    return claude_dir() / "projects"


def signals_dir() -> Path:
    return _env_path("GROKBOT_SIGNALS_DIR", "~/.local/share/grokbot-signals")


def signals_file() -> Path:
    return signals_dir() / "signals.jsonl"


def config_dir() -> Path:
    return _env_path("CLAUDE_LOG_APP_CONFIG_DIR", "~/.config/claude-log-app")


def config_file() -> Path:
    return config_dir() / "config.json"


def state_dir() -> Path:
    return _env_path("CLAUDE_LOG_APP_STATE_DIR", "~/.local/state/claude-log-app")


def state_file() -> Path:
    """What the watcher has already sent and what it has seen (survives restarts)."""
    return state_dir() / "state.json"


def lock_file() -> Path:
    """Held by the one app instance that sends automatic signals."""
    return state_dir() / "watcher.lock"
