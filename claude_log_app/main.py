"""Command line entry point for the app (see ./claude-log-app --help)."""

import argparse
import os
import signal
import sys
import time


def main(argv=None) -> int:
    p = argparse.ArgumentParser(
        prog="claude-log-app",
        description="Claude Code log viewer that signals the Grok Bots when a session needs attention.")
    p.add_argument("--headless", action="store_true",
                   help="no window: only run the watcher (automatic signals), printing each signal")
    p.add_argument("--no-watch", action="store_true",
                   help="window only: do not send automatic signals")
    p.add_argument("--hidden", action="store_true",
                   help="start hidden in the tray (for autostart); needs a tray icon")
    p.add_argument("--select", metavar="NAME_OR_ID",
                   help="select this session (name or session id prefix) at start")
    p.add_argument("--tab", choices=("logs", "signals", "settings"), default="logs",
                   help="tab to show at start")
    p.add_argument("--claude-dir", help="read sessions/logs from here instead of ~/.claude (testing)")
    p.add_argument("--signals-dir", help="write signals.jsonl here instead of ~/.local/share/grokbot-signals")
    p.add_argument("--config-dir", help="use config.json here instead of ~/.config/claude-log-app")
    p.add_argument("--state-dir", help="keep state here instead of ~/.local/state/claude-log-app")
    args = p.parse_args(argv)

    # Path options are passed on through the environment (see paths.py), so
    # anything started from here (e.g. notifyCommand) sees the same paths.
    for opt, var in (("claude_dir", "CLAUDE_LOG_APP_CLAUDE_DIR"),
                     ("signals_dir", "GROKBOT_SIGNALS_DIR"),
                     ("config_dir", "CLAUDE_LOG_APP_CONFIG_DIR"),
                     ("state_dir", "CLAUDE_LOG_APP_STATE_DIR")):
        value = getattr(args, opt)
        if value:
            os.environ[var] = os.path.abspath(os.path.expanduser(value))

    if args.headless:
        return run_headless()

    from . import gui   # imported late so --headless works without a display
    signal.signal(signal.SIGINT, signal.SIG_DFL)   # Ctrl+C in the terminal quits
    app = gui.App(watch=not args.no_watch, hidden=args.hidden, select=args.select,
                  tab=("logs", "signals", "settings").index(args.tab))
    app.run()
    return 0


def run_headless() -> int:
    """Watcher only, for a machine without a display or for testing."""
    from . import config, paths
    from .watcher import Watcher
    cfg = config.load_config(create=True)
    w = Watcher(cfg)
    if not w.acquire_lock():
        print(f"claude-log-app: another instance holds {paths.lock_file()}; not watching.",
              file=sys.stderr)
        return 1
    print(f"claude-log-app: watching {paths.sessions_dir()}, writing {paths.signals_file()}",
          flush=True)
    interval = max(1.0, float(cfg.get("refreshSeconds", 3)))
    try:
        while True:
            for sig in w.tick():
                print(f"{sig['time']} {sig['kind']} {sig.get('name') or sig['session'][:8]}: "
                      f"{sig['note']}", flush=True)
            for e in w.errors:
                print(f"claude-log-app: {e}", file=sys.stderr, flush=True)
            w.errors.clear()
            time.sleep(interval)
    except KeyboardInterrupt:
        w.save_state()
    return 0


if __name__ == "__main__":
    sys.exit(main())
