"""The signal record: ~/.local/share/grokbot-signals/signals.jsonl.

One JSON object per line:
    {"time": "2026-12-11T20:31:05+13:00", "kind": "done", "note": "...",
     "session": "<session id or empty>", "name": "<session name>",
     "cwd": "/path", "pid": 1234 or null, "source": "claude" | "app" | "user",
     "id": "<12 hex chars>"}
App signals that combine several events also carry
    "events": [{"kind": ..., "note": ..., "time": ...}, ...]

Writes use a single os.write() on a file descriptor opened with O_APPEND, so
two writers appending at the same moment can not interleave inside a line
(the kernel moves to end-of-file and writes the whole buffer atomically for a
regular local file).
"""

import json
import os
import re
import subprocess
import uuid
from datetime import datetime
from typing import List, Optional, Tuple

from . import paths

KNOWN_KINDS = ("done", "stuck", "needs-answer")
SOURCES = ("claude", "app", "user")
KIND_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,39}$")
MAX_NOTE = 2000


def now_iso() -> str:
    """Local time, ISO 8601 with UTC offset, e.g. 2026-12-11T20:31:05+13:00."""
    return datetime.now().astimezone().isoformat(timespec="seconds")


def make_signal(kind: str, note: str = "", session: str = "", cwd: str = "",
                pid: Optional[int] = None, source: str = "claude", name: str = "",
                time: Optional[str] = None, **extra) -> dict:
    if not KIND_RE.match(kind or ""):
        raise ValueError(f"bad kind {kind!r}: use a word of letters, digits, '-', '_' or '.'")
    if source not in SOURCES:
        raise ValueError(f"bad source {source!r}: one of {', '.join(SOURCES)}")
    note = " ".join((note or "").split())        # one line, collapsed whitespace
    if len(note) > MAX_NOTE:
        note = note[:MAX_NOTE - 1] + "…"
    sig = {
        "time": time or now_iso(),
        "kind": kind,
        "note": note,
        "session": session or "",
        "name": name or "",
        "cwd": cwd or "",
        "pid": int(pid) if pid else None,
        "source": source,
        "id": uuid.uuid4().hex[:12],
    }
    sig.update(extra)
    return sig


def append_signal(sig: dict, path=None) -> None:
    """Append one signal as one line with one O_APPEND write."""
    path = path or paths.signals_file()
    os.makedirs(os.path.dirname(str(path)), exist_ok=True)
    line = (json.dumps(sig, ensure_ascii=False, separators=(", ", ": ")) + "\n").encode("utf-8")
    fd = os.open(str(path), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        written = os.write(fd, line)
        if written != len(line):          # practically never for a small line
            raise OSError(f"short write to {path}: {written} of {len(line)} bytes")
    finally:
        os.close(fd)


def run_notify_command(sig: dict, command) -> Optional[subprocess.Popen]:
    """Start the optional notifyCommand with the signal JSON on stdin.

    command: a shell command string (run with /bin/sh -c) or an argv list.
    Runs detached and is not waited for, so a slow hook never delays the app
    or the Claude session calling grokbot-signal. Errors are swallowed (the line
    in signals.jsonl is the primary record); the caller may log them.
    """
    if not command:
        return None
    data = (json.dumps(sig, ensure_ascii=False) + "\n").encode("utf-8")
    try:
        proc = subprocess.Popen(
            command, shell=isinstance(command, str), stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True)
        proc.stdin.write(data)
        proc.stdin.close()
        return proc
    except (OSError, ValueError, TypeError):
        return None


def emit(sig: dict, config: Optional[dict] = None) -> Optional[subprocess.Popen]:
    """Record a signal and run the notify hook if configured. Returns the hook process."""
    append_signal(sig)
    if config and config.get("notifyCommand"):
        return run_notify_command(sig, config["notifyCommand"])
    return None


def read_signals(path=None, offset: int = 0) -> Tuple[List[dict], int]:
    """Signals from byte offset onwards, and the new offset.

    A trailing partial line (a write in progress) is left for the next call.
    If the file shrank (rotated by hand), reading restarts from 0.
    """
    path = path or paths.signals_file()
    try:
        size = os.path.getsize(path)
    except OSError:
        return [], 0
    if size < offset:
        offset = 0
    if size == offset:
        return [], offset
    with open(path, "rb") as f:
        f.seek(offset)
        data = f.read(size - offset)
    end = data.rfind(b"\n")
    if end < 0:
        return [], offset
    out = []
    for line in data[:end].splitlines():
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                out.append(obj)
        except ValueError:
            continue
    return out, offset + end + 1


def tail_signals(n: int = 50, path=None) -> List[dict]:
    """The last n signals (reads at most the last 1 MB of the file)."""
    path = path or paths.signals_file()
    try:
        size = os.path.getsize(path)
    except OSError:
        return []
    start = max(0, size - 1024 * 1024)
    # A line cut in half at `start` is not valid JSON and is skipped by read_signals.
    sigs, _ = read_signals(path, start)
    return sigs[-n:]
