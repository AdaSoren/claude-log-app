#!/usr/bin/env python3
"""grokbot-signal: tell the Grok Bots (the user's assistants) that a Claude run needs attention.

Usage:
    grokbot-signal <kind> [note ...] [--session <id>] [--source claude|app|user] [--bot <name>]
    grokbot-signal --tail [N]          show the last N signals (default 10)

kind: done, stuck, needs-answer, or any custom word (letters, digits, - _ .).

Appends one JSON line to ~/.local/share/grokbot-signals/signals.jsonl (or
$GROKBOT_SIGNALS_DIR/signals.jsonl). When run from inside a Claude Code session
the session id, name, cwd and pid are filled in automatically, from
CLAUDE_CODE_SESSION_ID / CLAUDE_PID or by walking up the parent processes to a
pid listed in ~/.claude/sessions. Source defaults to "claude" when a session is
found and "user" otherwise.

If ~/.config/claude-log-app/config.json has "notifyCommand", it is run with the
signal JSON on stdin.
"""

import argparse
import os
import sys

# Allow running from anywhere (the launcher in ~/.local/bin execs this file).
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))

from claude_log_app import config, sessions, signals  # noqa: E402


def main(argv=None) -> int:
    p = argparse.ArgumentParser(
        prog="grokbot-signal",
        description="Append a signal for the Grok Bots to ~/.local/share/grokbot-signals/signals.jsonl.",
        epilog="Kinds: done, stuck, needs-answer, or a custom word.")
    p.add_argument("kind", nargs="?", help="done | stuck | needs-answer | custom word")
    p.add_argument("note", nargs="*", help="one-line note (words are joined)")
    p.add_argument("--session", default=None, help="session id (default: detect the calling Claude session)")
    p.add_argument("--source", choices=signals.SOURCES, default=None,
                   help='default "claude" inside a Claude session, else "user"')
    p.add_argument("--bot", default=None, metavar="NAME",
                   help='which Grok Bot started this job, e.g. bot-a or bot-b '
                        '(default: $GROKBOT_BOT); used to route the webhook')
    p.add_argument("--tail", nargs="?", const=10, type=int, metavar="N",
                   help="print the last N signals and exit")
    p.add_argument("--quiet", "-q", action="store_true", help="do not echo the written line")
    args = p.parse_args(argv)

    if args.tail is not None:
        for s in signals.tail_signals(args.tail):
            print(f"{s.get('time','')}  {s.get('kind',''):<13} {s.get('source',''):<6} "
                  f"{(s.get('name') or s.get('session','')[:8]):<28} {s.get('note','')}")
        return 0
    if not args.kind:
        p.print_usage(sys.stderr)
        return 2

    found = sessions.find_calling_session()
    sid, name, cwd, pid = "", "", "", None
    if args.session:
        sid = args.session
        known = sessions.read_session_files().get(sid)
        if known:
            name, cwd, pid = known.name, known.cwd, known.pid
        elif found and found.session_id == sid:
            name, cwd, pid = found.name, found.cwd, found.pid
    elif found:
        sid, name, cwd, pid = found.session_id, found.name, found.cwd, found.pid
    if not cwd:
        try:
            cwd = os.getcwd()
        except OSError:
            cwd = ""
    source = args.source or ("claude" if found else "user")
    bot = (args.bot if args.bot is not None else os.environ.get("GROKBOT_BOT", "")).strip().lower()
    extra = {"bot": bot} if bot else {}

    try:
        sig = signals.make_signal(args.kind, " ".join(args.note), session=sid, name=name,
                                  cwd=cwd, pid=pid, source=source, **extra)
    except ValueError as e:
        print(f"grokbot-signal: {e}", file=sys.stderr)
        return 2
    cfg = config.load_config()
    try:
        signals.emit(sig, cfg)
    except OSError as e:
        print(f"grokbot-signal: could not write {signals.paths.signals_file()}: {e}", file=sys.stderr)
        return 1
    if not args.quiet:
        print(f"grokbot-signal: {sig['kind']} recorded in {signals.paths.signals_file()}"
              + (f" (session {name or sid[:8]})" if sid else " (no Claude session found)"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
