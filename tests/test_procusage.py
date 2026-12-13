"""Tests for CPU / memory sampling of a session's process tree (fake /proc)."""

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from claude_log_app import procusage  # noqa: E402

PAGE = procusage.PAGE_SIZE
TCK = procusage.CLK_TCK


class FakeProc:
    def __init__(self):
        self.dir = tempfile.mkdtemp(prefix="fakeproc-")
        os.mkdir(os.path.join(self.dir, "sys"))      # non-numeric entries are skipped
        open(os.path.join(self.dir, "cpuinfo"), "w").close()

    def add(self, pid, ppid, ticks=0, rss_pages=0, start=1000, comm="prog (x) y", stime=0):
        d = os.path.join(self.dir, str(pid))
        os.makedirs(d, exist_ok=True)
        rest = ["S", str(ppid), "1", "1", "0", "-1", "0", "0", "0", "0", "0",
                str(ticks), str(stime)] + ["0"] * 6 + [str(start), "0", "0"]
        with open(os.path.join(d, "stat"), "w") as f:
            f.write(f"{pid} ({comm}) " + " ".join(rest) + "\n")
        with open(os.path.join(d, "statm"), "w") as f:
            f.write(f"{rss_pages * 3} {rss_pages} 10 1 0 5 0\n")

    def remove(self, pid):
        d = os.path.join(self.dir, str(pid))
        for n in os.listdir(d):
            os.remove(os.path.join(d, n))
        os.rmdir(d)


class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


class TestProcUsage(unittest.TestCase):
    def setUp(self):
        self.fp = FakeProc()
        self.clock = Clock()
        self.s = procusage.UsageSampler(self.fp.dir, clock=self.clock)

    def test_read_table_parses_odd_command_names(self):
        self.fp.add(10, 1, ticks=5, stime=7, rss_pages=3, start=42, comm="we ird) name")
        t = procusage.read_proc_table(self.fp.dir)
        self.assertEqual(t[10], (1, 12, 42, 3))

    def test_subtree_sums_children_and_grandchildren(self):
        mb = 1024 * 1024 // PAGE
        self.fp.add(100, 1, rss_pages=10 * mb)          # session
        self.fp.add(101, 100, rss_pages=20 * mb)        # dotnet
        self.fp.add(102, 101, rss_pages=30 * mb)        # testhost
        self.fp.add(103, 100, rss_pages=2 * mb)         # shell
        self.fp.add(200, 1, rss_pages=500 * mb)         # unrelated
        r = self.s.sample([100])
        self.assertEqual(r[100][1], 62 * 1024 * 1024)
        self.assertEqual(r[100][2], 4)
        self.assertIsNone(r[100][0])                    # first sample: no delta yet
        self.assertEqual(procusage.format_cpu(r[100][0]), "…")

    def test_cpu_delta_across_tree(self):
        self.fp.add(100, 1, ticks=100)
        self.fp.add(101, 100, ticks=50)
        self.fp.add(200, 1, ticks=0)
        self.s.sample([100, 200])
        self.clock.t += 2.0
        # 100% of one core for 2 s = 2 * TCK ticks; session uses 1 core, child 2 cores.
        self.fp.add(100, 1, ticks=100 + 2 * TCK)
        self.fp.add(101, 100, ticks=50 + 4 * TCK)
        self.fp.add(200, 1, ticks=100 * TCK)
        r = self.s.sample([100, 200])
        self.assertAlmostEqual(r[100][0], 300.0, places=3)
        self.assertEqual(procusage.format_cpu(r[100][0]), "300%")

    def test_new_child_counts_its_own_time_and_exited_child_no_negative(self):
        self.fp.add(100, 1, ticks=1000)
        self.fp.add(101, 100, ticks=5000)
        self.s.sample([100])
        self.clock.t += 1.0
        self.fp.remove(101)                              # big child ended
        self.fp.add(102, 100, ticks=TCK // 2, start=2000)  # new child, half a core for 1 s? half a core-second
        r = self.s.sample([100])
        self.assertGreaterEqual(r[100][0], 0.0)
        self.assertAlmostEqual(r[100][0], 50.0, places=3)
        self.assertEqual(r[100][2], 2)

    def test_reused_pid_treated_as_new(self):
        self.fp.add(100, 1, ticks=0)
        self.fp.add(101, 100, ticks=9000, start=1000)
        self.s.sample([100])
        self.clock.t += 3.0
        self.fp.add(101, 100, ticks=3 * TCK, start=5555)   # same pid, new process
        r = self.s.sample([100])
        self.assertAlmostEqual(r[100][0], 100.0, places=3)

    def test_vanished_session_and_missing_proc(self):
        self.fp.add(100, 1)
        self.s.sample([100])
        self.fp.remove(100)
        self.assertEqual(self.s.sample([100, None, 0]), {})
        s2 = procusage.UsageSampler("/nonexistent/proc", clock=self.clock)
        self.assertEqual(s2.sample([1]), {})

    def test_partially_written_entry_skipped(self):
        self.fp.add(100, 1)
        d = os.path.join(self.fp.dir, "300")
        os.mkdir(d)                                       # no stat/statm yet
        t = procusage.read_proc_table(self.fp.dir)
        self.assertIn(100, t)
        self.assertNotIn(300, t)

    def test_cycle_guard(self):
        kids = {1: [2], 2: [3], 3: [1, 2]}
        self.assertEqual(sorted(procusage.subtree(1, kids)), [1, 2, 3])

    def test_format_mem(self):
        self.assertEqual(procusage.format_mem(142 * 1024 * 1024), "142 MB")
        self.assertEqual(procusage.format_mem(int(1.8 * 1024 ** 3)), "1.8 GB")
        self.assertEqual(procusage.format_mem(300 * 1024), "300 KB")

    def test_real_proc_sees_own_process(self):
        s = procusage.UsageSampler()
        r = s.sample([os.getpid()])
        self.assertIn(os.getpid(), r)
        self.assertGreater(r[os.getpid()][1], 0)


if __name__ == "__main__":
    unittest.main()
