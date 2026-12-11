"""Tests for per-bot webhook routing and the IDE / ACP headless filter."""

import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from claude_log_app import sessions, watcher  # noqa: E402
try:
    from tests.test_watcher import Base
except ImportError:  # run as "discover -s tests"
    from test_watcher import Base

ROOT = Path(__file__).resolve().parent.parent
SENDER = ROOT / "send_webhook.py"
SIGNAL = ROOT / "grokbot_signal.py"

ROUTES = {
    "webhooks": {
        "bot-a": {"url": "https://example.invalid/bot-a", "secretFile": "SECRET"},
        "bot-b": {"url": "https://example.invalid/bot-b", "secretFile": "SECRET"},
    },
    "webhookFolderRoutes": [
        {"contains": "project-a", "bot": "bot-a"},
        {"contains": "claude-log-app", "bot": "bot-a"},
        {"contains": "project-b", "bot": "bot-b"},
    ],
    "defaultWebhookBot": "bot-a",
}

# Example command lines from a real setup (settings JSON shortened).
RIDER_CLAUDE = ("/home/user/.cache/JetBrains/Rider2026.3/acp-agents/claude-acp/0.70.0/node_modules/"
                "@anthropic-ai/claude-agent-sdk-linux-x64/claude")
HEADLESS_CLAUDE = "/home/user/.local/bin/claude"


class TestRouting(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.cfgdir = Path(self.tmp.name)
        secret = self.cfgdir / "webhook.secret"
        secret.write_text("s3cret\n")
        routes = json.loads(json.dumps(ROUTES).replace("SECRET", str(secret)))
        (self.cfgdir / "config.json").write_text(json.dumps(routes))

    def tearDown(self):
        self.tmp.cleanup()

    def dry(self, payload):
        env = dict(os.environ, CLAUDE_LOG_APP_CONFIG_DIR=str(self.cfgdir))
        out = subprocess.run([sys.executable, str(SENDER), "--dry-run"], input=json.dumps(payload),
                             capture_output=True, text=True, env=env, timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def test_bot_field_wins(self):
        self.assertEqual(self.dry({"bot": "bot-b", "cwd": "/p/project-a/x"})["bot"], "bot-b")
        self.assertEqual(self.dry({"bot": "Bot-A", "cwd": "/p/project-b/x"})["bot"], "bot-a")

    def test_folder_fallback(self):
        for cwd, bot in [("/p/project-a/workbench", "bot-a"), ("/p/claude-log-app", "bot-a"),
                         ("/p/project-b/Project-B", "bot-b"),
                         ("/p/project-b-worktrees/wt-missiles", "bot-b")]:
            with self.subTest(cwd=cwd):
                r = self.dry({"cwd": cwd})
                self.assertEqual(r["bot"], bot)
                self.assertTrue(r["would_send"])

    def test_default(self):
        self.assertEqual(self.dry({"cwd": "/home/user/elsewhere"})["bot"], "bot-a")

    def test_bot_without_webhook_is_dropped(self):
        r = self.dry({"bot": "nobody", "cwd": "/p/project-a"})
        self.assertFalse(r["would_send"])
        cfg = json.loads((self.cfgdir / "config.json").read_text())
        cfg["webhooks"]["bot-b"]["url"] = ""
        (self.cfgdir / "config.json").write_text(json.dumps(cfg))
        self.assertFalse(self.dry({"cwd": "/p/project-b"})["would_send"])

    def test_posts_to_chosen_url(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("send_webhook", SENDER)
        mod = importlib.util.module_from_spec(spec)
        env = {"CLAUDE_LOG_APP_CONFIG_DIR": str(self.cfgdir)}
        with mock.patch.dict(os.environ, env):
            spec.loader.exec_module(mod)
            sent = []
            mod.post = lambda url, secret, body: sent.append(url) or 0
            for payload, url in [({"bot": "bot-b"}, "https://example.invalid/bot-b"),
                                 ({"cwd": "/p/project-b-worktrees/wt-core"},
                                  "https://example.invalid/bot-b"),
                                 ({"cwd": "/p/project-a/workbench"}, "https://example.invalid/bot-a"),
                                 ({"bot": "bot-a"}, "https://example.invalid/bot-a")]:
                with mock.patch.object(sys, "stdin", mock.Mock(buffer=mock.Mock(
                        read=lambda p=payload: json.dumps(p).encode()))):
                    self.assertEqual(mod.main([]), 0)
                self.assertEqual(sent[-1], url)
            self.assertEqual(len(sent), 4)
            with mock.patch.object(sys, "stdin", mock.Mock(buffer=mock.Mock(
                    read=lambda: b'{"bot": "nobody"}'))):
                self.assertEqual(mod.main([]), 0)
            self.assertEqual(len(sent), 4)


class TestBotField(Base):
    def run_signal(self, *args, env_bot=None):
        env = dict(os.environ)
        env.pop("GROKBOT_BOT", None)
        if env_bot is not None:
            env["GROKBOT_BOT"] = env_bot
        out = subprocess.run([sys.executable, str(SIGNAL), *args, "-q"], env=env,
                             capture_output=True, text=True, timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        lines = (self.root / "signals" / "signals.jsonl").read_text().splitlines()
        return json.loads(lines[-1])

    def test_cli_bot_flag_and_env(self):
        self.assertNotIn("bot", self.run_signal("done", "no bot"))
        self.assertEqual(self.run_signal("done", "env", env_bot="Bot-B")["bot"], "bot-b")
        self.assertEqual(self.run_signal("done", "flag", "--bot", "bot-a", env_bot="bot-b")["bot"],
                         "bot-a")

    def test_app_signal_carries_bot_after_exit(self):
        f = self.fake("b1", entrypoint="sdk-cli")
        # Give the fake process GROKBOT_BOT by restarting it with that environment.
        f.proc.kill(); f.proc.wait()
        f.proc = subprocess.Popen(["sleep", "600"], env=dict(os.environ, GROKBOT_BOT="Bot-A"))
        f.pid = f.proc.pid
        f.proc_start = sessions.proc_start_ticks(f.pid)
        f.write_json("busy")
        self.assertEqual(sessions.proc_bot(f.pid), "bot-a")
        w = watcher.Watcher(self.cfg())
        t0 = time.time()
        w.tick(t0)
        self.assertEqual(w.state["seen"][f.sid]["bot"], "bot-a")
        f.end()
        w.tick(t0 + 3)
        sent = w.tick(t0 + 70)
        self.assertEqual([s["kind"] for s in sent], ["ended"])
        self.assertEqual(sent[0]["bot"], "bot-a")

    def test_app_signal_without_bot_has_no_field(self):
        f = self.fake("b2", entrypoint="sdk-cli")
        w = watcher.Watcher(self.cfg())
        t0 = time.time()
        w.tick(t0)
        f.end()
        w.tick(t0 + 3)
        sent = w.tick(t0 + 70)
        self.assertEqual([s["kind"] for s in sent], ["ended"])
        self.assertNotIn("bot", sent[0])


def wait_exec(proc, needle):
    for _ in range(100):
        try:
            if needle in Path(f"/proc/{proc.pid}/cmdline").read_bytes().decode("utf-8", "replace"):
                return
        except OSError:
            pass
        time.sleep(0.05)


class TestIdeFilter(Base):
    @staticmethod
    @staticmethod
    def kill_tree(parent):
        import signal
        try:
            os.killpg(parent.pid, signal.SIGKILL)   # the bash and its sleep child
        except OSError:
            pass
        parent.wait()

    def sess(self, f):
        return sessions.running_sessions()[f.sid]

    def test_rider_acp_session_is_interactive(self):
        # Rider's claude-acp: sdk-ts entrypoint, no log, stream-json input, no -p.
        cmd = [sys.executable, "-c", "import time; time.sleep(600)", RIDER_CLAUDE,
               "--output-format", "stream-json", "--input-format", "stream-json",
               "--permission-prompt-tool", "stdio"]
        f = self.fake("acp", entrypoint="sdk-ts", log=False, cmd=cmd)
        self.assertEqual(sessions.classify(self.sess(f)), sessions.INTERACTIVE)

    def test_sdk_ts_entrypoint_is_interactive(self):
        f = self.fake("ts", entrypoint="sdk-ts", log=False)
        self.assertEqual(sessions.classify(self.sess(f)), sessions.INTERACTIVE)

    def test_stream_json_input_without_print_is_interactive(self):
        cmd = [sys.executable, "-c", "import time; time.sleep(600)", "--input-format", "stream-json"]
        f = self.fake("sj", entrypoint="sdk-cli", cmd=cmd)
        self.assertEqual(sessions.classify(self.sess(f)), sessions.INTERACTIVE)

    def test_ide_parent_makes_child_interactive(self):
        # Parent process is the ACP adapter; the child Claude looks like sdk-cli.
        parent = subprocess.Popen(["bash", "-c", "sleep 600 & wait",
                                   "/x/node_modules/.bin/claude-agent-acp"],
                                  start_new_session=True)
        self.addCleanup(self.kill_tree, parent)
        time.sleep(0.3)
        kids = subprocess.run(["pgrep", "-P", str(parent.pid)], capture_output=True, text=True)
        child = int(kids.stdout.split()[0])
        self.assertTrue(sessions.ide_hosted(child))
        f = self.fake("kid", entrypoint="sdk-cli")
        s = self.sess(f)
        s.pid = child
        self.assertEqual(sessions.classify(s), sessions.INTERACTIVE)

    def test_headless_print_job_stays_headless(self):
        cmd = [sys.executable, "-c", "import time; time.sleep(600)", HEADLESS_CLAUDE, "-p",
               "Brief: fix the Rider / claude-acp filter in cursor, see jetbrains notes"]
        f = self.fake("hp", entrypoint="sdk-cli", cmd=cmd)
        self.assertFalse(sessions.ide_hosted(f.pid))
        self.assertEqual(sessions.classify(self.sess(f)), sessions.HEADLESS)

    def test_rider_record_reclassified_and_no_ended(self):
        """A Rider session stored as headless by the old rules is re-checked while alive."""
        cmd = [sys.executable, "-c", "import time; time.sleep(600)", RIDER_CLAUDE,
               "--input-format", "stream-json"]
        f = self.fake("re", entrypoint="sdk-ts", log=False, cmd=cmd)
        w = watcher.Watcher(self.cfg())
        t0 = time.time()
        w.tick(t0)
        w.state["seen"][f.sid]["mode"] = sessions.HEADLESS     # as written before the fix
        w.tick(t0 + 3)
        self.assertEqual(w.state["seen"][f.sid]["mode"], sessions.INTERACTIVE)
        f.end()
        w.tick(t0 + 6)
        self.assertEqual(w.tick(t0 + 70), [])


if __name__ == "__main__":
    unittest.main()
