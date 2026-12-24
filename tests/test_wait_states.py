"""Tests for wait-state detection in a session's process tree (fake /proc)."""

import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from claude_log_app import procusage  # noqa: E402
from test_procusage import FakeProc  # noqa: E402

LOCK = procusage.WAIT_LOCK
RAM = procusage.WAIT_RAM
POPUP = procusage.WAIT_POPUP


class TestWaitStates(unittest.TestCase):
    def setUp(self):
        self.fp = FakeProc()
        # 10: the Claude session; 11: a shell it started
        self.add(10, 1, ["claude"])
        self.add(11, 10, ["bash", "-c", "dotnet-gated build"])

    def add(self, pid, ppid, argv=None):
        self.fp.add(pid, ppid)
        if argv is not None:
            with open(os.path.join(self.fp.dir, str(pid), "cmdline"), "wb") as f:
                f.write(b"\0".join(a.encode() for a in argv) + b"\0")

    def state(self, pid=10):
        return procusage.wait_states([pid], self.fp.dir).get(pid)

    def test_normal_running_is_none(self):
        self.add(12, 11, ["/usr/lib/dotnet/dotnet", "build", "-m:2"])
        self.add(13, 12, ["sleep", "600"])          # sleep, but not under dotnet-gated
        self.assertIsNone(self.state())

    def test_lock_wait_flock_child_of_dotnet_gated(self):
        self.add(12, 11, ["bash", "/home/se5a/.local/bin/dotnet-gated", "test", "X.csproj"])
        self.add(13, 12, ["flock", "9"])
        self.assertEqual(self.state(), LOCK)

    def test_lock_wait_any_flock_in_subtree(self):
        self.add(12, 11, ["flock", "/tmp/other.lock", "make"])
        self.assertEqual(self.state(), LOCK)

    def test_ram_wait_sleep_child_of_dotnet_gated(self):
        self.add(12, 11, ["bash", "/home/se5a/.local/bin/dotnet-gated", "build"])
        self.add(13, 12, ["sleep", "5"])
        self.assertEqual(self.state(), RAM)

    def test_ram_wait_directly_run_dotnet_gated(self):
        # executed via its shebang: argv[0] is the script itself
        self.add(12, 11, ["/home/se5a/.local/bin/dotnet-gated", "build"])
        self.add(13, 12, ["sleep", "5"])
        self.assertEqual(self.state(), RAM)

    def test_sleep_under_other_parent_is_not_ram_wait(self):
        self.add(12, 11, ["bash", "/home/se5a/.local/bin/dotnet-gated", "build"])
        self.add(13, 12, ["/usr/lib/dotnet/dotnet", "build"])
        self.add(14, 13, ["sleep", "5"])            # grandchild, parent is dotnet
        self.assertIsNone(self.state())

    def test_popup_wait(self):
        self.add(12, 11, ["bash", "/home/se5a/.local/bin/grokbot-gui-ask", "run game"])
        self.assertEqual(self.state(), POPUP)
        self.add(12, 11, ["python3", "/x/grokbot-gui-ask"])
        self.assertEqual(self.state(), POPUP)

    def test_mention_in_arguments_is_not_a_wait(self):
        self.add(12, 11, ["grep", "-rn", "grokbot-gui-ask", "."])
        self.add(13, 11, ["grep", "dotnet-gated", "README.md"])
        self.add(14, 13, ["sleep", "5"])
        self.add(15, 11, ["rg", "flock"])
        self.assertIsNone(self.state())

    def test_priority_popup_over_lock_over_ram(self):
        self.add(12, 11, ["bash", "/x/dotnet-gated", "build"])
        self.add(13, 12, ["sleep", "5"])
        self.assertEqual(self.state(), RAM)
        self.add(14, 11, ["bash", "/x/dotnet-gated", "test"])
        self.add(15, 14, ["flock", "9"])
        self.assertEqual(self.state(), LOCK)
        self.add(16, 11, ["bash", "/x/grokbot-gui-ask", "game"])
        self.assertEqual(self.state(), POPUP)

    def test_other_session_not_affected_and_missing_pid(self):
        self.add(20, 1, ["claude"])
        self.add(12, 11, ["flock", "9"])
        res = procusage.wait_states([10, 20, 999, 0, None], self.fp.dir)
        self.assertEqual(res, {10: LOCK, 20: None})

    def test_missing_cmdline_files(self):
        self.fp.add(30, 10)                          # no cmdline at all
        self.assertIsNone(self.state())
        self.assertEqual(procusage.wait_states([10], "/nonexistent-proc"), {})

    def test_real_proc_own_process(self):
        res = procusage.wait_states([os.getpid()])
        self.assertIn(os.getpid(), res)


    def test_lock_holder_with_queued_siblings_is_not_waiting(self):
        # one dotnet-gated call holds the lock and runs dotnet test ...
        self.add(12, 11, ["bash", "/home/se5a/.local/bin/dotnet-gated", "test", "X.csproj"])
        self.add(13, 12, ["dotnet", "test", "--disable-build-servers", "-m:2", "X.csproj"])
        self.add(14, 13, ["/usr/lib/dotnet/dotnet", "exec", "vstest.console.dll"])
        # ... while sibling calls queue on flock
        for i, base in enumerate((20, 30, 40)):
            self.add(base, 11, ["bash", "/home/se5a/.local/bin/dotnet-gated", "test", "X.csproj"])
            self.add(base + 1, base, ["flock", "9"])
        self.assertIsNone(self.state())

    def test_only_queued_flock_still_waiting_lock(self):
        for base in (20, 30):
            self.add(base, 11, ["bash", "/home/se5a/.local/bin/dotnet-gated", "test", "X.csproj"])
            self.add(base + 1, base, ["flock", "9"])
        self.assertEqual(self.state(), LOCK)

    def test_dotnet_gated_wrapper_alone_is_not_active_dotnet(self):
        self.add(12, 11, ["bash", "/home/se5a/.local/bin/dotnet-gated", "build"])
        self.add(13, 12, ["flock", "9"])
        self.assertEqual(self.state(), LOCK)

    def test_active_dotnet_hides_ram_wait_but_not_popup(self):
        self.add(12, 11, ["bash", "/x/dotnet-gated", "build"])
        self.add(13, 12, ["/usr/lib/dotnet/dotnet", "build"])
        self.add(14, 11, ["bash", "/x/dotnet-gated", "test"])
        self.add(15, 14, ["sleep", "5"])
        self.assertIsNone(self.state())
        self.add(16, 11, ["bash", "/x/grokbot-gui-ask", "game"])
        self.assertEqual(self.state(), POPUP)

    def test_ram_wait_without_active_dotnet(self):
        self.add(12, 11, ["bash", "/x/dotnet-gated", "build"])
        self.add(13, 12, ["sleep", "5"])
        self.assertEqual(self.state(), RAM)


if __name__ == "__main__":
    unittest.main()
