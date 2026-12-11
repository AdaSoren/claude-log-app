"""Turn Claude Code JSON Lines log entries into short readable items.

Entry types seen in real logs (~/.claude/projects/*/*.jsonl), and what we show:

    user        message.content is a string (a prompt) or a list of blocks:
                  text         -> the prompt (system-reminder blocks removed)
                  tool_result  -> first few lines of the result; is_error -> error
                isMeta / isCompactSummary entries are shown dimmed and short.
    assistant   message.content blocks:
                  text         -> Claude's reply, in full
                  tool_use     -> the command: "$ <bash command>", "Edit <file>", ...
                  thinking     -> hidden (usually empty in logs)
                isApiErrorMessage -> error (e.g. "Not logged in", limits)
    system      subtype api_error -> error with retry count; compact_boundary ->
                "conversation compacted"; level "error" -> error
    everything else (api-request*, attachment, data-flow-records, mode,
    queue-operation, last-prompt, cost-state, ...) is bookkeeping and hidden
    unless the raw view is on.

Every item also has a `scope` used by the watched patterns:
    "errors" (API / Claude Code errors), "tool_errors", "claude", "other".
"""

import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import List, Optional

# Display limits. Matching uses MATCH_LIMIT so patterns see more than is shown.
PROMPT_CHARS = 1200
RESULT_LINES = 4
RESULT_CHARS = 400
ERROR_LINES = 10
ERROR_CHARS = 1200
COMMAND_CHARS = 800
RAW_CHARS = 2000
MATCH_LIMIT = 20000

_REMINDER_RE = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)


@dataclass
class Item:
    ts: Optional[float]      # epoch seconds, None if the entry had no timestamp
    tag: str                 # user | claude | command | result | error | system | meta | raw
    text: str                # what is displayed
    scope: str = "other"     # errors | tool_errors | claude | other
    match_text: str = ""     # what the watched patterns are tested against

    def __post_init__(self):
        if not self.match_text:
            self.match_text = self.text


def parse_ts(value) -> Optional[float]:
    if not value or not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def shorten(text: str, max_chars: int, max_lines: Optional[int] = None) -> str:
    """Cut text to max_lines / max_chars and say how much was left out."""
    text = text.rstrip()
    lines = text.splitlines()
    cut_lines = 0
    if max_lines is not None and len(lines) > max_lines:
        cut_lines = len(lines) - max_lines
        text = "\n".join(lines[:max_lines])
    cut_chars = 0
    if len(text) > max_chars:
        cut_chars = len(text) - max_chars
        text = text[:max_chars]
    if cut_lines:
        text += f"  … (+{cut_lines} lines)"
    elif cut_chars:
        text += f"  … (+{cut_chars} chars)"
    return text


def block_text(content) -> str:
    """Plain text of a tool_result's content (string or list of blocks)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for b in content:
            if isinstance(b, dict):
                if b.get("type") == "text":
                    parts.append(b.get("text", ""))
                elif b.get("type") == "image":
                    parts.append("[image]")
                else:
                    parts.append(f"[{b.get('type', '?')}]")
            else:
                parts.append(str(b))
        return "\n".join(parts)
    return "" if content is None else str(content)


def describe_tool_use(name: str, inp: dict) -> str:
    """One readable line (or a few) for a tool call."""
    if not isinstance(inp, dict):
        inp = {}
    if name == "Bash":
        cmd = shorten(str(inp.get("command", "")), COMMAND_CHARS, 12)
        desc = inp.get("description")
        bg = "  [background]" if inp.get("run_in_background") else ""
        return (f"# {desc}\n" if desc else "") + "$ " + cmd + bg
    if name in ("Read", "Write", "Edit", "NotebookEdit"):
        path = inp.get("file_path") or inp.get("notebook_path") or ""
        extra = ""
        if name == "Write" and isinstance(inp.get("content"), str):
            extra = f"  ({inp['content'].count(chr(10)) + 1} lines)"
        if name == "Read" and (inp.get("offset") or inp.get("limit")):
            extra = f"  (from line {inp.get('offset', 1)}, {inp.get('limit', 'all')} lines)"
        return f"{name} {path}{extra}"
    if name in ("Grep", "Glob"):
        where = inp.get("path") or inp.get("glob") or ""
        return f"{name} {inp.get('pattern', '')!r}" + (f" in {where}" if where else "")
    if name == "WebFetch":
        return f"WebFetch {inp.get('url', '')}"
    if name == "WebSearch":
        return f"WebSearch {inp.get('query', '')!r}"
    if name in ("Task", "Agent"):
        return f"{name}: {inp.get('description', '')}"
    compact = json.dumps(inp, ensure_ascii=False, separators=(",", ":"))
    return f"{name} {shorten(compact, 200)}"


def _user_text(text: str) -> str:
    text = _REMINDER_RE.sub("", text).strip()
    return shorten(text, PROMPT_CHARS, 20)


def render_entry(obj: dict) -> List[Item]:
    """Readable items for one parsed log entry (empty list = hidden)."""
    if not isinstance(obj, dict):
        return []
    t = obj.get("type")
    ts = parse_ts(obj.get("timestamp"))
    msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
    content = msg.get("content")
    items: List[Item] = []

    if t == "user":
        if obj.get("isCompactSummary"):
            return [Item(ts, "meta", "(summary of the earlier conversation, after compaction)")]
        meta = bool(obj.get("isMeta"))
        if isinstance(content, str):
            text = _user_text(content)
            if text:
                items.append(Item(ts, "meta" if meta else "user", shorten(text, 200) if meta else text))
            return items
        if isinstance(content, list):
            for b in content:
                if not isinstance(b, dict):
                    continue
                bt = b.get("type")
                if bt == "tool_result":
                    full = block_text(b.get("content"))
                    if b.get("is_error"):
                        items.append(Item(ts, "error", shorten(full, ERROR_CHARS, ERROR_LINES) or "(error)",
                                          scope="tool_errors", match_text=full[:MATCH_LIMIT]))
                    else:
                        items.append(Item(ts, "result", shorten(full, RESULT_CHARS, RESULT_LINES) or "(no output)",
                                          match_text=full[:MATCH_LIMIT]))
                elif bt == "text":
                    text = _user_text(b.get("text", ""))
                    if text:
                        items.append(Item(ts, "meta" if meta else "user", shorten(text, 200) if meta else text))
                elif bt == "image":
                    items.append(Item(ts, "user", "[image]"))
        return items

    if t == "assistant":
        if obj.get("isApiErrorMessage") or obj.get("error"):
            text = block_text(content) or str(obj.get("error"))
            return [Item(ts, "error", f"Claude Code error: {text}", scope="errors")]
        if isinstance(content, list):
            for b in content:
                if not isinstance(b, dict):
                    continue
                bt = b.get("type")
                if bt == "text" and b.get("text", "").strip():
                    items.append(Item(ts, "claude", b["text"].strip(), scope="claude"))
                elif bt == "tool_use":
                    items.append(Item(ts, "command", describe_tool_use(b.get("name", "?"), b.get("input"))))
        elif isinstance(content, str) and content.strip():
            items.append(Item(ts, "claude", content.strip(), scope="claude"))
        return items

    if t == "system":
        sub = obj.get("subtype", "")
        if sub == "api_error":
            err = obj.get("error") or {}
            text = err.get("formatted") or err.get("message") or "API error"
            retry = ""
            if obj.get("retryAttempt"):
                retry = f" (retry {obj.get('retryAttempt')}/{obj.get('maxRetries', '?')})"
            return [Item(ts, "error", f"API error: {text}{retry}", scope="errors",
                         match_text=json.dumps(err, ensure_ascii=False)[:MATCH_LIMIT])]
        if sub == "compact_boundary":
            return [Item(ts, "system", "— conversation compacted —")]
        text = obj.get("content") or sub or "system"
        if not isinstance(text, str):
            text = json.dumps(text, ensure_ascii=False)
        if obj.get("level") == "error":
            return [Item(ts, "error", shorten(text, ERROR_CHARS, ERROR_LINES), scope="errors")]
        return [Item(ts, "system", shorten(text, 300, 3))]

    return []


def render_raw(line: bytes) -> Item:
    """The raw view: the JSON line itself, cut to RAW_CHARS."""
    text = line.decode("utf-8", "replace")
    ts = None
    m = re.search(r'"timestamp":\s*"([^"]+)"', text[:4000])
    if m:
        ts = parse_ts(m.group(1))
    if len(text) > RAW_CHARS:
        text = text[:RAW_CHARS] + f" … (+{len(text) - RAW_CHARS} chars)"
    return Item(ts, "raw", text)


def render_line(line: bytes, raw: bool = False) -> List[Item]:
    """Items for one JSONL line (bytes, without the newline)."""
    if not line.strip():
        return []
    if raw:
        return [render_raw(line)]
    try:
        obj = json.loads(line)
    except ValueError:
        return [Item(None, "error", "(unreadable log line) " + shorten(line.decode("utf-8", "replace"), 200))]
    return render_entry(obj)


# --- turn state, used by the watcher for idle detection when the session json
# has no "status" field ------------------------------------------------------

def turn_state(obj: dict):
    """(state, ts) for an entry that changes the conversation state, else None.

    state: "end_turn" - Claude finished its turn and is waiting for the user
           "working"  - anything showing work in progress (tool call, tool
                        result, new prompt)
    """
    if not isinstance(obj, dict):
        return None
    t = obj.get("type")
    ts = parse_ts(obj.get("timestamp"))
    if t == "assistant":
        msg = obj.get("message") or {}
        if obj.get("isApiErrorMessage"):
            return ("end_turn", ts)
        if msg.get("stop_reason") == "end_turn":
            return ("end_turn", ts)
        return ("working", ts)
    if t == "user" and not obj.get("isMeta"):
        return ("working", ts)
    return None
