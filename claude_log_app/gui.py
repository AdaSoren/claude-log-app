"""GTK 3 window: sessions on the left, the selected log on the right,
a Signals tab, a Settings tab, manual signal buttons and an optional tray icon.

Everything runs on the GTK main loop with GLib timers; there are no threads:
    - every refreshSeconds (3 s): watcher tick + session list refresh + new signals
    - every second: read new lines of the selected log (tail)
Files are only read incrementally (by byte offset), so this stays light even
for logs of tens of MB.
"""

import json
import os
import re
import time
from datetime import datetime

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import GLib, Gtk, Pango  # noqa: E402

try:  # The tray icon is optional; the window works without it.
    gi.require_version("AyatanaAppIndicator3", "0.1")
    from gi.repository import AyatanaAppIndicator3 as AppIndicator  # noqa: E402
except (ValueError, ImportError):
    AppIndicator = None

from . import config, logformat, paths, procusage, sessions, signals  # noqa: E402
from .watcher import Watcher, fmt_age  # noqa: E402

APP_TITLE = "Claude Log Viewer"
# Window class "claude-log-app" so the taskbar groups it with the .desktop launcher.
GLib.set_prgname("claude-log-app")
GLib.set_application_name(APP_TITLE)
ICON_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "icon.svg")
INITIAL_LOG_BYTES = 512 * 1024     # raw-JSON tail cap
FULL_DETAIL_BYTES = 256 * 1024     # full detail for the newest half; older part shows Claude lines only
MAX_BUFFER_LINES = 12000           # older non-Claude lines are stripped above this
TRIM_LINES = 3000

# Manual buttons: (label, signal kind)
MANUAL_BUTTONS = [("Check this run", "check-run"), ("Come look", "come-look")]

# State column colour while a running session is blocked (see procusage.wait_states)
WAIT_COLOURS = {
    procusage.WAIT_LOCK: "#8d6e00",     # queued on the build lock
    procusage.WAIT_RAM: "#6a1b9a",      # dotnet-gated paused for low RAM
    procusage.WAIT_POPUP: "#e65100",    # approval popup (grokbot-gui-ask) open
}
WAIT_TOOLTIPS = {
    procusage.WAIT_LOCK: "waiting for the dotnet build lock (another build is running)",
    procusage.WAIT_RAM: "dotnet-gated is paused because free RAM is low",
    procusage.WAIT_POPUP: "waiting for an answer in the grokbot-gui-ask popup",
}

KIND_COLOURS = {
    "done": "#2e7d32", "stuck": "#c62828", "needs-answer": "#e65100",
    "ended": "#6a1b9a", "idle": "#1565c0", "stalled": "#ad1457", "pattern": "#c62828",
    "check-run": "#00695c", "come-look": "#00695c",
}


def fmt_clock(ts) -> str:
    """Local time; the date is added when it is not today."""
    if not ts:
        return "--:--:--"
    d = datetime.fromtimestamp(ts)
    if d.date() == datetime.now().date():
        return d.strftime("%H:%M:%S")
    return d.strftime("%d %b %H:%M:%S")


class LogView(Gtk.Box):
    """The right pane: header, raw toggle, and a tailing text view."""

    def __init__(self):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.session = None
        self.path = None
        self.offset = 0
        self.partial = b""
        self.raw = False

        head = Gtk.Box(spacing=8)
        self.title = Gtk.Label(xalign=0)
        self.title.set_selectable(True)
        self.title.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
        head.pack_start(self.title, True, True, 0)
        self.raw_btn = Gtk.CheckButton(label="Raw JSON")
        self.raw_btn.set_tooltip_text("Show the log lines as JSON (each cut to 2000 characters)")
        self.raw_btn.connect("toggled", self._on_raw)
        head.pack_end(self.raw_btn, False, False, 0)
        end_btn = Gtk.Button(label="Go to end")
        end_btn.connect("clicked", lambda *_: self.scroll_to_end())
        head.pack_end(end_btn, False, False, 0)
        self.pack_start(head, False, False, 0)

        self.view = Gtk.TextView(editable=False, cursor_visible=False,
                                 wrap_mode=Gtk.WrapMode.WORD_CHAR, left_margin=6, right_margin=6)
        self.buf = self.view.get_buffer()
        self.end_mark = self.buf.create_mark("end", self.buf.get_end_iter(), False)
        t = self.buf.create_tag
        t("time", foreground="#888888", family="monospace")
        t("user", foreground="#1b5e20", weight=Pango.Weight.BOLD)
        t("claude_label", foreground="#0d47a1", weight=Pango.Weight.BOLD)
        t("claude")
        t("claude_line")
        t("command", foreground="#8d4e00", family="monospace")
        t("result", foreground="#555555", family="monospace", left_margin=40)
        t("error", foreground="#c62828", family="monospace", left_margin=40)
        t("system", foreground="#777777", style=Pango.Style.ITALIC)
        t("meta", foreground="#999999", style=Pango.Style.ITALIC)
        t("raw", family="monospace", scale=0.9)
        t("note", foreground="#999999", style=Pango.Style.ITALIC, justification=Gtk.Justification.CENTER)
        self.scroller = Gtk.ScrolledWindow()
        self.scroller.add(self.view)
        self.pack_start(self.scroller, True, True, 0)
        self.show_session(None)

    # -- loading ------------------------------------------------------
    def show_session(self, s):
        """Switch to a session (None = empty view) and load the end of its log."""
        self.session = s
        self.buf.set_text("")
        self.partial = b""
        self.path = s.log_path if s else None
        if s is None:
            self.title.set_markup("<i>Select a session on the left</i>")
            return
        state = "running" if s.running else "ended"
        self.title.set_markup(
            f"<b>{GLib.markup_escape_text(s.display_name)}</b>  ·  {state}  ·  "
            f"<small>{GLib.markup_escape_text(s.cwd or '?')}</small>")
        self.title.set_tooltip_text(f"session {s.session_id}\nlog {self.path or '(not found)'}")
        if not self.path:
            self._insert_note("No log file found for this session yet.")
            self.offset = 0
            return
        try:
            size = os.path.getsize(self.path)
        except OSError:
            size = 0
        if self.raw:
            self.offset = max(0, size - INITIAL_LOG_BYTES)
            if self.offset:
                self._insert_note(f"… the first {self.offset / 1e6:.1f} MB of raw JSON are not shown "
                                  f"(open {self.path} to read them) …")
                self._skip_partial_first_line()
            self.poll(force_scroll=True)
            return

        detail_start = max(0, size - FULL_DETAIL_BYTES)
        if detail_start > 0:
            self._load_claude_only_prefix(detail_start)
            self._insert_note("── full log from here (earlier entries trimmed to Claude lines only) ──")
            self.offset = detail_start
            self._skip_partial_first_line()
        else:
            self.offset = 0
        self.poll(force_scroll=True)

    def _load_claude_only_prefix(self, end_offset: int):
        """Scan bytes 0..end_offset and insert only Claude's own text lines."""
        pos = 0
        partial = b""
        try:
            with open(self.path, "rb") as f:
                while pos < end_offset:
                    chunk = f.read(min(1024 * 1024, end_offset - pos))
                    if not chunk:
                        break
                    pos += len(chunk)
                    data = partial + chunk
                    lines = data.split(b"\n")
                    partial = lines.pop()
                    for line in lines:
                        for it in logformat.render_line(line, raw=False):
                            if it.tag == "claude":
                                self._insert_item(it)
        except OSError:
            return

    def _skip_partial_first_line(self):
        try:
            with open(self.path, "rb") as f:
                f.seek(self.offset)
                chunk = f.read(4 * 1024 * 1024)
        except OSError:
            return
        nl = chunk.find(b"\n")
        if nl >= 0:
            self.offset += nl + 1

    def _on_raw(self, btn):
        self.raw = btn.get_active()
        self.show_session(self.session)

    # -- tailing ------------------------------------------------------
    def at_bottom(self) -> bool:
        adj = self.scroller.get_vadjustment()
        return adj.get_value() >= adj.get_upper() - adj.get_page_size() - 40

    def scroll_to_end(self):
        self.buf.move_mark(self.end_mark, self.buf.get_end_iter())
        self.view.scroll_to_mark(self.end_mark, 0.0, False, 0.0, 1.0)

    def poll(self, force_scroll=False):
        """Append new complete lines of the log. Called every second."""
        if not self.path:
            return
        try:
            size = os.path.getsize(self.path)
        except OSError:
            return
        if size < self.offset:            # replaced/truncated: reload
            self.show_session(self.session)
            return
        if size == self.offset:
            return
        with open(self.path, "rb") as f:
            f.seek(self.offset)
            data = f.read(min(size - self.offset, 8 * 1024 * 1024))
        self.offset += len(data)
        data = self.partial + data
        lines = data.split(b"\n")
        self.partial = lines.pop()         # incomplete last line waits for more
        follow = force_scroll or self.at_bottom()
        for line in lines:
            for it in logformat.render_line(line, raw=self.raw):
                self._insert_item(it)
        self._trim()
        if follow:
            # Scroll after GTK has laid out the new text.
            GLib.idle_add(lambda: (self.scroll_to_end(), False)[1])

    def _insert_note(self, text):
        self.buf.insert_with_tags_by_name(self.buf.get_end_iter(), text + "\n", "note")

    def _insert_item(self, it: logformat.Item):
        end = self.buf.get_end_iter
        if it.tag == "claude":
            self.buf.insert_with_tags_by_name(end(), fmt_clock(it.ts) + "  ", "time", "claude_line")
            self.buf.insert_with_tags_by_name(end(), "Claude: ", "claude_label", "claude_line")
            self.buf.insert_with_tags_by_name(end(), it.text + "\n", "claude", "claude_line")
            return
        self.buf.insert_with_tags_by_name(end(), fmt_clock(it.ts) + "  ", "time")
        if False:
            pass
        elif it.tag == "user":
            self.buf.insert_with_tags_by_name(end(), "Prompt: ", "user")
            self.buf.insert(end(), it.text + "\n")
        elif it.tag == "error":
            self.buf.insert_with_tags_by_name(end(), "✗ " + it.text + "\n", "error")
        elif it.tag == "result":
            self.buf.insert_with_tags_by_name(end(), "↳ " + it.text + "\n", "result")
        else:
            self.buf.insert_with_tags_by_name(end(), it.text + "\n", it.tag)

    def _trim(self):
        n = self.buf.get_line_count()
        if n <= MAX_BUFFER_LINES:
            return
        if self.raw:
            start = self.buf.get_start_iter()
            cut = self.buf.get_iter_at_line(TRIM_LINES)
            self.buf.delete(start, cut)
            return
        # Strip non-Claude lines from the older half while keeping Claude's own lines.
        claude_tag = self.buf.get_tag_table().lookup("claude_line")
        scan_until = max(TRIM_LINES, n - MAX_BUFFER_LINES // 2)
        ranges = []
        run_start = None
        for line_no in range(min(scan_until, n - 1)):
            it = self.buf.get_iter_at_line(line_no)
            is_claude = claude_tag is not None and it.has_tag(claude_tag)
            if not is_claude:
                if run_start is None:
                    run_start = line_no
            elif run_start is not None:
                ranges.append((run_start, line_no))
                run_start = None
        if run_start is not None:
            ranges.append((run_start, min(scan_until, n - 1)))
        for a, b in reversed(ranges):
            self.buf.delete(self.buf.get_iter_at_line(a), self.buf.get_iter_at_line(b))


class SignalsView(Gtk.Box):
    """The Signals tab: recent signals, newest first."""

    COLS = ("Time", "Kind", "Source", "Session", "Note")

    def __init__(self):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.offset = 0
        # time, kind, source, session, note, colour, tooltip
        self.store = Gtk.ListStore(str, str, str, str, str, str, str)
        tv = Gtk.TreeView(model=self.store)
        tv.set_tooltip_column(6)
        for i, title in enumerate(self.COLS):
            r = Gtk.CellRendererText()
            if title == "Note":
                r.set_property("ellipsize", Pango.EllipsizeMode.END)
            col = Gtk.TreeViewColumn(title, r, text=i)
            if title == "Kind":
                col.add_attribute(r, "foreground", 5)
                r.set_property("weight", Pango.Weight.BOLD)
            col.set_resizable(True)
            col.set_expand(title == "Note")
            tv.append_column(col)
        sw = Gtk.ScrolledWindow()
        sw.add(tv)
        info = Gtk.Label(xalign=0)
        info.set_markup(f"<small>Record: {GLib.markup_escape_text(str(paths.signals_file()))}"
                        "  ·  hover a row for the full signal</small>")
        info.set_selectable(True)
        self.pack_start(info, False, False, 0)
        self.pack_start(sw, True, True, 0)
        for s in signals.tail_signals(200):
            self._add(s)
        try:
            self.offset = os.path.getsize(paths.signals_file())
        except OSError:
            self.offset = 0

    def _add(self, s: dict):
        ts = logformat.parse_ts(s.get("time"))
        kind = s.get("kind", "")
        who = s.get("name") or (s.get("session") or "")[:8]
        self.store.insert(0, [fmt_clock(ts), kind, s.get("source", ""), who, s.get("note", ""),
                              KIND_COLOURS.get(kind, "#333333"),
                              json.dumps(s, indent=1, ensure_ascii=False)[:3000]])
        if len(self.store) > 500:
            self.store.remove(self.store.get_iter(len(self.store) - 1))

    def poll(self):
        new, self.offset = signals.read_signals(paths.signals_file(), self.offset)
        for s in new:
            self._add(s)
        return new


GATE_FIELDS = (
    # (config key, label, tooltip)
    ("dotnetGatedMinFreeRamMb", "Minimum free RAM (MB)",
     "dotnet-gated waits before a build/test while available RAM is below this.\n0 = never wait for RAM."),
    ("dotnetGatedMaxRamWaitSeconds", "Max RAM wait (seconds)",
     "Longest dotnet-gated waits for free RAM before going ahead anyway.\n0 = do not wait."),
    ("dotnetGatedBuildCores", "Build cores (-m)",
     "Parallel build cores (-m:N) for heavy dotnet commands that do not pass -m themselves. 1-16."),
)


class SettingsView(Gtk.Box):
    """The Settings tab: edit config.json in place."""

    def __init__(self, on_saved):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.on_saved = on_saved
        self._loading_gate = False

        # --- build gate (dotnet-gated) controls
        gate = Gtk.Frame(label="Build gate (dotnet-gated)")
        grid = Gtk.Grid(column_spacing=8, row_spacing=4, margin=6)
        gate.add(grid)
        self.gate_spins = {}
        for row_i, (key, label, tip) in enumerate(GATE_FIELDS):
            default, minimum, maximum = config.INT_LIMITS[key]
            lab = Gtk.Label(label=label, xalign=0)
            spin = Gtk.SpinButton.new_with_range(minimum, maximum, 1)
            spin.set_numeric(True)
            spin.set_tooltip_text(tip)
            lab.set_tooltip_text(tip)
            spin.connect("value-changed", self._gate_spin_changed)
            grid.attach(lab, 0, row_i, 1, 1)
            grid.attach(spin, 1, row_i, 1, 1)
            self.gate_spins[key] = spin
        self.gate_note = Gtk.Label(xalign=0)
        grid.attach(self.gate_note, 2, 0, 1, len(GATE_FIELDS))
        note = Gtk.Label(xalign=0)
        note.set_markup("<small>Saved immediately. dotnet-gated re-reads the RAM limits every 5 s "
                        "while it waits, and uses the build cores for the next build/test. "
                        "Environment variables DOTNET_GATED_MIN_MB / DOTNET_GATED_MAX_WAIT_S / "
                        "DOTNET_GATED_CORES override these.</small>")
        note.set_line_wrap(True)
        grid.attach(note, 0, len(GATE_FIELDS), 3, 1)
        self.pack_start(gate, False, False, 0)
        lab = Gtk.Label(xalign=0)
        lab.set_line_wrap(True)
        lab.set_markup(
            f"<b>{GLib.markup_escape_text(str(paths.config_file()))}</b>\n"
            "<small>watchPatterns: {\"name\", \"pattern\", \"regex\": true/false, "
            "\"scope\": \"errors\" | \"tool_errors\" | \"claude\" | \"all\"}. "
            "Plain text patterns are case-insensitive. notifyCommand: a shell command "
            "(or argv list) run with each new signal's JSON on stdin; null = off. "
            "Times are in seconds. See README.md.</small>")
        self.pack_start(lab, False, False, 0)
        self.text = Gtk.TextView(monospace=True, left_margin=6)
        sw = Gtk.ScrolledWindow()
        sw.add(self.text)
        self.pack_start(sw, True, True, 0)
        row = Gtk.Box(spacing=6)
        save = Gtk.Button(label="Save")
        save.connect("clicked", self._save)
        reload_ = Gtk.Button(label="Reload from file")
        reload_.connect("clicked", lambda *_: self.load())
        self.msg = Gtk.Label(xalign=0)
        row.pack_start(save, False, False, 0)
        row.pack_start(reload_, False, False, 0)
        row.pack_start(self.msg, True, True, 0)
        self.pack_start(row, False, False, 0)
        self.load()

    def load(self):
        cfg = config.load_config()
        err = cfg.pop("_error", None)
        self.text.get_buffer().set_text(json.dumps(cfg, indent=2))
        self.msg.set_text(f"Error in file (defaults shown): {err}" if err else "")
        self.sync_gate(cfg)

    def sync_gate(self, cfg=None):
        """Show the build-gate values from the config (without re-saving them)."""
        cfg = cfg if cfg is not None else config.load_config()
        vals = config.gate_values(cfg)
        self._loading_gate = True
        try:
            for (key, _, _), v in zip(GATE_FIELDS, vals):
                if int(self.gate_spins[key].get_value()) != v:
                    self.gate_spins[key].set_value(v)
        finally:
            self._loading_gate = False
        preset = config.gate_preset(cfg)
        self.gate_note.set_text({"background": "preset: Background", "away": "preset: Away"}
                                .get(preset, "preset: Custom"))

    def _gate_spin_changed(self, spin):
        if self._loading_gate:
            return
        values = {key: int(sp.get_value()) for key, sp in self.gate_spins.items()}
        try:
            config.update_gate_settings(**values)
        except (OSError, ValueError) as e:
            self.msg.set_markup(f"<span foreground='#c62828'>Not saved: "
                                f"{GLib.markup_escape_text(str(e))}</span>")
            self.sync_gate()
            return
        self.on_saved()

    def _save(self, *_):
        b = self.text.get_buffer()
        txt = b.get_text(b.get_start_iter(), b.get_end_iter(), False)
        try:
            cfg = json.loads(txt)
            if not isinstance(cfg, dict):
                raise ValueError("the top level must be a JSON object { ... }")
            for p in cfg.get("watchPatterns") or []:
                if p.get("regex"):
                    re.compile(p.get("pattern", ""))
        except (ValueError, re.error, AttributeError) as e:
            self.msg.set_markup(f"<span foreground='#c62828'>Not saved: "
                                f"{GLib.markup_escape_text(str(e))}</span>")
            return
        config.save_config(cfg)
        self.msg.set_text(f"Saved {time.strftime('%H:%M:%S')}")
        self.on_saved()
        self.load()
        self.on_saved()


class MainWindow(Gtk.Window):
    # Session list columns (C_STATE is kept for the tooltip/sorting helpers)
    C_SID, C_NAME, C_FOLDER, C_STATUS, C_STATE, C_LAST, C_SORT, C_TIP, C_FG, C_BOT, C_CPU, C_MEM, \
        C_STATUS_FG, C_KIDS = range(14)

    def __init__(self, app_quit, watch=True):
        super().__init__(title=APP_TITLE)
        self.app_quit = app_quit
        self.cfg = config.load_config(create=True)
        self.watcher = Watcher(self.cfg)
        self.watching = watch and self.watcher.acquire_lock()
        self.lock_note = "" if self.watching else (
            "another copy of the app is sending the automatic signals; this window only views"
            if watch else "automatic signals off (--no-watch)")
        self.sessions = {}
        self.indicator = None
        self.set_default_size(1250, 780)
        self.set_position(Gtk.WindowPosition.CENTER)
        if os.path.exists(ICON_PATH):
            self.set_icon_from_file(ICON_PATH)
        self.connect("delete-event", self._on_delete)

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, margin=6)
        self.add(outer)
        nb = self.notebook = Gtk.Notebook()
        outer.pack_start(nb, True, True, 0)

        # --- Logs tab
        paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        paned.set_position(520)
        # sid, name, folder, status, state, last, sortkey, tooltip, foreground, bot, cpu, mem,
        # state-column foreground, children
        self.store = Gtk.ListStore(str, str, str, str, str, str, float, str, str, str, str, str, str,
                                   str)
        self.usage = procusage.UsageSampler()
        self._sig_bots = ({}, 0, None)   # session -> bot from signals.jsonl, read offset, inode
        self.store.set_sort_column_id(self.C_SORT, Gtk.SortType.DESCENDING)
        self.tree = Gtk.TreeView(model=self.store)
        self.tree.set_tooltip_column(self.C_TIP)
        for title, col_i in (("Session", self.C_NAME), ("Bot", self.C_BOT), ("State", self.C_STATUS),
                             ("CPU", self.C_CPU), ("Mem", self.C_MEM), ("Children", self.C_KIDS),
                             ("Last activity", self.C_LAST), ("Folder", self.C_FOLDER)):
            r = Gtk.CellRendererText()
            col = Gtk.TreeViewColumn(title, r, text=col_i,
                                     foreground=self.C_STATUS_FG if col_i == self.C_STATUS else self.C_FG)
            col.set_resizable(True)
            if col_i == self.C_STATUS:
                col.set_min_width(110)      # room for "waiting (popup)"
            if col_i in (self.C_CPU, self.C_MEM, self.C_KIDS):
                r.set_property("xalign", 1.0)
                col.set_alignment(1.0)
                w = Gtk.Label(label=title)
                w.show()
                col.set_widget(w)
                w.set_tooltip_text({
                    self.C_CPU:
                        "CPU used by this session and all its child processes (dotnet, tests, "
                        "compilers...), since the previous refresh.\n"
                        "Like top: 100% = one fully busy core, 600% = about six cores.",
                    self.C_MEM:
                        "Memory (resident, RSS) used by this session and all its child processes.",
                    self.C_KIDS:
                        "Number of child processes running under this session (shells, dotnet, "
                        "tests, compilers...), not counting the session process itself.",
                }[col_i])
            if col_i == self.C_NAME:
                r.set_property("weight", Pango.Weight.BOLD)
                r.set_property("ellipsize", Pango.EllipsizeMode.END)
                col.set_expand(True)
                col.set_min_width(150)
            self.tree.append_column(col)
        self.tree.get_selection().connect("changed", self._on_select)
        sw = Gtk.ScrolledWindow()
        sw.add(self.tree)
        paned.pack1(sw, False, True)
        self.logview = LogView()
        paned.pack2(self.logview, True, True)
        nb.append_page(paned, Gtk.Label(label="Logs"))

        # --- Signals tab
        self.sigview = SignalsView()
        nb.append_page(self.sigview, Gtk.Label(label="Signals"))
        # --- Settings tab
        self.settings_view = SettingsView(self._config_saved)
        nb.append_page(self.settings_view, Gtk.Label(label="Settings"))

        # --- Manual signal bar (backup for the user)
        bar = Gtk.Box(spacing=6)
        bar.pack_start(Gtk.Label(label="Signal Grokbots:"), False, False, 0)
        self.note = Gtk.Entry(placeholder_text="optional note")
        self.note.set_hexpand(True)
        bar.pack_start(self.note, True, True, 0)
        for label, kind in MANUAL_BUTTONS:
            b = Gtk.Button(label=label)
            b.set_tooltip_text(f'Write a "{kind}" signal (source "user") for the selected session')
            b.connect("clicked", self._manual_signal, kind)
            bar.pack_start(b, False, False, 0)
        # Build-gate preset: Background / Away / Custom (Custom is shown, not clicked)
        bar.pack_start(Gtk.Separator(orientation=Gtk.Orientation.VERTICAL), False, False, 4)
        bar.pack_start(Gtk.Label(label="Builds:"), False, False, 0)
        self.preset_buttons = {}
        group = None
        for name, label in (("background", "Background"), ("away", "Away"), ("custom", "Custom")):
            rb = Gtk.RadioButton.new_with_label_from_widget(group, label)
            rb.set_mode(False)                  # toggle-button look
            group = group or rb
            if name == "custom":
                bg, aw = config.GATE_PRESETS["background"], config.GATE_PRESETS["away"]
                rb.set_tooltip_text("Shown when the build-gate values match neither preset. "
                                    "Change them in the Settings tab.")
            else:
                mb, secs, cores = config.GATE_PRESETS[name]
                rb.set_tooltip_text(f"dotnet-gated: wait while free RAM < {mb} MB, "
                                    f"at most {secs} s; build with -m:{cores}")
            rb.connect("toggled", self._preset_toggled, name)
            bar.pack_start(rb, False, False, 0)
            self.preset_buttons[name] = rb
        self._preset_syncing = False
        self._sync_preset_buttons()
        outer.pack_start(bar, False, False, 0)

        self.status = Gtk.Label(xalign=0)
        self.status.set_ellipsize(Pango.EllipsizeMode.END)
        outer.pack_start(self.status, False, False, 0)

        self._setup_tray()
        self.refresh()
        GLib.timeout_add_seconds(max(1, int(self.cfg.get("refreshSeconds", 3))), self._on_timer)
        GLib.timeout_add(1000, self._on_tail_timer)

    # -- tray -----------------------------------------------------------
    def _setup_tray(self):
        # CLAUDE_LOG_APP_NO_TRAY=1 turns the tray icon off (used by the tests).
        if AppIndicator is None or os.environ.get("CLAUDE_LOG_APP_NO_TRAY"):
            return
        try:
            ind = AppIndicator.Indicator.new(
                "claude-log-app", "utilities-terminal",
                AppIndicator.IndicatorCategory.APPLICATION_STATUS)
            if os.path.exists(ICON_PATH):
                ind.set_icon_full(ICON_PATH, APP_TITLE)
            ind.set_title(APP_TITLE)
            menu = Gtk.Menu()
            show = Gtk.MenuItem(label="Show")
            show.connect("activate", lambda *_: self.show_window())
            quit_ = Gtk.MenuItem(label="Quit")
            quit_.connect("activate", lambda *_: self.app_quit())
            menu.append(show)
            menu.append(quit_)
            menu.show_all()
            ind.set_menu(menu)
            ind.set_secondary_activate_target(show)   # middle click = Show
            ind.set_status(AppIndicator.IndicatorStatus.ACTIVE)
            self.indicator = ind
        except Exception as e:  # a tray problem must never stop the app
            self.indicator = None
            print(f"claude-log-app: no tray icon: {e}")

    def show_window(self):
        self.show_all()
        self.deiconify()
        self.present()

    def _on_delete(self, *_):
        if self.indicator is not None and self.cfg.get("closeToTray", True):
            self.hide()           # keep watching; the tray icon brings it back
            return True
        self.app_quit()
        return True

    # -- timers ------------------------------------------------------------
    def _on_timer(self):
        try:
            self.refresh()
        except Exception as e:     # keep the timer alive whatever happens
            self.status.set_text(f"refresh error: {e}")
        return True

    def _on_tail_timer(self):
        try:
            if self.get_visible():
                self.logview.poll()
        except Exception as e:
            self.status.set_text(f"log read error: {e}")
        return True

    def refresh(self):
        now = time.time()
        if self.watching:
            self.watcher.tick(now)
            running = self.watcher.running
        else:
            running = sessions.running_sessions()
        self.sessions = sessions.list_sessions(
            float(self.cfg.get("endedSessionHours", 24)),
            remembered=self.watcher.state.get("seen"), now=now, running=running)
        self._update_store(now)
        self.sigview.poll()
        n_run = sum(1 for s in self.sessions.values() if s.running)
        parts = [f"{n_run} running, {len(self.sessions) - n_run} ended in the last "
                 f"{self.cfg.get('endedSessionHours', 24)} h",
                 "watching (automatic signals on)" if self.watching else self.lock_note,
                 f"updated {time.strftime('%H:%M:%S')}"]
        errs = self.watcher.errors[-1:] + ([self.cfg["_error"]] if self.cfg.get("_error") else [])
        if errs:
            parts.append("⚠ " + errs[-1])
        self.status.set_text("  ·  ".join(parts))

    def _status_text(self, s, waits=None) -> str:
        """busy / idle (from the session json), "... (log)" when guessed from the log.
        A running session blocked on the build lock, low RAM or a popup shows
        "waiting (lock)" / "waiting (RAM)" / "waiting (popup)" instead."""
        if not s.running:
            return "ended"
        wait = (waits or {}).get(s.pid) if s.pid else None
        if wait:
            return wait
        if s.status:
            return s.status
        tr = self.watcher.trackers.get(s.session_id)
        if tr and tr.turn:
            return "idle (log)" if tr.turn == "end_turn" else "busy (log)"
        return "?"

    def _update_store(self, now):
        try:
            usage = self.usage.sample([s.pid for s in self.sessions.values() if s.running and s.pid])
        except Exception:
            usage = {}
        try:
            waits = procusage.wait_states([s.pid for s in self.sessions.values() if s.running and s.pid])
        except Exception:
            waits = {}
        rows = {}
        it = self.store.get_iter_first()
        while it is not None:
            rows[self.store[it][self.C_SID]] = it
            it = self.store.iter_next(it)
        for sid, s in self.sessions.items():
            last = s.last_activity
            last_txt = f"{fmt_clock(last)}  ({fmt_age(now - last)} ago)" if last else "?"
            tip = (f"{s.display_name}\n{s.cwd}\nsession {sid}\npid {s.pid or '?'}\n"
                   f"log {s.log_path or '(not found)'}")
            cpu_txt = mem_txt = kids_txt = ""
            u = usage.get(s.pid) if s.running and s.pid else None
            if u is not None:
                cpu_txt = procusage.format_cpu(u[0])
                mem_txt = procusage.format_mem(u[1])
                kids = max(0, u[2] - 1)       # descendants, without the session itself
                kids_txt = str(kids)
                tip += (f"\ncpu {cpu_txt} · mem {mem_txt} · "
                        f"{kids} child process{'es' if kids != 1 else ''}")
            status_txt = self._status_text(s, waits)
            fg = "#000000" if s.running else "#888888"
            status_fg = WAIT_COLOURS.get(status_txt, fg)
            if status_txt in WAIT_TOOLTIPS:
                tip += f"\n{status_txt}: {WAIT_TOOLTIPS[status_txt]}"
            values = [sid, s.display_name, s.folder, status_txt,
                      "running" if s.running else "ended", last_txt,
                      (1e11 if s.running else 0) + (last or 0), tip,
                      fg,
                      self._bot_name(s), cpu_txt, mem_txt, status_fg, kids_txt]
            if sid in rows:
                old = list(self.store[rows[sid]])
                if old != values:
                    self.store.set_row(rows[sid], values)
            else:
                self.store.append(values)
        for sid, it in rows.items():
            if sid not in self.sessions:
                self.store.remove(it)
        # Keep the shown session's header and log path in step (it may have ended).
        cur = self.logview.session
        if cur is not None and cur.session_id in self.sessions:
            new = self.sessions[cur.session_id]
            if new.running != cur.running or (new.log_path and not cur.log_path):
                self.logview.session = new
                if new.log_path and not cur.log_path:
                    self.logview.show_session(new)

    def select(self, wanted: str, tab: int = 0) -> bool:
        """Select a session by name or (prefix of) session id; used by --select."""
        it = self.store.get_iter_first()
        while it is not None:
            row = self.store[it]
            if wanted in (row[self.C_NAME], row[self.C_SID]) or row[self.C_SID].startswith(wanted):
                self.tree.get_selection().select_iter(it)
                self.tree.scroll_to_cell(self.store.get_path(it), None, False, 0, 0)
                return True
            it = self.store.iter_next(it)
        return False

    def _selected_session(self):
        model, it = self.tree.get_selection().get_selected()
        if it is None:
            return None
        return self.sessions.get(model[it][self.C_SID])

    def _on_select(self, *_):
        s = self._selected_session()
        if s is None or (self.logview.session and s.session_id == self.logview.session.session_id):
            return
        self.logview.show_session(s)

    # -- manual signals ------------------------------------------------------
    def _signal_bots(self) -> dict:
        """{session_id: bot} from the bot field of signals.jsonl (last one wins).

        Read incrementally, so a refresh only parses newly appended lines."""
        cache, offset, ino = self._sig_bots
        path = paths.signals_file()
        try:
            st = os.stat(path)
        except OSError:
            return cache
        if ino != st.st_ino or st.st_size < offset:
            cache, offset = {}, 0
        if st.st_size > offset:
            new, offset = signals.read_signals(path, offset)
            cache = dict(cache)
            for sig in new:
                if sig.get("session") and sig.get("bot"):
                    cache[sig["session"]] = str(sig["bot"]).strip().lower()
        self._sig_bots = (cache, offset, st.st_ino)
        return cache

    def _bot_name(self, s) -> str:
        """The Grok Bot that started the session, "" if unknown.

        Running: GROKBOT_BOT from the live process environment first. Then the
        bot the watcher remembered while it ran, then the bot recorded on the
        session's signals in signals.jsonl (for sessions that ended before the
        watcher saw them, or when this window is not the watcher)."""
        bot = sessions.proc_bot(s.pid) if s.running else ""
        if not bot:
            bot = (self.watcher.state["seen"].get(s.session_id) or {}).get("bot", "") or ""
        if not bot:
            bot = self._signal_bots().get(s.session_id, "")
        return bot

    def _bot_extra(self, s) -> dict:
        """{"bot": name} for the selected session if known: GROKBOT_BOT from the
        running process, else what the watcher remembered while it ran."""
        if s is None:
            return {}
        bot = sessions.proc_bot(s.pid) if s.running else ""
        if not bot:
            bot = (self.watcher.state["seen"].get(s.session_id) or {}).get("bot", "")
        return {"bot": bot} if bot else {}

    def _manual_signal(self, _btn, kind):
        s = self._selected_session()
        note = self.note.get_text().strip()
        sig = signals.make_signal(kind, note, session=s.session_id if s else "",
                                  name=s.name if s else "", cwd=s.cwd if s else "",
                                  pid=s.pid if s and s.running else None, source="user",
                                  **self._bot_extra(s))
        try:
            proc = signals.emit(sig, self.cfg)
            if proc:
                self.watcher.hook_procs.append(proc)
        except OSError as e:
            self.status.set_text(f"could not write signal: {e}")
            return
        self.note.set_text("")
        self.sigview.poll()
        self.status.set_text(f'Sent "{kind}" for {s.display_name if s else "no session"} '
                             f"at {time.strftime('%H:%M:%S')}")

    def _config_saved(self):
        self.cfg = config.load_config()
        self.watcher.set_config(self.cfg)
        self._sync_preset_buttons()
        if hasattr(self, "settings_view"):
            self.settings_view.load()

    def _sync_preset_buttons(self):
        preset = config.gate_preset(config.load_config())
        self._preset_syncing = True
        try:
            btn = self.preset_buttons[preset]
            if not btn.get_active():
                btn.set_active(True)
            # Custom can only be reached by editing values, never by clicking it.
            self.preset_buttons["custom"].set_sensitive(preset == "custom")
        finally:
            self._preset_syncing = False

    def _preset_toggled(self, btn, name):
        if self._preset_syncing or not btn.get_active():
            return
        if name == "custom":
            self._sync_preset_buttons()
            return
        vals = dict(zip(config.GATE_KEYS, config.GATE_PRESETS[name]))
        try:
            config.update_gate_settings(**vals)
        except (OSError, ValueError) as e:
            self.status.set_text(f"could not save build preset: {e}")
            self._sync_preset_buttons()
            return
        self.cfg = config.load_config()
        self.watcher.set_config(self.cfg)
        self._sync_preset_buttons()
        if hasattr(self, "settings_view"):
            self.settings_view.load()
        mb, secs, cores = config.GATE_PRESETS[name]
        self.status.set_text(f"Build preset {btn.get_label()}: free RAM >= {mb} MB, "
                             f"max RAM wait {secs} s, -m:{cores}  (saved {time.strftime('%H:%M:%S')})")


class App:
    def __init__(self, watch=True, hidden=False, select=None, tab=0):
        self.win = MainWindow(self.quit, watch=watch)
        if select:
            self.win.select(select)
        # Notebook pages must be shown before set_current_page works, so
        # show the children first, then the window (unless starting hidden).
        self.win.get_child().show_all()
        self.win.notebook.set_current_page(tab)
        if not (hidden and self.win.indicator is not None):
            self.win.show()

    def quit(self):
        try:
            self.win.watcher.save_state()
        finally:
            Gtk.main_quit()

    def run(self):
        Gtk.main()
