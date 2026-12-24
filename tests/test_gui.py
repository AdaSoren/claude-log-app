"""GUI smoke test: builds the real window against fake sessions in a temp dir.

Skipped when there is no X display. It never shows the window on screen
(it is not mapped), so it does not disturb the desktop.
"""

import json
import os
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_watcher import Base  # noqa: E402

HAVE_DISPLAY = bool(os.environ.get("DISPLAY"))


@unittest.skipUnless(HAVE_DISPLAY, "needs an X display")
class TestGui(Base):
    def setUp(self):
        super().setUp()
        os.environ["CLAUDE_LOG_APP_NO_TRAY"] = "1"
        self.addCleanup(os.environ.pop, "CLAUDE_LOG_APP_NO_TRAY", None)
        from claude_log_app import gui
        self.gui = gui
        self.Gtk = gui.Gtk

    def pump(self):
        while self.Gtk.events_pending():
            self.Gtk.main_iteration_do(False)

    def test_window_lists_tails_and_sends_manual_signals(self):
        from claude_log_app import signals
        f = self.fake("1234abcd-0000", name="fake-gui-session")
        f.assistant("first reply from Claude")
        quit_called = []
        win = self.gui.MainWindow(lambda: quit_called.append(1))
        try:
            self.pump()
            names = [row[win.C_NAME] for row in win.store]
            self.assertIn("fake-gui-session", names)
            self.assertTrue(win.select("fake-gui-session"))
            self.pump()
            buf = win.logview.buf
            text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
            self.assertIn("first reply from Claude", text)

            # Tail: a new line shows up on the next poll.
            f.assistant("second reply")
            win.logview.poll()
            text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
            self.assertIn("second reply", text)

            # Raw toggle shows JSON instead.
            win.logview.raw_btn.set_active(True)
            text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
            self.assertIn('"type": "assistant"', text)

            # Manual buttons write user signals for the selected session.
            win.note.set_text("please look at the test output")
            win._manual_signal(None, "check-run")
            win._manual_signal(None, "come-look")
            sigs = signals.tail_signals(10)
            self.assertEqual([s["kind"] for s in sigs], ["check-run", "come-look"])
            self.assertEqual(sigs[0]["source"], "user")
            self.assertEqual(sigs[0]["session"], f.sid)
            self.assertEqual(sigs[0]["note"], "please look at the test output")
            self.assertEqual(sigs[1]["note"], "")
            self.pump()
            self.assertEqual(len(win.sigview.store), 2)

            # Ended sessions stay listed, greyed, as "ended".
            f.end()
            win.refresh()
            row = next(r for r in win.store if r[win.C_SID] == f.sid)
            self.assertEqual(row[win.C_STATUS], "ended")

            # Closing hides to the tray when there is a tray icon, else quits.
            win._on_delete()
            if win.indicator is not None:
                self.assertEqual(quit_called, [])
            else:
                self.assertEqual(quit_called, [1])
        finally:
            win.destroy()
            self.pump()

    def test_large_log_shows_claude_only_in_older_part_and_full_recent(self):
        f = self.fake("5678abcd-0000")
        big = "x" * 2000
        f.assistant("early-claude-line")
        f.append({"type": "user", "timestamp": "2026-12-23T00:00:00Z",
                 "message": {"role": "user", "content": "early-user-noise"}})
        for i in range(250):                       # > 500 KB
            f.append({"type": "user", "timestamp": "2026-12-23T00:00:01Z",
                     "message": {"role": "user", "content": f"pad {i} {big}"}})
        f.append({"type": "user", "timestamp": "2026-12-23T00:00:02Z",
                 "message": {"role": "user", "content": "recent-user-line"}})
        f.assistant("recent-claude-line")
        win = self.gui.MainWindow(lambda: None)
        try:
            self.assertTrue(win.select(f.sid[:8]))
            self.pump()
            buf = win.logview.buf
            text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
            self.assertIn("trimmed to Claude lines only", text)
            self.assertIn("early-claude-line", text)
            self.assertNotIn("early-user-noise", text)
            self.assertIn("recent-user-line", text)
            self.assertIn("recent-claude-line", text)
        finally:
            win.destroy()
            self.pump()


if __name__ == "__main__":
    unittest.main()



@unittest.skipUnless(HAVE_DISPLAY, "needs an X display")
class TestGuiWaitStatesAndGate(Base):
    def setUp(self):
        super().setUp()
        os.environ["CLAUDE_LOG_APP_NO_TRAY"] = "1"
        self.addCleanup(os.environ.pop, "CLAUDE_LOG_APP_NO_TRAY", None)
        from claude_log_app import gui, procusage
        self.gui, self.procusage = gui, procusage
        self.Gtk = gui.Gtk

    def pump(self):
        while self.Gtk.events_pending():
            self.Gtk.main_iteration_do(False)

    def row(self, win, sid):
        return next(r for r in win.store if r[win.C_SID] == sid)

    def test_state_column_shows_wait_states(self):
        f = self.fake("9999abcd-0000", name="fake-wait-session")
        waits = {}
        orig = self.procusage.wait_states
        self.procusage.wait_states = lambda pids, *a, **k: {p: waits.get(p) for p in pids}
        self.addCleanup(setattr, self.procusage, "wait_states", orig)
        win = self.gui.MainWindow(lambda: None, watch=False)
        try:
            r = self.row(win, f.sid)
            self.assertEqual(r[win.C_STATUS], "busy")
            self.assertEqual(r[win.C_STATUS_FG], "#000000")
            for wait in ("waiting (lock)", "waiting (RAM)", "waiting (popup)"):
                waits[f.pid] = wait
                win.refresh()
                r = self.row(win, f.sid)
                self.assertEqual(r[win.C_STATUS], wait)
                self.assertEqual(r[win.C_STATUS_FG], self.gui.WAIT_COLOURS[wait])
                self.assertIn(wait, r[win.C_TIP])
            waits[f.pid] = None
            win.refresh()
            self.assertEqual(self.row(win, f.sid)[win.C_STATUS], "busy")
            # ended sessions are never shown as waiting
            waits[f.pid] = "waiting (lock)"
            f.end()
            win.refresh()
            self.assertEqual(self.row(win, f.sid)[win.C_STATUS], "ended")
        finally:
            win.destroy()
            self.pump()

    def test_build_preset_toggle_and_settings_spins(self):
        from claude_log_app import config
        win = self.gui.MainWindow(lambda: None, watch=False)
        try:
            pb, sv = win.preset_buttons, win.settings_view
            self.assertTrue(pb["custom"].get_active())        # defaults 2500/180/2
            self.assertEqual(int(sv.gate_spins["dotnetGatedBuildCores"].get_value()), 2)

            pb["away"].set_active(True)
            self.pump()
            d = json.loads(paths_config().read_text())
            self.assertEqual((d["dotnetGatedMinFreeRamMb"], d["dotnetGatedMaxRamWaitSeconds"],
                              d["dotnetGatedBuildCores"]), (1500, 60, 6))
            self.assertTrue(pb["away"].get_active())
            self.assertEqual(int(sv.gate_spins["dotnetGatedMinFreeRamMb"].get_value()), 1500)

            pb["background"].set_active(True)
            self.pump()
            self.assertEqual(config.gate_values(config.load_config()), (4000, 180, 2))
            self.assertTrue(pb["background"].get_active())

            # manual edit -> Custom, saved immediately
            sv.gate_spins["dotnetGatedBuildCores"].set_value(3)
            self.pump()
            self.assertEqual(config.gate_values(config.load_config()), (4000, 180, 3))
            self.assertTrue(pb["custom"].get_active())
            self.assertIn("Custom", sv.gate_note.get_text())

            # clicking Custom changes nothing
            pb["custom"].set_active(True)
            self.assertEqual(config.gate_values(config.load_config()), (4000, 180, 3))

            # saving the JSON editor updates the spins and the toggle
            sv.text.get_buffer().set_text(json.dumps(
                {"dotnetGatedMinFreeRamMb": 1500, "dotnetGatedMaxRamWaitSeconds": 60,
                 "dotnetGatedBuildCores": 6}))
            sv._save()
            self.pump()
            self.assertTrue(pb["away"].get_active())
            self.assertEqual(int(sv.gate_spins["dotnetGatedBuildCores"].get_value()), 6)
        finally:
            win.destroy()
            self.pump()


def paths_config():
    from claude_log_app import paths
    return paths.config_file()



@unittest.skipUnless(HAVE_DISPLAY, "needs an X display")
class TestGuiChildrenColumn(Base):
    def setUp(self):
        super().setUp()
        os.environ["CLAUDE_LOG_APP_NO_TRAY"] = "1"
        self.addCleanup(os.environ.pop, "CLAUDE_LOG_APP_NO_TRAY", None)
        from claude_log_app import gui
        self.gui = gui
        self.Gtk = gui.Gtk

    def pump(self):
        while self.Gtk.events_pending():
            self.Gtk.main_iteration_do(False)

    def test_children_column_counts_descendants(self):
        f = self.fake("aaaa1111-0000", name="fake-kids-session")
        from claude_log_app import procusage
        win = self.gui.MainWindow(lambda: None, watch=False)
        try:
            titles = [c.get_title() for c in win.tree.get_columns()]
            self.assertEqual(titles[titles.index("Mem") + 1], "Children")
            row = next(r for r in win.store if r[win.C_SID] == f.sid)
            table = procusage.read_proc_table()
            expected = len(procusage.subtree(f.pid, procusage.children_map(table), table)) - 1
            self.assertEqual(row[win.C_KIDS], str(expected))
            self.assertIn("child process", row[win.C_TIP])
            f.end()
            win.refresh()
            row = next(r for r in win.store if r[win.C_SID] == f.sid)
            self.assertEqual(row[win.C_KIDS], "")
        finally:
            win.destroy()
            self.pump()

    def test_children_column_with_fake_usage(self):
        f = self.fake("bbbb1111-0000", name="fake-kids-usage")
        win = self.gui.MainWindow(lambda: None, watch=False)
        try:
            orig = win.usage.sample
            win.usage.sample = lambda pids: {p: (5.0, 1024 * 1024, 15) for p in pids}
            win.refresh()
            row = next(r for r in win.store if r[win.C_SID] == f.sid)
            self.assertEqual(row[win.C_KIDS], "14")
            self.assertIn("14 child processes", row[win.C_TIP])
            win.usage.sample = lambda pids: {p: (0.0, 1024, 1) for p in pids}
            win.refresh()
            row = next(r for r in win.store if r[win.C_SID] == f.sid)
            self.assertEqual(row[win.C_KIDS], "0")
            self.assertIn("0 child processes", row[win.C_TIP])
            win.usage.sample = orig
        finally:
            win.destroy()
            self.pump()
