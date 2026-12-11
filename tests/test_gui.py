"""GUI smoke test: builds the real window against fake sessions in a temp dir.

Skipped when there is no X display. It never shows the window on screen
(it is not mapped), so it does not disturb the desktop.
"""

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

    def test_large_log_only_tail_loaded(self):
        f = self.fake("5678abcd-0000")
        big = "x" * 2000
        for i in range(600):                       # ~1.3 MB
            f.assistant(f"line {i} {big}")
        win = self.gui.MainWindow(lambda: None)
        try:
            self.assertTrue(win.select(f.sid[:8]))
            self.pump()
            buf = win.logview.buf
            text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
            self.assertIn("are not shown", text)
            self.assertIn("line 599", text)
            self.assertNotIn("line 0 ", text)
        finally:
            win.destroy()
            self.pump()


if __name__ == "__main__":
    unittest.main()
