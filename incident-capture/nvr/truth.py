"""Client-side truth (sysbench per-second reports) and incident labels (design 5, 13.3, 13.8).

Truth is never a policy input. sysbench reports p99 0 for a second in which no transaction finished; with
the load running that is a stall, so it is read as an infinite p99 (above any normal). A label is p99 or (errors + reconnects)/s above 4x its own trailing 10-min
normal for at least 15 s, after a 10-min warm-up. Seconds above 4x never enter the normal. An incident within
15 s of missing truth (ramp-up after a sysbench start, a gap, an unparsable second) is excluded for every
policy alike. PostgreSQL latency is pgbench's lat minus its schedule lag (execution time, not queue wait).
"""
import re
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import numpy as np

LINE = re.compile(r"^(\S+?)Z? \[ *(\d+)s \] thds: \d+ tps: ([\d.]+).*?lat \(ms,99%\): ([\d.]+) "
                  r"err/s: ([\d.]+) reconn/s: ([\d.]+)")
PGB_LINE = re.compile(r"^(\S+?)Z? progress: (\d+)\.\d s, ([\d.]+) tps, lat ([\d.]+|NaN) ms stddev ([\d.]+|NaN)"
                      r"(?:, (\d+) failed)?(?:, lag ([\d.]+) ms)?(?:,|\s*$)")
STALL = float("inf")     # a second with load running and no transaction finished: worse than any latency
RAMP_REPORTS = 30
WINDOW_S = 600
WARMUP_S = 600
FACTOR = 4.0
MIN_S = 15
ERR_FLOOR = 1.0          # errors/s that count as "above" when the normal is zero
EDGE_S = 15              # missing truth this close to an incident excludes it
RECOMPUTE_S = 10


@dataclass(frozen=True)
class Incident:
    svc: str
    start: int
    end: int
    excluded: bool = False


def _epoch_f(stamp: str) -> float:
    base = stamp.rstrip("Z")
    if "." in base:
        head, frac = base.split(".", 1)
        base = f"{head}.{frac[:6]}"
    return datetime.fromisoformat(base + "+00:00").timestamp()


def parse_truth(path: Path) -> list[tuple[int, float | None, float | None]]:
    """A report's second is its segment's start + its own [ Ns ] counter (design 15.6): reports written late or
    early by a fraction of a second keep distinct seconds. A counter that does not grow starts a new segment."""
    segments: list[list] = []
    last_n = None
    for line in Path(path).read_text(errors="replace").splitlines():
        m = LINE.match(line)
        if not m:
            continue
        n = int(m.group(2))
        if last_n is None or n <= last_n:
            segments.append([])
        last_n = n
        segments[-1].append((n, m))
    by_t: dict[int, tuple[float | None, float | None]] = {}
    for seg in segments:
        # the start is the earliest (stamp - counter): a report written late cannot shift the segment
        base = int(np.floor(min(_epoch_f(m.group(1)) - n for n, m in seg)))
        for n, m in seg:
            by_t[base + n] = _reading(n, m)
    return [(t, *by_t[t]) for t in sorted(by_t)]


def _reading(n: int, m) -> tuple[float | None, float | None]:
    if n <= RAMP_REPORTS:
        return (None, None)
    tps = float(m.group(3))
    p99 = STALL if tps == 0 else float(m.group(4))
    return (p99, float(m.group(5)) + float(m.group(6)))


def parse_pgbench(path: Path) -> list[tuple[int, float | None, float | None]]:
    """pgbench -P 1 progress lines (docker --timestamps prefix), same shape and segment rule as parse_truth. The
    latency is the interval's mean (pgbench reports no p99); `failed` is the count for that interval, so it is the
    per-second failure rate at -P 1; an older format without it reads 0. A cut line does not match and is skipped."""
    segments: list[list] = []
    last_n = None
    for line in Path(path).read_text(errors="replace").splitlines():
        m = PGB_LINE.match(line)
        if not m:
            continue
        n = int(m.group(2))
        if last_n is None or n <= last_n:
            segments.append([])
        last_n = n
        segments[-1].append((n, m))
    by_t: dict[int, tuple[float | None, float | None]] = {}
    for seg in segments:
        base = int(np.floor(min(_epoch_f(m.group(1)) - n for n, m in seg)))
        for n, m in seg:
            by_t[base + n] = _pg_reading(n, m)
    return [(t, *by_t[t]) for t in sorted(by_t)]


def _pg_reading(n: int, m) -> tuple[float | None, float | None]:
    if n <= RAMP_REPORTS:
        return (None, None)
    tps = float(m.group(3))
    if tps == 0:
        lat = STALL
    elif m.group(4) == "NaN":
        return (None, None)
    else:
        lat = float(m.group(4))
        if m.group(7) is not None:
            lat = max(lat - float(m.group(7)), 0.001)
    return (lat, float(m.group(6) or 0))   # per -P 1 interval, whatever the counter gap


class _Rolling:
    def __init__(self):
        self.hist: deque[tuple[int, float]] = deque()
        self.value: float | None = None
        self._at = None

    def add(self, t: int, v: float) -> None:
        self.hist.append((t, v))

    def current(self, t: int) -> float | None:
        if self._at is None or t - self._at >= RECOMPUTE_S:
            while self.hist and self.hist[0][0] < t - WINDOW_S:
                self.hist.popleft()
            self.value = float(np.median([v for _, v in self.hist])) if self.hist else None
            self._at = t
        return self.value


def labels(truth: list[tuple[int, float | None, float | None]], svc: str) -> list[Incident]:
    if not truth:
        return []
    have = {t: (p, e) for t, p, e in truth}
    first, last = truth[0][0], truth[-1][0]
    p_norm, e_norm = _Rolling(), _Rolling()
    missing: set[int] = set()
    runs: list[tuple[int, int]] = []
    run_start = None
    for t in range(first, last + 1):
        p, e = have.get(t, (None, None))
        above = False
        if p is None or e is None:
            missing.add(t)
        else:
            pn, en = p_norm.current(t), e_norm.current(t)
            if t - first >= WARMUP_S and pn is not None and en is not None:
                above = p > FACTOR * pn or e > max(FACTOR * en, ERR_FLOOR)
            if not above:
                p_norm.add(t, p)
                e_norm.add(t, e)
        if above:
            run_start = t if run_start is None else run_start
        else:
            if run_start is not None and t - run_start >= MIN_S:
                runs.append((run_start, t - 1))
            run_start = None
    if run_start is not None and last + 1 - run_start >= MIN_S:
        runs.append((run_start, last))
    out = []
    for s, e in runs:
        excluded = any(x in missing for x in range(s - EDGE_S, e + EDGE_S + 1))
        out.append(Incident(svc, s, e, excluded))
    return out
