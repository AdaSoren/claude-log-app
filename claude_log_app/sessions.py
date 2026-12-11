"""Finding Claude Code sessions and their logs.

Running sessions
    Claude Code writes ~/.claude/sessions/<pid>.json while a process runs, e.g.
        {"pid": 1075599, "sessionId": "7f8d...", "cwd": "/path", "name": "x-30",
         "startedAt": 1796973004165, "procStart": "61792179",
         "status": "busy", "statusUpdatedAt": 1796973004508, ...}
    Older versions (and some IDE integrations) omit status/statusUpdatedAt.
    A file can outlive its process (crash), so a session only counts as running
    if /proc/<pid> exists AND, when procStart is given, field 22 of
    /proc/<pid>/stat (process start time in clock ticks) equals procStart.
    That guards against the pid having been reused by another program.
    Nothing here sends any signal to any process.

Logs
    ~/.claude/projects/<cwd with every non-alphanumeric character replaced by
    '-'>/<sessionId>.jsonl. If that exact file is missing (the session changed
    directory, or the name mangling differs), every project folder is searched
    for <sessionId>.jsonl.

Recently ended sessions
    Any log in ~/.claude/projects/*/ written within the last N hours (default 24)
    whose session is not running, plus sessions the watcher remembers seeing
    alive (those keep their name and pid).
"""

import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

from . import paths


@dataclass
class Session:
    session_id: str
    name: str = ""
    cwd: str = ""
    pid: Optional[int] = None
    running: bool = False
    status: str = ""              # "busy", "idle", ... from the session json; "" if unknown
    status_since: Optional[float] = None   # epoch seconds of the last status change
    started_at: Optional[float] = None     # epoch seconds
    log_path: Optional[Path] = None
    log_size: int = 0
    log_mtime: Optional[float] = None      # last write to the log = last activity
    kind: str = ""                # "interactive", ... from the session json
    raw: dict = field(default_factory=dict)

    @property
    def folder(self) -> str:
        return os.path.basename(self.cwd.rstrip("/")) if self.cwd else ""

    @property
    def display_name(self) -> str:
        return self.name or self.session_id[:8]

    @property
    def last_activity(self) -> Optional[float]:
        return self.log_mtime or self.status_since or self.started_at


def mangle_cwd(cwd: str) -> str:
    """Claude Code's project folder name for a working directory."""
    return re.sub(r"[^A-Za-z0-9]", "-", cwd)


def proc_start_ticks(pid: int) -> Optional[str]:
    """Process start time (field 22 of /proc/<pid>/stat) or None if no such process."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            data = f.read().decode("utf-8", "replace")
    except OSError:
        return None
    # The command name (field 2) is in parentheses and may contain spaces, so
    # split after the last ')'.
    rest = data[data.rfind(")") + 2:].split()
    # rest[0] is field 3 (state); field 22 is rest[19].
    if len(rest) < 20:
        return None
    if rest[0] in ("Z", "X"):       # zombie / dead: the process has ended
        return None
    return rest[19]


def pid_alive(pid: Optional[int], proc_start: Optional[str] = None) -> bool:
    """True if the process exists (and is the same process, when proc_start is known)."""
    if not pid:
        return False
    ticks = proc_start_ticks(int(pid))
    if ticks is None:
        return False
    if proc_start and str(proc_start) != ticks:
        return False
    return True


def parent_pid(pid: int) -> Optional[int]:
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            data = f.read().decode("utf-8", "replace")
        return int(data[data.rfind(")") + 2:].split()[1])
    except (OSError, ValueError, IndexError):
        return None


def _ms(value) -> Optional[float]:
    """Epoch milliseconds (as found in the session json) -> epoch seconds."""
    try:
        return float(value) / 1000.0 if value else None
    except (TypeError, ValueError):
        return None


def find_log(session_id: str, cwd: str = "") -> Optional[Path]:
    """Path of a session's .jsonl log, or None if it does not exist (yet)."""
    proj = paths.projects_dir()
    if cwd:
        p = proj / mangle_cwd(cwd) / f"{session_id}.jsonl"
        if p.exists():
            return p
        p = proj / cwd.replace("/", "-") / f"{session_id}.jsonl"
        if p.exists():
            return p
    try:
        for d in proj.iterdir():
            p = d / f"{session_id}.jsonl"
            if p.exists():
                return p
    except OSError:
        pass
    return None


def _stat_log(s: Session) -> None:
    if s.log_path is None:
        return
    try:
        st = s.log_path.stat()
        s.log_size, s.log_mtime = st.st_size, st.st_mtime
    except OSError:
        s.log_size, s.log_mtime = 0, None


def session_from_json(data: dict) -> Optional[Session]:
    sid = data.get("sessionId")
    if not sid:
        return None
    pid = data.get("pid")
    s = Session(
        session_id=sid,
        name=data.get("name") or "",
        cwd=data.get("cwd") or "",
        pid=int(pid) if pid else None,
        status=data.get("status") or "",
        status_since=_ms(data.get("statusUpdatedAt")),
        started_at=_ms(data.get("startedAt")),
        kind=data.get("kind") or "",
        raw=data,
    )
    s.running = pid_alive(s.pid, data.get("procStart"))
    return s


def read_session_files() -> Dict[str, Session]:
    """All sessions listed in ~/.claude/sessions (running or not), by session id."""
    out: Dict[str, Session] = {}
    try:
        files = list(paths.sessions_dir().glob("*.json"))
    except OSError:
        return out
    for f in files:
        try:
            with open(f, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            continue          # file being rewritten right now; next refresh will get it
        if not isinstance(data, dict):
            continue
        s = session_from_json(data)
        if s is None:
            continue
        old = out.get(s.session_id)
        if old is None or (s.running and not old.running):
            out[s.session_id] = s
    return out


def running_sessions() -> Dict[str, Session]:
    """Running sessions only, with their log located and stat'ed."""
    out = {sid: s for sid, s in read_session_files().items() if s.running}
    for s in out.values():
        s.log_path = find_log(s.session_id, s.cwd)
        _stat_log(s)
    return out


# cwd of a log, read from its first entries; cached by path because logs only grow.
_cwd_cache: Dict[str, str] = {}


def log_cwd(path: Path) -> str:
    key = str(path)
    if key in _cwd_cache:
        return _cwd_cache[key]
    cwd = ""
    try:
        with open(path, "rb") as f:
            head = f.read(256 * 1024)
        for line in head.splitlines():
            if b'"cwd"' not in line:
                continue
            try:
                cwd = json.loads(line).get("cwd") or ""
            except ValueError:
                continue
            if cwd:
                break
    except OSError:
        pass
    if cwd:
        _cwd_cache[key] = cwd
    return cwd


# ---------------------------------------------------------------- headless or not
# Claude Code records how it was started in "entrypoint": "cli" for the
# interactive terminal UI, "sdk-cli" for `claude -p` / `--print` (headless,
# usually run by a script), other "sdk-*" values for Agent SDK programs, and
# IDE integrations use their own value (or write no log at all). The session
# json's "kind" says "interactive" even for `claude -p`, so it is not used.

HEADLESS = "headless"
INTERACTIVE = "interactive"
_PRINT_FLAGS = ("-p", "--print")

# entrypoint of a log, from its first entries; cached by path once found.
_entrypoint_cache: Dict[str, str] = {}


def entrypoint_mode(entrypoint: str) -> str:
    """HEADLESS / INTERACTIVE for a known entrypoint value, "" if empty."""
    if not entrypoint:
        return ""
    return HEADLESS if entrypoint.startswith("sdk") else INTERACTIVE


def log_entrypoint(path) -> str:
    """The "entrypoint" written in a log's entries, or "" if none / no log."""
    if not path:
        return ""
    key = str(path)
    if key in _entrypoint_cache:
        return _entrypoint_cache[key]
    ep = ""
    try:
        with open(path, "rb") as f:
            head = f.read(256 * 1024)
        for line in head.splitlines():
            if b'"entrypoint"' not in line:
                continue
            try:
                ep = json.loads(line).get("entrypoint") or ""
            except (ValueError, AttributeError):
                continue
            if ep:
                break
    except OSError:
        pass
    if ep:
        _entrypoint_cache[key] = ep
    return ep


def cmdline_has_print(pid: Optional[int]) -> bool:
    """True if /proc/<pid>/cmdline has -p or --print as an argument (read only)."""
    if not pid:
        return False
    try:
        with open(f"/proc/{int(pid)}/cmdline", "rb") as f:
            args = f.read().split(b"\0")
    except (OSError, ValueError):
        return False
    return any(a.decode("utf-8", "replace") in _PRINT_FLAGS for a in args[1:])


def read_cmdline(pid: Optional[int]) -> List[str]:
    """Arguments of /proc/<pid>/cmdline (read only), [] if unreadable."""
    if not pid:
        return []
    try:
        with open(f"/proc/{int(pid)}/cmdline", "rb") as f:
            raw = f.read()
    except (OSError, ValueError):
        return []
    return [a.decode("utf-8", "replace") for a in raw.split(b"\0") if a != b""]


def proc_env(pid: Optional[int], name: str) -> str:
    """One variable from /proc/<pid>/environ (read only), "" if missing or unreadable."""
    if not pid:
        return ""
    try:
        with open(f"/proc/{int(pid)}/environ", "rb") as f:
            raw = f.read()
    except (OSError, ValueError):        # includes PermissionError / FileNotFoundError
        return ""
    prefix = name.encode() + b"="
    for item in raw.split(b"\0"):
        if item.startswith(prefix):
            return item[len(prefix):].decode("utf-8", "replace")
    return ""


def proc_bot(pid: Optional[int]) -> str:
    """The Grok Bot that started this Claude process: GROKBOT_BOT in its environment."""
    return proc_env(pid, "GROKBOT_BOT").strip().lower()


# Programs that host an interactive Claude session: IDE integrations (Rider and other
# JetBrains IDEs, VS Code, Cursor) and Agent Client Protocol adapters (claude-acp).
# Matched against the program path / name of the process and its ancestors only,
# never against prompt text.
_IDE_HOST_RE = re.compile(
    r"(^|[/\\ ._-])(jetbrains|rider|idea|intellij|pycharm|webstorm|goland|clion|phpstorm|"
    r"rubymine|datagrip|vscode|vscode-server|cursor|acp)([/\\ ._-]|$)"
    r"|claude-acp|agent-acp|agentclientprotocol|claude-code-acp|\.vscode|vscode-",
    re.I)
_MAX_PROGRAM_ARG = 256     # longer arguments are prompt text or JSON settings


def _looks_like_ide_host(args: List[str]) -> bool:
    for a in args[:4]:
        if not a or len(a) > _MAX_PROGRAM_ARG or "\n" in a or a.startswith("-"):
            continue
        if _IDE_HOST_RE.search(a):
            return True
    return False


def ide_hosted(pid: Optional[int], max_depth: int = 12) -> bool:
    """True if the process or one of its ancestors is an IDE / ACP host.

    Rider starts Claude through claude-agent-acp (node), whose Claude runs from
    .../Rider.../acp-agents/claude-acp/.../claude with --input-format stream-json
    and entrypoint "sdk-ts", so it looks like an SDK job otherwise.
    """
    if not pid:
        return False
    cur = int(pid)
    for _ in range(max_depth):
        if cur <= 1:
            return False
        if _looks_like_ide_host(read_cmdline(cur)):
            return True
        parent = parent_pid(cur)
        if not parent or parent == cur:
            return False
        cur = parent
    return False


def _arg_value(args: List[str], flag: str) -> str:
    for i, a in enumerate(args):
        if a == flag and i + 1 < len(args):
            return args[i + 1]
        if a.startswith(flag + "="):
            return a[len(flag) + 1:]
    return ""


def acp_style_cmdline(pid: Optional[int]) -> bool:
    """True for a Claude driven over a stream-json protocol without -p, as IDE/ACP
    hosts and the Agent SDK do (not a plain `claude -p` job)."""
    args = read_cmdline(pid)
    if not args:
        return False
    if any(a in _PRINT_FLAGS for a in args[1:]):
        return False
    return _arg_value(args[1:], "--input-format") == "stream-json"


def classify(s: Session) -> str:
    """HEADLESS, INTERACTIVE, or "" (unknown) for a running session.

    Interactive first: the process or an ancestor is an IDE / ACP host (Rider,
    JetBrains, VS Code, Cursor, claude-acp), or it is driven over stream-json
    input without -p (IDE/ACP/SDK protocol), or its entrypoint is "sdk-ts"
    (Claude Agent SDK, which is how the IDE adapters run Claude).
    Headless: -p / --print on the command line, or entrypoint "sdk-cli"
    (`claude -p`) in the session json or the log.
    Interactive: any other entrypoint ("cli", IDE values). Unknown: nothing known.
    """
    if ide_hosted(s.pid) or acp_style_cmdline(s.pid):
        return INTERACTIVE
    json_ep = (s.raw.get("entrypoint") or "").strip()
    log_ep = log_entrypoint(s.log_path).strip()
    if "sdk-ts" in (json_ep, log_ep):
        return INTERACTIVE
    json_mode = entrypoint_mode(json_ep)
    if json_mode == HEADLESS or cmdline_has_print(s.pid):
        return HEADLESS
    log_mode = entrypoint_mode(log_ep)
    if log_mode == HEADLESS:
        return HEADLESS
    return json_mode or log_mode


def list_sessions(ended_hours: float = 24, remembered: Optional[dict] = None,
                  now: Optional[float] = None,
                  running: Optional[Dict[str, Session]] = None) -> Dict[str, Session]:
    """Running sessions plus sessions whose log was written in the last ended_hours.

    remembered: {session_id: {"name", "cwd", "pid", "startedAt"}} from the
    watcher state, so ended sessions keep the name they had while running.
    running: result of running_sessions() if the caller already has it.
    """
    now = now or time.time()
    out = dict(running) if running is not None else running_sessions()
    cutoff = now - ended_hours * 3600
    try:
        project_dirs = [d for d in paths.projects_dir().iterdir() if d.is_dir()]
    except OSError:
        project_dirs = []
    for d in project_dirs:
        try:
            logs = list(d.glob("*.jsonl"))
        except OSError:
            continue
        for p in logs:
            sid = p.stem
            if sid in out:
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            if st.st_mtime < cutoff:
                continue
            mem = (remembered or {}).get(sid, {})
            s = Session(session_id=sid, name=mem.get("name", ""),
                        cwd=mem.get("cwd") or log_cwd(p), pid=mem.get("pid"),
                        started_at=mem.get("startedAt"), running=False,
                        log_path=p, log_size=st.st_size, log_mtime=st.st_mtime)
            out[sid] = s
    return out


def find_calling_session(environ=None, start_pid: Optional[int] = None) -> Optional[Session]:
    """The Claude Code session that (indirectly) started this process, if any.

    1. CLAUDE_CODE_SESSION_ID (set by Claude Code for its tools) and CLAUDE_PID.
    2. Otherwise walk up the parent processes until one has a
       ~/.claude/sessions/<pid>.json file.
    """
    environ = os.environ if environ is None else environ
    files = read_session_files()
    sid = environ.get("CLAUDE_CODE_SESSION_ID", "")
    if sid:
        s = files.get(sid)
        if s is None:
            pid = environ.get("CLAUDE_PID", "")
            s = Session(session_id=sid, pid=int(pid) if pid.isdigit() else None)
        return s
    by_pid = {s.pid: s for s in files.values() if s.pid}
    pid = start_pid or os.getppid()
    for _ in range(64):              # bounded walk; pid 1 ends it anyway
        if not pid or pid <= 1:
            break
        if pid in by_pid:
            return by_pid[pid]
        pid = parent_pid(pid)
    return None
