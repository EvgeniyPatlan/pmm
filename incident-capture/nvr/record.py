"""One-connection recorder for the network-vs-rules comparison (design section 5).

Once a second it reads named global_status rows; every 5 s it reads the statement latency histogram and
keeps p99 over the last 15 s. Every query has MAX_EXECUTION_TIME(200) and a LIMIT; statement text is never
read. A lost connection gives a missing row and a reconnect with backoff; only one connection is ever open.
"""
import json
import re
import time
from collections import deque
from collections.abc import Callable
from pathlib import Path

import pymysql

from spike.sampler import histogram_quantile, rate

HINT = "/*+ MAX_EXECUTION_TIME(200) */"
GAUGES = ("Threads_running", "Threads_connected", "Innodb_row_lock_current_waits")
COUNTERS = ("Questions", "Connections", "Aborted_connects", "Innodb_row_lock_waits", "Innodb_row_lock_time",
            "Innodb_buffer_pool_reads", "Innodb_rows_read", "Created_tmp_disk_tables", "Select_scan")
_NAMES = ",".join(f"'{n}'" for n in GAUGES + COUNTERS)
SQL_STATUS = (f"SELECT {HINT} VARIABLE_NAME AS name, VARIABLE_VALUE AS val FROM performance_schema.global_status "
              f"WHERE VARIABLE_NAME IN ({_NAMES}) LIMIT 20")
SQL_HIST = (f"SELECT {HINT} BUCKET_TIMER_HIGH AS hi, COUNT_BUCKET AS n "
            "FROM performance_schema.events_statements_histogram_global WHERE COUNT_BUCKET > 0 "
            "ORDER BY BUCKET_NUMBER LIMIT 500")
SQL_MAX_CONNECTIONS = f"SELECT {HINT} @@max_connections AS v LIMIT 1"
# Same disks as agent/agents/atc/host/host.go (diskName in Reader.Read) and the same busy share as its diskDeltas:
# the busiest disk's (io_ticks delta, field 13 of /proc/diskstats) / 1000 / dt; a counter that went backwards leaves
# its disk out.
DISK_NAME = re.compile(r"^(sd[a-z]+|vd[a-z]+|xvd[a-z]+|nvme\d+n\d+|mmcblk\d+)$")
DISKSTATS = "/proc/diskstats"
HIST_EVERY_S = 5.0
HIST_WINDOW_S = 15.0
BACKOFF_FIRST_S, BACKOFF_MAX_S = 1.0, 30.0


def read_diskstats(path: str = DISKSTATS) -> str:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


def parse_busy_ms(text: str) -> dict[str, float]:
    """Milliseconds spent doing I/O per whole disk (host.go skips partitions and loop/ram devices by name)."""
    out = {}
    for line in text.splitlines():
        f = line.split()
        if len(f) > 12 and DISK_NAME.match(f[2]):
            try:
                out[f[2]] = float(f[12])
            except ValueError:
                continue
    return out


def disk_busy(prev: dict[str, float], cur: dict[str, float], dt: float) -> float | None:
    best = None
    for disk, ms in cur.items():
        if disk in prev and ms >= prev[disk] and dt > 0:
            b = (ms - prev[disk]) / 1000.0 / dt
            if best is None or b > best:
                best = b
    return best


def _lost(exc: Exception) -> bool:
    return isinstance(exc, (pymysql.err.Error, OSError))


class Recorder:
    def __init__(self, conn_factory: Callable, service: str, clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep,
                 diskstats: Callable[[], str] = read_diskstats):
        self.conn_factory = conn_factory
        self.service = service
        self.clock = clock
        self.diskstats = diskstats
        self._max_conn: int | None = None
        self._disk_prev: tuple[float, dict[str, float]] | None = None
        self.sleep = sleep
        self.conn = None
        self._backoff = BACKOFF_FIRST_S
        self._retry_at = 0.0
        self._prev: tuple[float, dict[str, float]] | None = None
        self._hists: deque[tuple[float, dict[int, int]]] = deque()
        self._hist_at = None
        self._p99_ms: float | None = None

    def _missing(self, t: float) -> dict:
        return {"t": t, "svc": self.service, "ok": False, "g": {}, "r": {}, "p99_ms": None}

    def _drop(self, t: float) -> None:
        if self.conn is not None:
            try:
                self.conn.close()
            except Exception:  # noqa: BLE001 - the connection is gone either way
                pass
        self.conn = None
        self._max_conn = None
        self._retry_at = t + self._backoff
        self._backoff = min(self._backoff * 2, BACKOFF_MAX_S)

    def _query(self, sql: str) -> list[dict]:
        with self.conn.cursor() as cur:
            cur.execute(sql)
            return list(cur.fetchall())

    def tick(self) -> dict:
        t = self.clock()
        if self.conn is None:
            if t < self._retry_at:
                return self._missing(t)
            try:
                self.conn = self.conn_factory()
            except Exception as exc:  # noqa: BLE001
                if not _lost(exc):
                    raise
                self._drop(t)
                return self._missing(t)
        try:
            if self._max_conn is None:
                got = self._query(SQL_MAX_CONNECTIONS)
                self._max_conn = int(float(got[0]["v"])) if got else None  # asked again next second
            status = {r["name"]: float(r["val"]) for r in self._query(SQL_STATUS)}
            if self._hist_at is None or t - self._hist_at >= HIST_EVERY_S - 0.5:
                self._refresh_p99(t, self._query(SQL_HIST))
        except Exception as exc:  # noqa: BLE001
            if not _lost(exc):
                raise
            self._drop(t)
            return self._missing(t)
        self._backoff = BACKOFF_FIRST_S
        rates = {}
        for name in COUNTERS:
            if self._prev is None or name not in status or name not in self._prev[1]:
                rates[name] = None
            else:
                rates[name] = rate(self._prev[1][name], status[name], t - self._prev[0])
        self._prev = (t, status)
        gauges = {n: status[n] for n in GAUGES if n in status}
        return {"t": t, "svc": self.service, "ok": True, "g": gauges, "r": rates, "p99_ms": self._p99_ms,
                "max_connections": self._max_conn, "disk_busy": self._disk_busy(t)}

    def _disk_busy(self, t: float) -> float | None:
        cur = parse_busy_ms(self.diskstats())
        prev, self._disk_prev = self._disk_prev, (t, cur)
        return None if prev is None else disk_busy(prev[1], cur, t - prev[0])

    def _refresh_p99(self, t: float, rows: list[dict]) -> None:
        snap = {int(int(r["hi"]) // 1_000_000): int(r["n"]) for r in rows}  # picoseconds -> microseconds
        self._hist_at = t
        self._hists.append((t, snap))
        while len(self._hists) > 1 and self._hists[1][0] <= t - HIST_WINDOW_S:
            self._hists.popleft()
        oldest_t, oldest = self._hists[0]
        if oldest_t >= t:
            self._p99_ms = None
            return
        q = histogram_quantile(0.99, oldest, snap)
        self._p99_ms = None if q is None else q * 1000.0

    def run(self, out_path: Path, stop_event, period: float = 1.0) -> None:
        with open(out_path, "a", encoding="utf-8") as f:
            while not stop_event.is_set():
                started = self.clock()
                f.write(json.dumps(self.tick()) + "\n")
                f.flush()
                self.sleep(max(0.0, period - (self.clock() - started)))


def connect(host: str):
    """The observing user's single connection (password from the environment, never logged)."""
    import os
    return pymysql.connect(host=host, port=3306, user="obs", password=os.environ["MYSQL_OBS_PASS"],
                           cursorclass=pymysql.cursors.DictCursor, connect_timeout=2, read_timeout=2,
                           write_timeout=2, autocommit=True)
