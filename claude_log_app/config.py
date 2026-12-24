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
    # Build gate (~/.local/bin/dotnet-gated) low-RAM rule. Before a heavy dotnet
    # command (build/test/...) it waits while available RAM is below this many
    # MB, for at most this many seconds. 0 MB = never wait for RAM; 0 s = no
    # wait. dotnet-gated reads these from this file (unless DOTNET_GATED_MIN_MB /
    # DOTNET_GATED_MAX_WAIT_S are set in its environment) and re-reads them every
    # 5 s while it waits, so a change here unblocks a waiting build quickly.
    "dotnetGatedMinFreeRamMb": 2500,
    "dotnetGatedMaxRamWaitSeconds": 180,
    # Build cores: -m:<N> passed to heavy dotnet commands unless the command
    # itself gives -m / -maxCpuCount. 1..16 (this laptop: 10 cores, 16 threads).
    "dotnetGatedBuildCores": 2,
}

# Build-gate presets (the Background / Away toggle in the main window):
#   name -> (min free RAM MB, max RAM wait s, build cores)
GATE_KEYS = ("dotnetGatedMinFreeRamMb", "dotnetGatedMaxRamWaitSeconds", "dotnetGatedBuildCores")
GATE_PRESETS = {
    "background": (4000, 180, 2),
    "away": (1500, 60, 6),
}

# Integer settings clamped when loaded: key -> (default, min, max)
INT_LIMITS = {
    "dotnetGatedMinFreeRamMb": (2500, 0, 1_000_000),
    "dotnetGatedMaxRamWaitSeconds": (180, 0, 86_400),
    "dotnetGatedBuildCores": (2, 1, 16),
}


def clean_int(value, default: int, minimum: int, maximum: int) -> int:
    """int(value) clamped to minimum..maximum; the default for junk (or booleans)."""
    if isinstance(value, bool):
        return default
    try:
        if isinstance(value, float) and value != value:      # NaN
            return default
        n = int(float(value)) if isinstance(value, str) else int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(minimum, min(maximum, n))


def normalise(cfg: dict) -> dict:
    for key, (default, minimum, maximum) in INT_LIMITS.items():
        if key in cfg:
            cfg[key] = clean_int(cfg[key], default, minimum, maximum)
    return cfg


def gate_values(cfg: dict) -> tuple:
    """(min free RAM MB, max RAM wait s, build cores), defaults filled in."""
    vals = []
    for key in GATE_KEYS:
        default, minimum, maximum = INT_LIMITS[key]
        vals.append(clean_int(cfg.get(key, default), default, minimum, maximum))
    return tuple(vals)


def gate_preset(cfg: dict) -> str:
    """'background', 'away', or 'custom' if the three values match no preset."""
    vals = gate_values(cfg)
    for name, preset in GATE_PRESETS.items():
        if vals == tuple(preset):
            return name
    return "custom"


def apply_gate_preset(cfg: dict, name: str) -> dict:
    vals = GATE_PRESETS[name]
    for key, v in zip(GATE_KEYS, vals):
        cfg[key] = v
    return cfg


def update_gate_settings(**values) -> dict:
    """Change build-gate settings in the config file, keeping every other key
    (including ones this app does not know). Returns the saved settings."""
    cfg = load_config()
    err = cfg.pop("_error", None)
    if err:
        # Never overwrite a file that does not parse: the user's edits would be lost.
        raise ValueError(err)
    for key, v in values.items():
        if key not in GATE_KEYS:
            raise KeyError(key)
        cfg[key] = v
    normalise(cfg)
    save_config(cfg)
    return cfg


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
        normalise(cfg)
    except (OSError, ValueError) as e:
        cfg["_error"] = f"{path}: {e}"
    return cfg


def save_config(cfg: dict) -> None:
    """Write the config atomically (temp file + rename)."""
    path = paths.config_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    clean = normalise({k: v for k, v in cfg.items() if not k.startswith("_")})
    tmp = path.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(clean, f, indent=2)
        f.write("\n")
    os.replace(tmp, path)
