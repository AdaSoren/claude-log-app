"""Tests for the watcher, signals and log formatting, using fake sessions.

Everything runs in a temp directory: the paths are redirected through the
CLAUDE_LOG_APP_* / GROKBOT_SIGNALS_DIR environment variables. A fake "Claude
process" is a `sleep` child started by the test itself, so ending it never
touches a real Claude process.

Run:  python3 -m unittest discover -s tests -v
"""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from claude_log_app import config, logformat, sessions, signals, watcher  # noqa: E402

ENV_VARS = ("CLAUDE_LOG_APP_CLAUDE_DIR", "GROKBOT_SIGNALS_DIR",
            "CLAUDE_LOG_APP_CONFIG_DIR", "CLAUDE_LOG_APP_STATE_DIR")


def ts_iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(t))


class FakeSession:
    """A fake Claude Code session: a sleep process, a session json and a log."""

    def __init__(self, root: Path, sid: str, cwd: str = "/tmp/fake-project",
                 status="busy", status_age=0.0, name=None, entrypoint="sdk-cli",
                 log=True, cmd=None):
        """entrypoint: written to the session json (None = left out), like
        `claude -p` ("sdk-cli", the default), terminal ("cli") or an IDE.
        log=False: no log file at all (as with the Rider sessions).
        cmd: the fake process's argv (default `sleep 600`)."""
        self.root, self.sid, self.cwd = root, sid, cwd
        self.entrypoint = entrypoint
        self.proc = subprocess.Popen(cmd or ["sleep", "600"])
        self.pid = self.proc.pid
        self.proc_start = sessions.proc_start_ticks(self.pid)
        self.name = name or f"fake-{sid[:4]}"
        self.log = root / "claude" / "projects" / sessions.mangle_cwd(cwd) / f"{sid}.jsonl"
        if log:
            self.log.parent.mkdir(parents=True, exist_ok=True)
            self.log.touch()
        self.write_json(status, status_age)

    def write_json(self, status="busy", status_age=0.0):
        now_ms = int(time.time() * 1000)
        data = {"pid": self.pid, "sessionId": self.sid, "cwd": self.cwd, "name": self.name,
                "startedAt": now_ms - 600000, "procStart": self.proc_start, "kind": "interactive"}
        if self.entrypoint is not None:
            data["entrypoint"] = self.entrypoint
        if status is not None:
            data["status"] = status
            data["statusUpdatedAt"] = now_ms - int(status_age * 1000)
        d = self.root / "claude" / "sessions"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{self.pid}.json").write_text(json.dumps(data))

    def append(self, obj):
        with open(self.log, "a") as f:
            f.write(json.dumps(obj) + "\n")

    def assistant(self, text, stop_reason="tool_use", t=None, **extra):
        self.append({"type": "assistant", "timestamp": ts_iso(t or time.time()),
                     "message": {"role": "assistant", "stop_reason": stop_reason,
                                 "content": [{"type": "text", "text": text}]}, **extra})

    def end(self):
        """The process exits; like Claude Code, the json is removed."""
        self.proc.kill()
        self.proc.wait()
        try:
            (self.root / "claude" / "sessions" / f"{self.pid}.json").unlink()
        except FileNotFoundError:
            pass


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="claude-log-app-test-")
        self.root = Path(self.tmp.name)
        self.old_env = {k: os.environ.get(k) for k in ENV_VARS}
        os.environ["CLAUDE_LOG_APP_CLAUDE_DIR"] = str(self.root / "claude")
        os.environ["GROKBOT_SIGNALS_DIR"] = str(self.root / "signals")
        os.environ["CLAUDE_LOG_APP_CONFIG_DIR"] = str(self.root / "config")
        os.environ["CLAUDE_LOG_APP_STATE_DIR"] = str(self.root / "state")
        (self.root / "claude" / "sessions").mkdir(parents=True)
        (self.root / "claude" / "projects").mkdir(parents=True)
        self.fakes = []

    def tearDown(self):
        for f in self.fakes:
            if f.proc.poll() is None:
                f.proc.kill()
                f.proc.wait()
        for k, v in self.old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def fake(self, sid, **kw):
        f = FakeSession(self.root, sid, **kw)
        self.fakes.append(f)
        return f

    def cfg(self, **kw):
        c = config.load_config(create=True)
        c.update(kw)
        return c

    def app_signals(self):
        return [s for s in signals.tail_signals(1000) if s.get("source") == "app"]


class TestSessions(Base):
    def test_running_and_pid_reuse(self):
        f = self.fake("aaaa1111-0000")
        run = sessions.running_sessions()
        self.assertIn(f.sid, run)
        self.assertEqual(run[f.sid].log_path, f.log)
        # Same pid but a different start time = pid reused by another program.
        self.assertFalse(sessions.pid_alive(f.pid, "1"))
        f.end()
        self.assertNotIn(f.sid, sessions.running_sessions())

    def test_ended_sessions_listed_from_logs(self):
        f = self.fake("bbbb2222-0000")
        f.append({"type": "user", "cwd": f.cwd, "message": {"content": "hi"}})
        f.end()
        listed = sessions.list_sessions(24)
        self.assertIn(f.sid, listed)
        self.assertFalse(listed[f.sid].running)
        self.assertEqual(listed[f.sid].cwd, f.cwd)

    def test_find_calling_session_env(self):
        f = self.fake("cccc3333-0000")
        s = sessions.find_calling_session({"CLAUDE_CODE_SESSION_ID": f.sid})
        self.assertEqual(s.pid, f.pid)
        # Parent walk: a child of the fake session's process is found through its parent.
        s = sessions.find_calling_session({}, start_pid=f.pid)
        self.assertEqual(s.session_id, f.sid)


class TestSignals(Base):
    def test_append_and_notify(self):
        out = self.root / "hook.out"
        cfg = self.cfg(notifyCommand=f"cat >> {out}")
        sig = signals.make_signal("done", "all\nfinished", session="x", source="claude")
        proc = signals.emit(sig, cfg)
        proc.wait(timeout=5)
        self.assertEqual(json.loads(out.read_text())["id"], sig["id"])
        got = signals.tail_signals(5)
        self.assertEqual(got[-1]["note"], "all finished")
        with self.assertRaises(ValueError):
            signals.make_signal("two words")


class TestWatcher(Base):
    def test_ended_without_done_once_even_after_restart(self):
        f = self.fake("dddd4444-0000")
        w = watcher.Watcher(self.cfg())
        t0 = time.time()
        self.assertEqual(w.tick(t0), [])
        f.end()
        self.assertEqual(w.tick(t0 + 3), [])          # held for combineSeconds
        sent = w.tick(t0 + 70)
        self.assertEqual([s["kind"] for s in sent], ["ended"])
        self.assertEqual(sent[0]["session"], f.sid)
        self.assertEqual(sent[0]["name"], f.name)
        self.assertEqual(w.tick(t0 + 200), [])
        # A new app instance must not send it again.
        w2 = watcher.Watcher(self.cfg())
        self.assertEqual(w2.tick(t0 + 300) + w2.tick(t0 + 400), [])
        self.assertEqual(len(self.app_signals()), 1)

    def test_ended_after_done_is_silent(self):
        f = self.fake("eeee5555-0000")
        w = watcher.Watcher(self.cfg())
        t0 = time.time()
        w.tick(t0)
        signals.emit(signals.make_signal("done", "finished", session=f.sid, source="claude"))
        f.end()
        w.tick(t0 + 3)
        self.assertEqual(w.tick(t0 + 70), [])
        self.assertEqual(self.app_signals(), [])

    def test_ended_restart_notices_exit_while_app_was_off(self):
        f = self.fake("ffff6666-0000")
        w = watcher.Watcher(self.cfg())
        t0 = time.time()
        w.tick(t0)
        del w                                        # app quits
        f.end()                                      # session ends while app is off
        w2 = watcher.Watcher(self.cfg())
        w2.tick(t0 + 10)
        self.assertEqual([s["kind"] for s in w2.tick(t0 + 80)], ["ended"])

    def test_idle_from_status(self):
        f = self.fake("aaaa7777-0000", status="idle", status_age=10)
        w = watcher.Watcher(self.cfg())
        t0 = time.time()
        w.tick(t0)                                   # idle only 10 s
        self.assertEqual(w.state["pending"], {})
        w.tick(t0 + 115)                             # 125 s idle -> held
        sent = w.tick(t0 + 180)
        self.assertEqual([s["kind"] for s in sent], ["idle"])
        self.assertIn("status 'idle'", sent[0]["note"])
        self.assertEqual(w.tick(t0 + 400), [])       # same idle period: once only
        # A new idle period (status changed again) is a new event.
        f.write_json("idle", status_age=0)
        w.tick(t0 + 500)                             # idle ~500 s by now -> held
        self.assertEqual([s["kind"] for s in w.tick(t0 + 561)], ["idle"])

    def test_idle_resolved_during_hold_is_dropped(self):
        f = self.fake("aaaa7778-0000", status="idle", status_age=300)
        w = watcher.Watcher(self.cfg())
        t0 = time.time()
        w.tick(t0)
        f.write_json("busy")
        self.assertEqual(w.tick(t0 + 61), [])

    def test_idle_suppressed_by_own_needs_answer(self):
        f = self.fake("bbbb8888-0000", status="idle", status_age=300)
        signals.emit(signals.make_signal("needs-answer", "which colour?", session=f.sid,
                                         source="claude"))
        w = watcher.Watcher(self.cfg())
        t0 = time.time()
        w.tick(t0)
        self.assertEqual(w.tick(t0 + 61), [])

    def test_idle_from_log_when_no_status(self):
        f = self.fake("cccc9999-0000", status=None)
        t0 = time.time()
        f.assistant("All done, waiting for you.", stop_reason="end_turn", t=t0 - 200)
        w = watcher.Watcher(self.cfg())
        w.tick(t0)
        sent = w.tick(t0 + 61)
        self.assertEqual([s["kind"] for s in sent], ["idle"])
        self.assertIn("turn ended", sent[0]["note"])

    def test_stalled(self):
        f = self.fake("dddd0000-1111")
        f.append({"type": "assistant", "timestamp": ts_iso(time.time()),
                  "message": {"stop_reason": "tool_use", "content": [
                      {"type": "tool_use", "name": "Bash", "input": {"command": "make test"}}]}})
        t0 = time.time()
        os.utime(f.log, (t0 - 1000, t0 - 1000))
        w = watcher.Watcher(self.cfg())
        w.tick(t0)
        sent = w.tick(t0 + 61)
        self.assertEqual([s["kind"] for s in sent], ["stalled"])
        self.assertIn("$ make test", sent[0]["note"])
        self.assertEqual(w.tick(t0 + 900), [])       # same size: once only

    def test_busy_recent_log_is_quiet(self):
        f = self.fake("eeee0000-2222")
        f.assistant("working on it")
        w = watcher.Watcher(self.cfg())
        t0 = time.time()
        for dt in (0, 30, 61, 120):
            self.assertEqual(w.tick(t0 + dt), [])

    def test_pattern_and_combining_with_ended(self):
        f = self.fake("ffff0000-3333")
        f.assistant("old history mentioning usage limit is not signalled",
                    isApiErrorMessage=True)
        w = watcher.Watcher(self.cfg())
        t0 = time.time()
        w.tick(t0)
        self.assertEqual(w.state["pending"], {})     # history ignored
        f.assistant("You've hit your usage limit · resets 11pm", isApiErrorMessage=True,
                    stop_reason="stop_sequence")
        f.assistant("You've hit your usage limit · resets 11pm", isApiErrorMessage=True)
        w.tick(t0 + 5)
        f.end()
        w.tick(t0 + 10)
        sent = w.tick(t0 + 70)
        self.assertEqual(len(sent), 1)                # one combined signal
        self.assertEqual(sent[0]["kind"], "ended")
        kinds = sorted(e["kind"] for e in sent[0]["events"])
        self.assertEqual(kinds, ["ended", "pattern"])  # the repeat was cooled down
        self.assertIn("usage limit", sent[0]["note"])

    def test_pattern_scope_and_plain_text(self):
        pats = [{"name": "panic", "pattern": "PANIC:", "scope": "all"}]
        f = self.fake("aaaa0000-4444")
        w = watcher.Watcher(self.cfg(watchPatterns=pats))
        t0 = time.time()
        w.tick(t0)
        f.append({"type": "user", "timestamp": ts_iso(t0), "message": {"content": [
            {"type": "tool_result", "tool_use_id": "x", "content": "boom\npanic: disk full"}]}})
        w.tick(t0 + 1)
        sent = w.tick(t0 + 62)
        self.assertEqual([s["kind"] for s in sent], ["pattern"])
        self.assertIn("panic", sent[0]["note"])

    def test_offset_survives_restart(self):
        pats = [{"name": "boom", "pattern": "boom", "scope": "claude"}]
        f = self.fake("bbbb0000-5555")
        w = watcher.Watcher(self.cfg(watchPatterns=pats, patternCooldownSeconds=0))
        t0 = time.time()
        w.tick(t0)
        f.assistant("boom one")
        w.tick(t0 + 1)
        self.assertEqual(len(w.tick(t0 + 62)), 1)
        w2 = watcher.Watcher(self.cfg(watchPatterns=pats, patternCooldownSeconds=0))
        w2.tick(t0 + 100)
        self.assertEqual(w2.tick(t0 + 200), [])       # "boom one" is not re-read
        f.assistant("boom two")
        w2.tick(t0 + 300)
        self.assertEqual(len(w2.tick(t0 + 400)), 1)

    def test_notify_command_runs_once_per_signal(self):
        out = self.root / "hook.out"
        f = self.fake("cccc0000-6666")
        w = watcher.Watcher(self.cfg(notifyCommand=["sh", "-c", f"cat >> {out}"]))
        t0 = time.time()
        w.tick(t0)
        f.end()
        w.tick(t0 + 1)
        w.tick(t0 + 70)
        for p in w.hook_procs:
            p.wait(timeout=5)
        lines = out.read_text().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0])["kind"], "ended")

    def test_lock_single_watcher(self):
        a, b = watcher.Watcher(self.cfg()), watcher.Watcher(self.cfg())
        self.assertTrue(a.acquire_lock())
        self.assertFalse(b.acquire_lock())


# A process whose command line has -p, like `claude -p "..."` (sleeps, ignores it).
PRINT_CMD = [sys.executable, "-c", "import time; time.sleep(600)", "-p", "do the job"]


class TestHeadlessOnly(Base):
    """ended / idle / stalled only for headless jobs (autoStateSignalsFor)."""

    def ended_kinds(self, f, cfg=None):
        w = watcher.Watcher(cfg or self.cfg())
        t0 = time.time()
        w.tick(t0)
        f.end()
        w.tick(t0 + 3)
        return [s["kind"] for s in w.tick(t0 + 70)], w

    def idle_kinds(self, f, cfg=None):
        w = watcher.Watcher(cfg or self.cfg())
        t0 = time.time()
        w.tick(t0)
        return [s["kind"] for s in w.tick(t0 + 61)]

    def stalled_kinds(self, f, cfg=None):
        t0 = time.time()
        os.utime(f.log, (t0 - 1000, t0 - 1000))
        w = watcher.Watcher(cfg or self.cfg())
        w.tick(t0)
        return [s["kind"] for s in w.tick(t0 + 61)]

    def test_default_is_headless(self):
        self.assertEqual(config.DEFAULT_CONFIG["autoStateSignalsFor"], "headless")

    def test_classify(self):
        def sess(f):
            return sessions.running_sessions()[f.sid]
        self.assertEqual(sessions.classify(sess(self.fake("c1-sdk", entrypoint="sdk-cli"))),
                         sessions.HEADLESS)
        self.assertEqual(sessions.classify(sess(self.fake("c2-cli", entrypoint="cli"))),
                         sessions.INTERACTIVE)
        self.assertEqual(sessions.classify(sess(self.fake("c3-ide", entrypoint="claude-vscode",
                                                          log=False))), sessions.INTERACTIVE)
        self.assertEqual(sessions.classify(sess(self.fake("c4-none", entrypoint=None,
                                                          log=False))), "")
        # -p on the command line wins over a non-sdk entrypoint.
        self.assertEqual(sessions.classify(sess(self.fake("c5-p", entrypoint="cli",
                                                          cmd=PRINT_CMD))), sessions.HEADLESS)
        # No entrypoint in the json: the log's entrypoint decides.
        f = self.fake("c6-log", entrypoint=None)
        f.append({"type": "user", "entrypoint": "sdk-cli", "message": {"content": "hi"}})
        self.assertEqual(sessions.classify(sess(f)), sessions.HEADLESS)
        f = self.fake("c7-log", entrypoint=None)
        f.append({"type": "user", "entrypoint": "cli", "message": {"content": "hi"}})
        self.assertEqual(sessions.classify(sess(f)), sessions.INTERACTIVE)

    def test_headless_ended_idle_stalled_fire(self):
        self.assertEqual(self.ended_kinds(self.fake("h1", entrypoint="sdk-cli"))[0], ["ended"])
        self.assertEqual(self.ended_kinds(self.fake("h2", entrypoint=None, cmd=PRINT_CMD))[0],
                         ["ended"])
        self.assertEqual(self.idle_kinds(self.fake("h3", status="idle", status_age=300)),
                         ["idle"])
        self.assertEqual(self.stalled_kinds(self.fake("h4", entrypoint=None, cmd=PRINT_CMD)),
                         ["stalled"])

    def test_interactive_gets_no_ended_idle_stalled(self):
        for i, kw in enumerate([{"entrypoint": "cli"}, {"entrypoint": "claude-rider", "log": False},
                                {"entrypoint": None, "log": False}]):
            with self.subTest(**kw):
                kinds, w = self.ended_kinds(self.fake(f"i{i}-end", **kw))
                self.assertEqual(kinds, [])
                self.assertEqual(w.state["pending"], {})
                self.assertEqual(self.idle_kinds(self.fake(f"i{i}-idle", status="idle",
                                                           status_age=300, **kw)), [])
        self.assertEqual(self.stalled_kinds(self.fake("i-stall", entrypoint="cli")), [])
        self.assertEqual(self.app_signals(), [])

    def test_pattern_still_fires_for_interactive(self):
        pats = [{"name": "panic", "pattern": "PANIC:", "scope": "all"}]
        f = self.fake("p1-cli", entrypoint="cli")
        w = watcher.Watcher(self.cfg(watchPatterns=pats))
        t0 = time.time()
        w.tick(t0)
        f.assistant("panic: disk full")
        w.tick(t0 + 1)
        f.end()                                   # the ended part is filtered out
        w.tick(t0 + 5)
        sent = w.tick(t0 + 62)
        self.assertEqual([s["kind"] for s in sent], ["pattern"])
        self.assertNotIn("events", sent[0])

    def test_all_restores_old_behaviour(self):
        all_cfg = self.cfg(autoStateSignalsFor="all")
        kinds, _ = self.ended_kinds(self.fake("a1", entrypoint="cli"), all_cfg)
        self.assertEqual(kinds, ["ended"])
        kinds, _ = self.ended_kinds(self.fake("a2", entrypoint=None, log=False), all_cfg)
        self.assertEqual(kinds, ["ended"])
        self.assertEqual(self.idle_kinds(self.fake("a3", entrypoint="cli", status="idle",
                                                   status_age=300), all_cfg), ["idle"])
        self.assertEqual(self.stalled_kinds(self.fake("a4", entrypoint="cli"), all_cfg),
                         ["stalled"])

    def test_mode_remembered_after_json_is_gone(self):
        f = self.fake("m1", entrypoint="sdk-cli")
        w = watcher.Watcher(self.cfg())
        t0 = time.time()
        w.tick(t0)
        w.save_state()
        self.assertEqual(w.state["seen"][f.sid]["mode"], sessions.HEADLESS)
        del w
        f.end()                                   # ends while the app is off
        w2 = watcher.Watcher(self.cfg())
        w2.tick(t0 + 10)
        self.assertEqual([s["kind"] for s in w2.tick(t0 + 80)], ["ended"])

    def legacy_ended(self, sid, log_entry=None, log=True):
        """A seen record written before "mode" existed, for a session that is gone."""
        f = self.fake(sid, entrypoint=None, log=log)
        if log_entry:
            f.append(log_entry)
        w = watcher.Watcher(self.cfg())
        t0 = time.time()
        w.tick(t0)
        w.state["seen"][f.sid].pop("mode")
        if not log:
            w.state["seen"][f.sid]["log"] = ""
        w.dirty = True
        w.save_state()
        del w
        f.end()
        w2 = watcher.Watcher(self.cfg())
        w2.tick(t0 + 10)
        return [s["kind"] for s in w2.tick(t0 + 80)]

    def test_legacy_record_with_headless_log(self):
        self.assertEqual(self.legacy_ended("l1", {"type": "user", "entrypoint": "sdk-cli",
                                                  "message": {"content": "go"}}), ["ended"])

    def test_legacy_record_with_interactive_log(self):
        self.assertEqual(self.legacy_ended("l2", {"type": "user", "entrypoint": "cli",
                                                  "message": {"content": "go"}}), [])

    def test_legacy_record_without_log(self):
        self.assertEqual(self.legacy_ended("l3", log=False), [])

    def test_legacy_pending_ended_is_dropped(self):
        """An ended event held by an older version for a Rider session is not sent."""
        w = watcher.Watcher(self.cfg())
        t0 = time.time()
        w.state["seen"]["r1"] = {"name": "rider", "cwd": "/x", "pid": None, "log": "",
                                 "alive": False, "ended_at": t0}
        w.state["pending"]["r1"] = {"first": t0, "info": {"name": "rider", "cwd": "/x", "pid": None},
                                    "events": [{"kind": "ended", "key": "r1:ended", "note": "n",
                                                "time": watcher.iso(t0)}]}
        self.assertEqual(w.tick(t0 + 70), [])
        self.assertIn("r1:ended", w.state["sent"])


class TestLogFormat(unittest.TestCase):
    def test_render(self):
        items = logformat.render_entry({"type": "assistant", "timestamp": "2026-12-11T07:00:00.000Z",
                                        "message": {"content": [
                                            {"type": "thinking", "thinking": ""},
                                            {"type": "text", "text": "Hello"},
                                            {"type": "tool_use", "name": "Bash",
                                             "input": {"command": "ls", "description": "List"}}]}})
        self.assertEqual([i.tag for i in items], ["claude", "command"])
        self.assertEqual(items[1].text, "# List\n$ ls")
        res = logformat.render_entry({"type": "user", "message": {"content": [
            {"type": "tool_result", "content": "\n".join(str(i) for i in range(50))}]}})
        self.assertIn("(+46 lines)", res[0].text)
        err = logformat.render_entry({"type": "system", "subtype": "api_error",
                                      "error": {"formatted": "Connection dropped"},
                                      "retryAttempt": 1, "maxRetries": 10})
        self.assertEqual(err[0].tag, "error")
        self.assertEqual(err[0].scope, "errors")
        self.assertEqual(logformat.render_entry({"type": "api-request", "x": 1}), [])
        reminder = logformat.render_entry({"type": "user", "message": {
            "content": "<system-reminder>secret stuff</system-reminder>Do the thing"}})
        self.assertEqual(reminder[0].text, "Do the thing")


if __name__ == "__main__":
    unittest.main()



class TestStallWhileWaiting(Base):
    """A busy session blocked on the build lock / low RAM / popup is not stalled."""

    def setUp(self):
        super().setUp()
        self.fake_waits = {}
        orig = watcher.procusage.wait_states
        watcher.procusage.wait_states = lambda pids, *a, **k: {
            p: self.fake_waits.get(p) for p in pids}
        self.addCleanup(setattr, watcher.procusage, "wait_states", orig)

    def busy_quiet_session(self, sid):
        f = self.fake(sid)
        f.append({"type": "assistant", "timestamp": ts_iso(time.time()),
                  "message": {"stop_reason": "tool_use", "content": [
                      {"type": "tool_use", "name": "Bash", "input": {"command": "dotnet-gated build"}}]}})
        return f

    def test_no_stalled_while_waiting_then_clock_restarts(self):
        for i, wait in enumerate(("waiting (lock)", "waiting (RAM)", "waiting (popup)")):
            f = self.busy_quiet_session(f"aaaa000{i}-wait")
            t0 = time.time()
            os.utime(f.log, (t0 - 1000, t0 - 1000))
            self.fake_waits[f.pid] = wait
            w = watcher.Watcher(self.cfg())
            w.tick(t0)
            self.assertEqual(w.tick(t0 + 61), [], wait)
            self.assertEqual(w.tick(t0 + 3000), [], wait)
            # wait over: the stall clock starts again from the end of the wait
            self.fake_waits[f.pid] = None
            self.assertEqual(w.tick(t0 + 3100), [], wait)
            w.tick(t0 + 3000 + 901)            # stalled is queued, then held combineSeconds
            sent = w.tick(t0 + 3000 + 901 + 61)
            self.assertEqual([s["kind"] for s in sent], ["stalled"], wait)
            # (not ended here: the next loop round would see the "ended" signal)

    def test_stalled_still_fires_without_wait_state(self):
        f = self.busy_quiet_session("bbbb0000-wait")
        t0 = time.time()
        os.utime(f.log, (t0 - 1000, t0 - 1000))
        w = watcher.Watcher(self.cfg())
        w.tick(t0)
        self.assertEqual([s["kind"] for s in w.tick(t0 + 61)], ["stalled"])
