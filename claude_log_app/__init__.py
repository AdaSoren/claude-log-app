"""Claude log viewer and Grok Bot signal app.

Modules:
    paths     - where everything lives (overridable through environment variables)
    config    - ~/.config/claude-log-app/config.json, with defaults
    signals   - the signals.jsonl record (append, read, notifyCommand hook)
    sessions  - finding running and recently ended Claude Code sessions and their logs
    logformat - turning JSON Lines log entries into readable text
    watcher   - the automatic signals (ended, idle, stalled, pattern)
    gui       - the GTK 3 window and tray icon
"""

__version__ = "0.1.0"
