"""CPU and memory use of a running Claude session and all its child processes.

Reads Linux /proc directly (no extra dependencies). One sample per refresh
tick walks every numeric /proc/<pid> entry once and reads two small files:
    /proc/<pid>/stat   - parent pid, CPU time (utime + stime), start time
    /proc/<pid>/statm  - resident memory in pages
The start time tells a reused pid apart from the process that had it before.

For each session pid the whole process subtree is collected (the session
process and every descendant, e.g. dotnet, testhost, compilers, shells).

    Mem  - sum of resident memory (RSS) over the subtree.
    CPU  - change in CPU time of the subtree since the previous sample,
           divided by the wall-clock time between samples. Shown like top:
           100% = one fully busy core, so 600% means about six cores busy.
           A process first seen in this sample (started since the last one)
           counts all of its CPU time. A process that ended between samples
           is simply not counted any more, so the result can only be a bit
           low, never negative; it is clamped at >= 0 anyway.

Everything here only reads /proc; no process is signalled or changed.

Wait states (wait_states)
    A running session can be busy but blocked on something outside Claude:
    "waiting (popup)" - a descendant runs grokbot-gui-ask (approval popup)
    "waiting (lock)"  - a descendant is flock (dotnet-gated queued on the
                        build lock /tmp/dotnet-build.lock)
    "waiting (RAM)"   - a descendant sleep whose parent is dotnet-gated
                        (dotnet-gated's low-RAM loop: sleep 5)
    Priority when several apply: popup > lock > RAM.
    If the subtree also has an active dotnet process (program "dotnet", e.g.
    one of several parallel dotnet-gated calls holds the lock and is building
    while its siblings queue on flock), the session is working, not blocked:
    lock / RAM waits are then not reported. A popup still counts.
"""

import os
import time
from typing import Dict, Iterable, Optional, Tuple

PAGE_SIZE = os.sysconf("SC_PAGE_SIZE")
CLK_TCK = os.sysconf("SC_CLK_TCK")

# pid -> (ppid, cpu_ticks, start_ticks, rss_pages)
ProcTable = Dict[int, Tuple[int, int, int, int]]


def read_proc_table(proc_root: str = "/proc") -> ProcTable:
    """One pass over /proc: {pid: (ppid, utime+stime, starttime, rss_pages)}."""
    table: ProcTable = {}
    try:
        entries = os.listdir(proc_root)
    except OSError:
        return table
    for name in entries:
        if not name.isdigit():
            continue
        base = f"{proc_root}/{name}"
        try:
            with open(base + "/stat", "rb") as f:
                data = f.read().decode("utf-8", "replace")
            with open(base + "/statm", "rb") as f:
                rss_pages = int(f.read().split()[1])
        except (OSError, ValueError, IndexError):
            continue          # exited between listing and reading, or unreadable
        # The command name (field 2) is in parentheses and may contain spaces
        # or ')'. After the last ')': rest[0] = field 3.
        rest = data[data.rfind(")") + 2:].split()
        if len(rest) < 22:
            continue
        try:
            ppid = int(rest[1])            # field 4
            ticks = int(rest[11]) + int(rest[12])   # fields 14, 15: utime, stime
            start = int(rest[19])          # field 22: starttime
        except ValueError:
            continue
        table[int(name)] = (ppid, ticks, start, rss_pages)
    return table


def children_map(table: ProcTable) -> Dict[int, list]:
    kids: Dict[int, list] = {}
    for pid, (ppid, _, _, _) in table.items():
        kids.setdefault(ppid, []).append(pid)
    return kids


def subtree(pid: int, kids: Dict[int, list], table: Optional[ProcTable] = None) -> list:
    """pid and all its descendants (only pids present in the table). Cycle-safe."""
    out, seen, stack = [], set(), [pid]
    while stack:
        p = stack.pop()
        if p in seen:
            continue
        seen.add(p)
        if table is not None and p not in table:
            continue
        out.append(p)
        stack.extend(kids.get(p, ()))
    return out


def format_mem(nbytes: int) -> str:
    if nbytes >= 1024 ** 3:
        return f"{nbytes / 1024 ** 3:.1f} GB"
    if nbytes >= 1024 ** 2:
        return f"{nbytes / 1024 ** 2:.0f} MB"
    return f"{nbytes / 1024:.0f} KB"


def format_cpu(pct: Optional[float]) -> str:
    if pct is None:
        return "…"
    return f"{pct:.0f}%"


class UsageSampler:
    """Keeps the previous /proc sample so CPU% can be computed between refreshes."""

    def __init__(self, proc_root: str = "/proc", clock=time.monotonic):
        self.proc_root = proc_root
        self.clock = clock
        self._prev: Optional[ProcTable] = None
        self._prev_t: Optional[float] = None

    def sample(self, pids: Iterable[int]) -> Dict[int, Tuple[Optional[float], int, int]]:
        """{pid: (cpu_percent or None on the first sample, rss_bytes, n_processes)}.

        Pids that are not in /proc any more are left out of the result.
        """
        table = read_proc_table(self.proc_root)
        now = self.clock()
        prev, prev_t = self._prev, self._prev_t
        self._prev, self._prev_t = table, now
        kids = children_map(table)
        out = {}
        dt = (now - prev_t) if prev_t is not None else 0.0
        for pid in pids:
            if not pid or pid not in table:
                continue
            procs = subtree(pid, kids, table)
            rss = sum(table[p][3] for p in procs) * PAGE_SIZE
            cpu = None
            if prev is not None and dt > 0:
                used = 0
                for p in procs:
                    ticks, start = table[p][1], table[p][2]
                    old = prev.get(p)
                    if old is not None and old[2] == start:
                        used += max(0, ticks - old[1])
                    else:
                        used += ticks       # started since the previous sample
                cpu = max(0.0, used / CLK_TCK / dt * 100.0)
            out[pid] = (cpu, rss, len(procs))
        return out


# ------------------------------------------------------------------ wait states
WAIT_POPUP = "waiting (popup)"
WAIT_LOCK = "waiting (lock)"
WAIT_RAM = "waiting (RAM)"


def read_cmdline(pid: int, proc_root: str = "/proc") -> list:
    """argv of pid as a list of str ([] if gone, a kernel thread, or unreadable)."""
    try:
        with open(f"{proc_root}/{pid}/cmdline", "rb") as f:
            data = f.read()
    except OSError:
        return []
    return [a.decode("utf-8", "replace") for a in data.split(b"\0") if a]


def _runs(argv: list, name: str) -> bool:
    """True if the process is 'name': argv[0] is it, or it is a script passed
    to an interpreter (bash /path/dotnet-gated ..., python3 x/grokbot-gui-ask)."""
    if not argv:
        return False
    if os.path.basename(argv[0]) == name:
        return True
    interp = os.path.basename(argv[0])
    if interp in ("bash", "sh", "dash", "zsh") or interp.startswith("python"):
        for a in argv[1:]:
            if a.startswith("-"):
                continue
            return os.path.basename(a) == name
    return False


def _is_dotnet(argv: list) -> bool:
    """An active dotnet process (dotnet, /usr/lib/dotnet/dotnet ...); not the
    bash wrapper dotnet-gated and not flock."""
    return bool(argv) and os.path.basename(argv[0]) == "dotnet"


def _is_sleep(argv: list) -> bool:
    return bool(argv) and os.path.basename(argv[0]) == "sleep"


def wait_state_in_subtree(pid: int, kids: Dict[int, list], table: ProcTable,
                          proc_root: str = "/proc") -> Optional[str]:
    """Wait state of the process tree rooted at pid, or None."""
    procs = subtree(pid, kids, table)
    argv = {p: read_cmdline(p, proc_root) for p in procs}
    gated = {p for p in procs if _runs(argv[p], "dotnet-gated")}
    popup = any(_runs(argv[p], "grokbot-gui-ask") for p in procs)
    lock = any(_runs(argv[p], "flock") for p in procs)
    ram = any(_is_sleep(argv[p]) and table[p][0] in gated for p in procs)
    if popup:
        return WAIT_POPUP
    if any(_is_dotnet(argv[p]) for p in procs):
        return None                 # this session itself is building / testing
    if lock:
        return WAIT_LOCK
    if ram:
        return WAIT_RAM
    return None


def wait_states(pids: Iterable[int], proc_root: str = "/proc") -> Dict[int, Optional[str]]:
    """{pid: wait state or None} for each pid still present in /proc."""
    table = read_proc_table(proc_root)
    kids = children_map(table)
    return {pid: wait_state_in_subtree(pid, kids, table, proc_root)
            for pid in pids if pid and pid in table}
