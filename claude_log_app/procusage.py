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
