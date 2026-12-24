"""Automatic signals (source "app").

Every tick (default every 3 s) the watcher:

1. Lists running sessions (~/.claude/sessions/<pid>.json with a live pid).
2. ENDED: a session it saw alive is gone (its pid is dead or reused; checked
   directly against /proc, not just by the json file missing, so a json file
   being rewritten never looks like an exit). Signalled unless that session
   recorded a "done" signal itself.
3. IDLE (waiting for input or permission): Claude Code 2.1.3xx keeps
   "status" in the session json ("busy" while working) with
   "statusUpdatedAt". Any other status (e.g. "idle") counts as waiting since
   statusUpdatedAt. Sessions whose json has no status (older versions, IDE
   integrations) fall back to the log: the last conversation entry being an
   assistant message with stop_reason "end_turn" (or an API error message)
   means the turn is over and Claude waits for the user. Signalled after
   idleSeconds (default 120 s), once per idle period, and not if the session
   itself sent a signal (done / needs-answer / stuck ...) since it went idle.
4. STALLED: a running session that is not idle and whose log size has not
   changed for stallSeconds (default 900 s). Once per log size.
   A busy session whose process tree is in a wait state (waiting on the
   build lock, paused for low RAM by dotnet-gated, or waiting on a
   grokbot-gui-ask popup; see procusage.wait_states) is not stalled: no
   stalled signal while it waits, and the stall clock restarts afterwards.
5. PATTERN: new log lines are rendered (see logformat) and tested against the
   watched patterns in the config. The scan starts at the end of the log the
   first time a session is seen (history is never signalled) and the byte
   offset is remembered across restarts. The same pattern in the same session
   is signalled at most once per patternCooldownSeconds.

Headless only (autoStateSignalsFor, default "headless")
    ENDED, IDLE and STALLED are only sent for headless jobs (`claude -p`,
    Agent SDK), see sessions.classify(). Interactive sessions (terminal
    `claude`, IDE plugins such as Rider's) and sessions that cannot be
    classified get none of them. The classification is stored as "mode" in the
    session's "seen" record while it runs, because the session json is gone
    by the time ENDED is detected. PATTERN signals, the GUI buttons and
    grokbot-signal are not affected. "all" restores signals for every session.

De-duplication and combining
    Every event has a key (e.g. "<sid>:ended", "<sid>:idle:<idle since>",
    "<sid>:stalled:<log size>", "<sid>:pattern:<name>:<offset>"). Keys are
    stored in state.json once handled and never signalled again, including
    after a restart. Events for one session are held for combineSeconds
    (default 60 s) from the first one and then written as ONE signal; its
    "events" list holds the parts. Events that resolved during the hold
    (session went busy again, log grew, "done" arrived) are dropped.
    The pending hold is stored in state.json too, so a restart does not lose it.
"""

import fcntl
import json
import os
import re
import time
from datetime import datetime
from typing import Dict, List, Optional

from . import logformat, paths, procusage, sessions, signals

# Which event kind names a combined signal (first match in this order wins).
KIND_PRIORITY = ["ended", "pattern", "stalled", "idle"]
# Session-state kinds; limited to headless sessions unless autoStateSignalsFor is "all".
STATE_KINDS = ("ended", "idle", "stalled")

INITIAL_TAIL = 256 * 1024        # bytes read to learn the turn state of a new session
MAX_SCAN_GAP = 2 * 1024 * 1024   # never pattern-scan more than this in one go


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")


def fmt_age(seconds: float) -> str:
    seconds = int(seconds)
    if seconds < 120:
        return f"{seconds} s"
    if seconds < 7200:
        return f"{seconds // 60} min"
    return f"{seconds / 3600:.1f} h"


class LogTracker:
    """Follows one session's log for the watcher (in memory only)."""

    def __init__(self, path, offset: Optional[int], now: float):
        self.path = path
        self.turn = None            # "end_turn" | "working" | None
        self.turn_ts = None
        self.last_text = ""         # last readable item, for signal notes
        self.size = 0
        self.size_changed_at = now
        try:
            st = os.stat(path)
            self.size = st.st_size
            self.size_changed_at = st.st_mtime
        except OSError:
            pass
        # Learn the current turn state from the tail, without pattern matching.
        start = max(0, self.size - INITIAL_TAIL)
        for _, line in self._read(start, self.size):
            self._note_line(line)
        if offset is None or offset > self.size:
            offset = self.size      # first sight: do not signal on history
        self.offset = max(offset, self.size - MAX_SCAN_GAP)

    def _read(self, start: int, end: int):
        """(offset_after_line, line) for complete lines in [start, end)."""
        if end <= start:
            return []
        try:
            with open(self.path, "rb") as f:
                f.seek(start)
                data = f.read(end - start)
        except OSError:
            return []
        out = []
        pos = start
        last_nl = data.rfind(b"\n")
        if last_nl < 0:
            return []
        for line in data[:last_nl + 1].split(b"\n")[:-1]:
            pos += len(line) + 1
            out.append((pos, line))
        return out

    def _note_line(self, line: bytes):
        """Update turn state and last text from a line; returns its rendered items."""
        try:
            obj = json.loads(line)
        except ValueError:
            return []
        st = logformat.turn_state(obj)
        if st:
            self.turn, ts = st
            self.turn_ts = ts or time.time()
        items = logformat.render_entry(obj)
        if items and items[-1].text:
            self.last_text = items[-1].text.splitlines()[0][:160]
        return items

    def poll(self, now: float):
        """Read new complete lines. Returns [(offset_after_line, rendered items)]."""
        try:
            size = os.path.getsize(self.path)
        except OSError:
            return []
        if size != self.size:
            self.size = size
            self.size_changed_at = now
        if size < self.offset:          # truncated / replaced: start over at the end
            self.offset = size
            return []
        new = []
        for pos, line in self._read(self.offset, size):
            self.offset = pos
            new.append((pos, self._note_line(line)))
        return new


class Watcher:
    def __init__(self, config: dict, clock=time.time):
        self.cfg = config
        self.clock = clock
        self.state = self._load_state()
        self.trackers: Dict[str, LogTracker] = {}
        self.running: Dict[str, sessions.Session] = {}
        self.own_signals: Dict[str, List[tuple]] = {}   # sid -> [(kind, epoch, source)]
        self.sig_offset = 0
        self.hook_procs = []
        self.errors: List[str] = []
        self.dirty = False
        self.lock_fd = None
        self._patterns = None
        self._status_seen = {}     # sid -> ((status, sid), first seen) for files without times
        self.wait_states = {}      # pid -> wait state, refreshed every tick
        self._read_existing_signals()

    # ------------------------------------------------------------ locking
    def acquire_lock(self) -> bool:
        """Only one watcher may send app signals. False if another app holds it."""
        paths.state_dir().mkdir(parents=True, exist_ok=True)
        fd = os.open(str(paths.lock_file()), os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
        self.lock_fd = fd
        return True

    # ------------------------------------------------------------ state
    def _load_state(self) -> dict:
        st = {}
        try:
            with open(paths.state_file(), encoding="utf-8") as f:
                st = json.load(f)
        except (OSError, ValueError):
            st = {}
        for k in ("sent", "seen", "offsets", "pattern_last", "pending"):
            if not isinstance(st.get(k), dict):
                st[k] = {}
        st["version"] = 1
        return st

    def save_state(self) -> None:
        if not self.dirty:
            return
        path = paths.state_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.state, f)
        os.replace(tmp, path)
        self.dirty = False

    def _prune(self, now: float) -> None:
        month = now - 30 * 86400
        week = now - 7 * 86400
        sent = self.state["sent"]
        for k in [k for k, t in sent.items() if t < month]:
            del sent[k]
            self.dirty = True
        seen = self.state["seen"]
        for sid in [s for s, v in seen.items() if not v.get("alive") and v.get("ended_at", 0) < week]:
            del seen[sid]
            self.state["offsets"].pop(sid, None)
            self.dirty = True
        pl = self.state["pattern_last"]
        for k in [k for k, t in pl.items() if t < week]:
            del pl[k]
            self.dirty = True

    # ------------------------------------------------------------ own signals
    def _read_existing_signals(self) -> None:
        """Load recent signals so a "done" sent before the app started still counts."""
        path = paths.signals_file()
        try:
            size = os.path.getsize(path)
        except OSError:
            size = 0
        self.sig_offset = max(0, size - 2 * 1024 * 1024)
        self._read_new_signals()

    def _read_new_signals(self) -> List[dict]:
        new, self.sig_offset = signals.read_signals(paths.signals_file(), self.sig_offset)
        for s in new:
            sid = s.get("session")
            if not sid or s.get("source") == "app":
                continue
            ts = logformat.parse_ts(s.get("time")) or self.clock()
            self.own_signals.setdefault(sid, []).append((s.get("kind"), ts, s.get("source")))
        return new

    def has_own_signal(self, sid: str, kinds=None, since: float = 0) -> bool:
        for kind, ts, _src in self.own_signals.get(sid, []):
            if ts >= since and (kinds is None or kind in kinds):
                return True
        return False

    # ------------------------------------------------------------ patterns
    def patterns(self):
        """Compiled watched patterns: [(name, compiled regex, scope)]."""
        if self._patterns is None:
            out = []
            for i, p in enumerate(self.cfg.get("watchPatterns") or []):
                if not isinstance(p, dict) or not p.get("pattern") or p.get("enabled") is False:
                    continue
                name = p.get("name") or p["pattern"][:40]
                try:
                    rx = re.compile(p["pattern"]) if p.get("regex") else re.compile(re.escape(p["pattern"]), re.I)
                except re.error as e:
                    self.errors.append(f"watch pattern {name!r}: {e}")
                    continue
                out.append((name, rx, p.get("scope") or "all"))
            self._patterns = out
        return self._patterns

    def set_config(self, cfg: dict) -> None:
        self.cfg = cfg
        self._patterns = None

    # ------------------------------------------------------------ headless filter
    def _state_signals_wanted(self, sid: str) -> bool:
        """May this session get automatic ended / idle / stalled signals?

        autoStateSignalsFor "all": every session. Anything else (default
        "headless"): only sessions known to be headless (`claude -p`, SDK).
        Seen records from before the "mode" field existed are classified from
        their log's entrypoint; with no log either they count as not headless.
        """
        if self.cfg.get("autoStateSignalsFor", "headless") == "all":
            return True
        rec = self.state["seen"].get(sid) or {}
        mode = rec.get("mode")
        if mode is None:                         # legacy record
            mode = sessions.entrypoint_mode(sessions.log_entrypoint(rec.get("log") or ""))
        return mode == sessions.HEADLESS

    # ------------------------------------------------------------ events
    def _add_event(self, s: sessions.Session, kind: str, key: str, note: str, now: float) -> None:
        if key in self.state["sent"]:
            return
        pend = self.state["pending"].setdefault(s.session_id, {
            "first": now, "events": [],
            "info": {"name": s.name, "cwd": s.cwd, "pid": s.pid,
                     "bot": (self.state["seen"].get(s.session_id) or {}).get("bot", "")}})
        if any(e["key"] == key for e in pend["events"]):
            return
        pend["events"].append({"kind": kind, "key": key, "note": note, "time": iso(now)})
        self.dirty = True

    def _still_valid(self, sid: str, ev: dict, now: float) -> bool:
        """Drop held events that resolved themselves before they were sent."""
        kind = ev["kind"]
        if kind in STATE_KINDS and not self._state_signals_wanted(sid):
            return False             # e.g. held before an upgrade or a config change
        if kind == "ended":
            return not self.has_own_signal(sid, kinds=("done",))
        s = self.running.get(sid)
        if kind == "idle":
            if s is None:
                return False         # it ended instead; the ended event covers it
            since = self._idle_since(s)
            if since is None:
                return False         # busy again
            return not self.has_own_signal(sid, since=since - 30)
        if kind == "stalled":
            tr = self.trackers.get(sid)
            return s is not None and tr is not None and ev["key"].endswith(f":{tr.size}")
        return True

    def _flush(self, now: float) -> List[dict]:
        out = []
        hold = float(self.cfg.get("combineSeconds", 60))
        for sid in list(self.state["pending"]):
            pend = self.state["pending"][sid]
            if now - pend["first"] < hold:
                continue
            del self.state["pending"][sid]
            self.dirty = True
            events = []
            for ev in pend["events"]:
                self.state["sent"][ev["key"]] = now      # handled, sent or not
                if self._still_valid(sid, ev, now):
                    events.append(ev)
            if not events:
                continue
            kind = next(k for k in KIND_PRIORITY + [events[0]["kind"]]
                        if any(e["kind"] == k for e in events))
            note = "; ".join(e["note"] for e in events)
            info = pend["info"]
            extra = {"events": [{k: e[k] for k in ("kind", "note", "time")} for e in events]} \
                if len(events) > 1 else {}
            bot = info.get("bot") or (self.state["seen"].get(sid) or {}).get("bot") or ""
            if bot:
                extra["bot"] = bot
            sig = signals.make_signal(kind, note, session=sid, name=info.get("name", ""),
                                      cwd=info.get("cwd", ""), pid=info.get("pid"),
                                      source="app", **extra)
            try:
                proc = signals.emit(sig, self.cfg)
                if proc:
                    self.hook_procs.append(proc)
            except OSError as e:
                self.errors.append(f"could not write signal: {e}")
                continue
            out.append(sig)
        return out

    # ------------------------------------------------------------ detection
    def _idle_since(self, s: sessions.Session) -> Optional[float]:
        """When the session started waiting, or None if it is working."""
        if s.status:
            if s.status == "busy":
                self._status_seen.pop(s.session_id, None)
                return None
            if s.status_since:
                return s.status_since
            # No statusUpdatedAt: use updatedAt, else when we first saw this status.
            upd = sessions._ms(s.raw.get("updatedAt"))
            if upd:
                return upd
            key = (s.status, s.session_id)
            first = self._status_seen.get(s.session_id)
            if not first or first[0] != key:
                first = self._status_seen[s.session_id] = (key, self.clock())
            return first[1]
        tr = self.trackers.get(s.session_id)
        if tr and tr.turn == "end_turn":
            return tr.turn_ts
        return None

    def _scan(self, s: sessions.Session, tr: LogTracker, now: float) -> None:
        new = tr.poll(now)
        if not new:
            return
        pats = self.patterns()
        cooldown = float(self.cfg.get("patternCooldownSeconds", 1800))
        for pos, items in new:
            for it in items:
                for name, rx, scope in pats:
                    if scope != "all" and scope != it.scope:
                        continue
                    m = rx.search(it.match_text)
                    if not m:
                        continue
                    ck = f"{s.session_id}|{name}"
                    if now - self.state["pattern_last"].get(ck, 0) < cooldown:
                        continue
                    self.state["pattern_last"][ck] = now
                    excerpt = logformat.shorten(it.text.replace("\n", " "), 200)
                    self._add_event(s, "pattern", f"{s.session_id}:pattern:{name}:{pos}",
                                    f"pattern '{name}' matched: {excerpt}", now)
        self.state["offsets"][s.session_id] = tr.offset
        self.dirty = True

    def tick(self, now: Optional[float] = None) -> List[dict]:
        """One watcher pass. Returns the signals written in this pass."""
        now = now if now is not None else self.clock()
        self._read_new_signals()
        self.running = sessions.running_sessions()
        try:
            # pid -> "waiting (lock)" / "waiting (RAM)" / "waiting (popup)" / None
            self.wait_states = procusage.wait_states(
                [s.pid for s in self.running.values() if s.pid])
        except Exception as e:                  # never let /proc trouble stop signals
            self.wait_states = {}
            self.errors.append(f"wait state check: {e}")
        seen = self.state["seen"]
        idle_after = float(self.cfg.get("idleSeconds", 120))
        stall_after = float(self.cfg.get("stallSeconds", 900))

        # Remember everything alive, so its end can be noticed (even after a restart).
        # "mode" (headless / interactive / "") is remembered too: once the
        # process is gone its session json is deleted and can't be asked.
        for sid, s in self.running.items():
            rec = seen.get(sid)
            mode = (rec or {}).get("mode")
            fresh = sessions.classify(s)
            if fresh or mode is None:           # re-check while alive (the rules can change)
                mode = fresh
            # Which Grok Bot started it (GROKBOT_BOT in the process environment),
            # remembered so the "ended" signal can carry it after the process is gone.
            bot = (rec or {}).get("bot", "")
            env_bot = sessions.proc_bot(s.pid)
            if env_bot:
                bot = env_bot
            new = {"name": s.name, "cwd": s.cwd, "pid": s.pid,
                   "procStart": s.raw.get("procStart"), "startedAt": s.started_at,
                   "log": str(s.log_path) if s.log_path else "", "alive": True,
                   "mode": mode, "bot": bot}
            if rec is None or any(rec.get(k) != v for k, v in new.items()):
                seen[sid] = {**(rec or {}), **new}
                self.dirty = True

        # ENDED
        for sid, rec in seen.items():
            if not rec.get("alive") or sid in self.running:
                continue
            if sessions.pid_alive(rec.get("pid"), rec.get("procStart")):
                continue                  # json unreadable this instant; still alive
            rec["alive"] = False
            rec["ended_at"] = now
            self.dirty = True
            self.trackers.pop(sid, None)
            if not self._state_signals_wanted(sid):
                continue
            ghost = sessions.Session(session_id=sid, name=rec.get("name", ""),
                                     cwd=rec.get("cwd", ""), pid=rec.get("pid"))
            self._add_event(ghost, "ended", f"{sid}:ended",
                            "process ended without a done signal", now)

        # Per running session: follow the log, then IDLE / STALLED.
        for sid, s in self.running.items():
            tr = self.trackers.get(sid)
            if s.log_path and (tr is None or str(tr.path) != str(s.log_path)):
                tr = LogTracker(s.log_path, self.state["offsets"].get(sid), now)
                self.trackers[sid] = tr
            if tr:
                self._scan(s, tr, now)          # patterns: every session
            if not self._state_signals_wanted(sid):
                continue
            since = self._idle_since(s)
            if since is not None:
                if now - since >= idle_after and not self.has_own_signal(sid, since=since - 30):
                    what = f"status '{s.status}'" if s.status else "turn ended"
                    self._add_event(s, "idle", f"{sid}:idle:{int(since)}",
                                    f"waiting for input or permission for {fmt_age(now - since)} ({what})",
                                    now)
            elif tr and self.wait_states.get(s.pid):
                # Legitimately waiting: queued on the build lock, paused for
                # low RAM, or waiting on an approval popup. Not stalled; the
                # stall clock starts again once the wait is over.
                tr.size_changed_at = max(tr.size_changed_at, now)
            elif tr and now - tr.size_changed_at >= stall_after:
                last = f"; last: {tr.last_text}" if tr.last_text else ""
                self._add_event(s, "stalled", f"{sid}:stalled:{tr.size}",
                                f"log unchanged for {fmt_age(now - tr.size_changed_at)}{last}", now)

        for sid in [k for k in self.trackers if k not in self.running]:
            del self.trackers[sid]

        sent = self._flush(now)
        self.hook_procs = [p for p in self.hook_procs if p.poll() is None]
        self._prune(now)
        self.save_state()
        return sent
