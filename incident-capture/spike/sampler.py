"""One-connection MySQL sampler (spec 7.3) with self-limits (7.3 last bullets, 7.7 measuring database time).

Everything here reads from one connection. Every query is a SELECT with MAX_EXECUTION_TIME(200) and a
LIMIT; SHOW REPLICA STATUS takes no hint, so the connection's read timeout bounds it. Statement text
and PROCESSLIST_INFO are never selected: only digests and digest text (no literals).
Performance Schema timers are picoseconds; this module returns seconds.
"""
import argparse
import os
import re
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

import pymysql

HINT = "/*+ MAX_EXECUTION_TIME(200) */"
LATE_S = 0.2                    # a sample taking longer than the query limit is late
LATE_STREAK = 3
NORMAL_S, SLOW_S, SLOW_FOR_S = 1.0, 10.0, 300.0
GROUP_SLACK_S = 0.5             # a group is due this much early, so a 1 s tick never misses a 5 s group
EVERY_5S, EVERY_10S = 5.0, 10.0
HISTOGRAM_WINDOW_S = 15.0
OWN_WINDOW_S = 60.0
OWN_LIMIT = 0.01                # of one core
MIN_FREE_CONNECTIONS = 2        # within 2 of the limit
BACKOFF_FIRST_S, BACKOFF_MAX_S = 1.0, 30.0
PICO = 1e12
LOST_CODES = {1053, 1927, 2002, 2003, 2006, 2013, 2055}

GAUGES = ("Threads_running", "Threads_connected", "Innodb_row_lock_current_waits")
COUNTERS = ("Questions", "Connections", "Aborted_clients", "Aborted_connects", "Slow_queries",
            "Innodb_row_lock_waits", "Innodb_row_lock_time", "Innodb_buffer_pool_wait_free",
            "Innodb_buffer_pool_reads", "Innodb_buffer_pool_read_requests", "Innodb_rows_read",
            "Innodb_rows_inserted", "Innodb_rows_updated", "Innodb_rows_deleted",
            "Created_tmp_disk_tables", "Select_full_join")
_NAMES = ",".join(f"'{n}'" for n in GAUGES + COUNTERS)
_USER = "SUBSTRING_INDEX(CURRENT_USER(),'@',1)"
_PS = "performance_schema"

SQL = {
    "thread_id": f"SELECT {HINT} THREAD_ID AS id, CONNECTION_ID() AS conn FROM {_PS}.threads "
                 "WHERE PROCESSLIST_ID = CONNECTION_ID() LIMIT 1",
    "limit": f"SELECT {HINT} @@session.max_user_connections AS lim, @@global.max_connections AS maxc",
    "threads_connected": f"SELECT {HINT} VARIABLE_VALUE AS n FROM {_PS}.global_status "
                         "WHERE VARIABLE_NAME = 'Threads_connected' LIMIT 1",
    "in_use": f"SELECT {HINT} CURRENT_CONNECTIONS AS n FROM {_PS}.users WHERE USER = {_USER} LIMIT 1",
    "global_status": f"SELECT {HINT} VARIABLE_NAME AS name, VARIABLE_VALUE AS val FROM {_PS}.global_status "
                     f"WHERE VARIABLE_NAME IN ({_NAMES}) LIMIT 25",
    "sessions": f"SELECT {HINT} t.PROCESSLIST_ID AS id, t.PROCESSLIST_USER AS user, "
                "t.PROCESSLIST_HOST AS host, t.PROCESSLIST_COMMAND AS command, t.PROCESSLIST_STATE AS state, "
                "t.PROCESSLIST_TIME AS time, s.DIGEST AS digest, s.DIGEST_TEXT AS digest_text "
                f"FROM {_PS}.threads t LEFT JOIN {_PS}.events_statements_current s ON s.THREAD_ID = t.THREAD_ID "
                "WHERE t.TYPE = 'FOREGROUND' AND t.PROCESSLIST_COMMAND <> 'Sleep' "
                "AND t.PROCESSLIST_ID <> CONNECTION_ID() ORDER BY t.PROCESSLIST_TIME DESC LIMIT 200",
    "data_lock_waits": f"SELECT {HINT} REQUESTING_THREAD_ID AS waiting, BLOCKING_THREAD_ID AS blocking, "
                       "REQUESTING_ENGINE_TRANSACTION_ID AS waiting_trx, BLOCKING_ENGINE_TRANSACTION_ID AS blocking_trx "
                       f"FROM {_PS}.data_lock_waits LIMIT 100",
    "histogram": f"SELECT {HINT} BUCKET_TIMER_HIGH AS hi, COUNT_BUCKET AS n "
                 f"FROM {_PS}.events_statements_histogram_global WHERE COUNT_BUCKET > 0 ORDER BY BUCKET_NUMBER LIMIT 500",
    "digests": f"SELECT {HINT} SCHEMA_NAME AS db, DIGEST AS digest, DIGEST_TEXT AS text, COUNT_STAR AS n, "
               f"SUM_TIMER_WAIT AS ps FROM {_PS}.events_statements_summary_by_digest "
               "WHERE DIGEST IS NOT NULL ORDER BY SUM_TIMER_WAIT DESC LIMIT 50",
    "replication": "SHOW REPLICA STATUS",
    "own_time": f"SELECT {HINT} SUM(SUM_TIMER_WAIT) AS ps FROM {_PS}.events_statements_summary_by_thread_by_event_name "
                "WHERE THREAD_ID = %s LIMIT 1",
    "user_time": f"SELECT {HINT} SUM(SUM_TIMER_WAIT) AS ps FROM {_PS}.events_statements_summary_by_user_by_event_name "
                 f"WHERE USER = {_USER} LIMIT 1",
}
DISK = re.compile(r"^(sd[a-z]+|vd[a-z]+|xvd[a-z]+|nvme\d+n\d+|mmcblk\d+)$")


def rate(prev: float, cur: float, dt: float) -> float | None:
    """Per-second rate of a counter; None when the counter went backwards or no time passed."""
    if dt <= 0 or cur < prev:
        return None
    return (cur - prev) / dt


def histogram_quantile(q: float, before: dict[int, int], after: dict[int, int]) -> float | None:
    """q-quantile in seconds of the queries between two histogram snapshots.

    Buckets are keyed by upper bound in microseconds, values are per-bucket counts. None when no query
    ran in the window or any bucket went backwards (the table was reset).
    """
    deltas = {k: after[k] - before.get(k, 0) for k in after}
    if any(d < 0 for d in deltas.values()) or any(k not in after for k in before if before[k]):
        return None
    total = sum(deltas.values())
    if total == 0:
        return None
    target, seen = q * total, 0
    for upper in sorted(deltas):
        seen += deltas[upper]
        if seen >= target:
            return upper / 1e6
    return None


@dataclass(frozen=True)
class Sample:
    """What one tick measured. A field is None when its group was not due, failed, or has no valid delta."""
    time: float
    mode: str
    duration: float
    errors: tuple
    status: dict | None = None
    rates: dict | None = None
    sessions: list | None = None
    lock_pairs: list | None = None
    p50: float | None = None
    p99: float | None = None
    digests: list | None = None
    host: dict | None = None
    replication: dict | None = None
    own_db_delta: float | None = None
    user_db_delta: float | None = None
    free_connections: int | None = None


def _lost(exc: Exception) -> bool:
    if isinstance(exc, (pymysql.err.InterfaceError, OSError)):
        return True
    return isinstance(exc, pymysql.err.Error) and bool(exc.args) and exc.args[0] in LOST_CODES


def _delta(prev, cur):
    """cur - prev, or None without a previous value or after a reset."""
    return None if prev is None or cur < prev else cur - prev


class Sampler:
    def __init__(self, connect: Callable[[], object], clock: Callable[[], float], proc_root: str = "/proc"):
        self._connect, self._clock, self._proc = connect, clock, proc_root
        self._lock = threading.RLock()
        self._conn = None
        self.thread_id: int | None = None
        self.connection_id: int | None = None
        self._next_connect, self._backoff = 0.0, BACKOFF_FIRST_S
        self._next_due: float | None = None
        self.mode: Literal["normal", "slow"] = "normal"
        self.slow_reason: str | None = None
        self._slow_until, self._late = 0.0, 0
        self._limit: int | None = None
        self._unlimited = False                          # the user has no MAX_USER_CONNECTIONS
        self._free: int | None = None
        # Totals survive reconnects: _own adds up the sampler's threads, _user is the last good user-wide
        # cumulative. user_epoch changes when that cumulative goes backwards (statistics reset, restart).
        self._own, self._user, self.user_epoch = 0.0, 0.0, 0
        self._own_window: deque = deque()
        self.stats: dict[str, list[float]] = {}          # label -> [count, total seconds, max seconds]
        self.last_error: str | None = None
        self._host_prev = None
        self._reset_state()

    def _reset_state(self):
        """Forget everything that is only meaningful against one connection or one counter history."""
        self._last_run: dict[str, float] = {}
        self._prev_status = None
        self._prev_digests: dict | None = None
        self._hist: deque = deque()
        self._prev_own = self._prev_user = None

    # ---- public values --------------------------------------------------------------

    def own_db_seconds(self) -> float:
        """Statement time of all the sampler's connections so far, in seconds. Never decreases."""
        return self._own

    def user_db_seconds(self) -> float:
        """Last good user-wide statement time in seconds. If the server's counter went backwards (reset,
        restart) the value drops and user_epoch increases, so consumers can tell a reset from an outage."""
        return self._user

    def free_connections(self) -> int:
        """Connections the user may still open. Fails closed: 0 when it cannot be read."""
        with self._lock:
            try:
                if self._conn is None or self._limit is None:
                    return 0
                return max(0, self._limit - self._in_use())
            except Exception as exc:                       # noqa: BLE001 - any failure means "none free"
                self.last_error = f"free_connections: {exc}"
                return 0

    def read_lock_pairs(self) -> list:
        with self._lock:
            return self._q("data_lock_waits")

    # ---- connection ---------------------------------------------------------------

    def _drop(self):
        conn, self._conn = self._conn, None
        self.thread_id = self.connection_id = None
        self._reset_state()
        if conn is not None:
            try:
                conn.close()
            except Exception as exc:                       # noqa: BLE001 - a dead connection may not close cleanly
                self.last_error = f"close: {exc}"

    def _ensure_connection(self) -> bool:
        if self._conn is not None:
            return True
        now = self._clock()
        if now < self._next_connect:
            return False
        try:
            self._conn = self._connect()
            row = self._q("thread_id")[0]
            self.thread_id, self.connection_id = int(row["id"]), int(row["conn"])
            if self._limit is None:
                lim = self._q("limit")[0]
                self._unlimited = int(lim["lim"]) == 0
                self._limit = int(lim["lim"]) or int(lim["maxc"])
        except Exception as exc:                           # noqa: BLE001 - back off and try again later
            self.last_error = f"connect: {exc}"
            self._drop()
            self._next_connect, self._backoff = now + self._backoff, min(self._backoff * 2, BACKOFF_MAX_S)
            return False
        self._backoff = BACKOFF_FIRST_S
        self._reset_state()
        return True

    def _q(self, label: str, params=None) -> list[dict]:
        t0 = self._clock()
        try:
            if self._conn is None:
                raise ConnectionError("not connected")
            with self._conn.cursor() as cur:
                cur.execute(SQL[label], params)
                names = [d[0] for d in cur.description or ()]
                rows = [dict(zip(names, r)) for r in cur.fetchall()]
        except Exception as exc:
            if _lost(exc):
                self._drop()
            raise
        finally:
            count, total, worst = self.stats.get(label, [0, 0.0, 0.0])
            spent = self._clock() - t0
            self.stats[label] = [count + 1, total + spent, max(worst, spent)]
        return rows

    def _in_use(self) -> int:
        """Connections in use against the limit: the user's own, or server-wide when the user is unlimited."""
        rows = self._q("threads_connected" if self._unlimited else "in_use")
        if not rows:
            raise RuntimeError("no connection count")
        return int(rows[0]["n"])

    # ---- one tick -----------------------------------------------------------------

    def _due(self, name: str, period: float, now: float) -> bool:
        if self.mode == "slow":
            period = SLOW_S
        last = self._last_run.get(name)
        return last is None or now - last >= period - GROUP_SLACK_S

    def sample(self, now: float) -> Sample | None:
        """One tick. None when it is not due (late ticks are skipped, never queued) or MySQL is unreachable."""
        with self._lock:
            if self._next_due is not None and now < self._next_due - 1e-6:
                return None
            if self.mode == "slow" and now >= self._slow_until:
                self.mode, self.slow_reason, self._late = "normal", None, 0
            interval = SLOW_S if self.mode == "slow" else NORMAL_S
            due = now if self._next_due is None else self._next_due
            due += interval
            while due <= now + 1e-6:
                due += interval
            self._next_due = due
            if not self._ensure_connection():
                return None
            return self._measure(now)

    def _measure(self, now: float) -> Sample:
        t0, errors, out = self._clock(), [], {}
        steps = [("global_status", NORMAL_S, self._read_status), ("sessions", NORMAL_S, self._read_sessions),
                 ("histogram", EVERY_5S, self._read_histogram), ("digests", EVERY_5S, self._read_digests),
                 ("db_time", EVERY_5S, self._read_db_time), ("host", EVERY_5S, self._read_host),
                 ("headroom", EVERY_5S, self._read_headroom), ("replication", EVERY_10S, self._read_replication)]
        for name, period, fn in steps:
            if self._due(name, period, now):
                self._last_run[name] = now
                self._attempt(name, fn, now, out, errors)
                if name == "global_status" and out.get("status", {}).get("Innodb_row_lock_current_waits", 0) > 0:
                    self._attempt("lock_pairs", self._read_locks, now, out, errors)
        duration = self._clock() - t0
        self._update_mode(now, duration)
        return Sample(time=now, mode=self.mode, duration=duration, errors=tuple(errors), **out)

    @staticmethod
    def _attempt(name, fn, now, out, errors):
        try:
            out.update(fn(now))
        except Exception as exc:                           # noqa: BLE001 - one failed query never ends sampling
            errors.append(f"{name}: {exc}")

    def _update_mode(self, now: float, duration: float):
        self._late = self._late + 1 if duration > LATE_S else 0
        reason = None
        if self._late >= LATE_STREAK:
            reason = "late samples"
        elif self._free is None and self._conn is not None:   # a lost connection is handled by reconnecting
            reason = "headroom unreadable"                 # fail closed
        elif self._free is not None and self._free <= MIN_FREE_CONNECTIONS:
            reason = "low headroom"
        elif self._own_over_limit(now):
            reason = "own database time"
        if reason and self.mode == "normal":
            self.mode, self.slow_reason = "slow", reason
            self._slow_until, self._late = now + SLOW_FOR_S, 0
            self._own_window.clear()
            self._next_due = now + SLOW_S

    def _own_over_limit(self, now: float) -> bool:
        """Own statement time above 1% of one core, measured over the last minute."""
        window = self._own_window
        base = None
        while window and now - window[0][0] >= OWN_WINDOW_S:
            base = window.popleft()
        if base is None:
            return False
        window.appendleft(base)
        used = _delta(base[1], self._own)
        return used is not None and used / (now - base[0]) > OWN_LIMIT

    # ---- groups: each returns the Sample fields it measured ------------------------------

    def _read_status(self, now):
        rows = self._q("global_status")
        status = {r["name"]: float(r["val"]) for r in rows}
        prev, self._prev_status = self._prev_status, (now, status)
        rates = {name: None for name in COUNTERS if name in status}
        if prev is not None:
            rates = {name: rate(prev[1][name], status[name], now - prev[0]) if name in prev[1] else None
                     for name in rates}
        return {"status": status, "rates": rates}

    def _read_locks(self, now):
        return {"lock_pairs": self._q("data_lock_waits")}

    def _read_sessions(self, now):
        return {"sessions": self._q("sessions")}

    def _read_histogram(self, now):
        rows = self._q("histogram")
        snap: dict[int, int] = {}
        for r in rows:
            key = int(r["hi"]) // 10**6                    # picoseconds -> microseconds; low buckets share keys
            snap[key] = snap.get(key, 0) + int(r["n"])
        hist = self._hist
        while hist and now - hist[0][0] > HISTOGRAM_WINDOW_S + GROUP_SLACK_S:
            hist.popleft()
        base = hist[0][1] if hist else None
        hist.append((now, snap))
        if base is None:
            return {"p50": None, "p99": None}
        return {"p50": histogram_quantile(0.5, base, snap), "p99": histogram_quantile(0.99, base, snap)}

    def _read_digests(self, now):
        prev, cur = self._prev_digests, {}
        rows = self._q("digests")
        for r in rows:
            cur[(r["db"], r["digest"])] = (int(r["n"]), float(r["ps"]) / PICO)
        self._prev_digests = cur
        out = []
        for r in rows:
            key = (r["db"], r["digest"])
            old = prev.get(key) if prev is not None else None
            count = _delta(old[0], cur[key][0]) if old else None
            secs = _delta(old[1], cur[key][1]) if old else None
            if count is None or secs is None:
                count = secs = None
            out.append({"schema": r["db"], "digest": r["digest"], "text": r["text"],
                        "count_delta": count, "seconds_delta": secs})
        return {"digests": out}

    def _read_db_time(self, now):
        own = self._q("own_time", (self.thread_id,))[0]["ps"]
        user = self._q("user_time")[0]["ps"]
        own_s, user_s = float(own or 0) / PICO, float(user or 0) / PICO
        own_d, user_d = _delta(self._prev_own, own_s), _delta(self._prev_user, user_s)
        base = self._prev_own if self._prev_own is not None and own_s >= self._prev_own else 0.0
        self._own += own_s - base                          # a new thread's total counts from zero
        if user_s < self._user:
            self.user_epoch += 1
        self._prev_own, self._prev_user, self._user = own_s, user_s, user_s
        self._own_window.append((now, self._own))
        return {"own_db_delta": own_d, "user_db_delta": user_d}

    def _read_headroom(self, now):
        self._free = None                                  # unreadable means unknown, not "plenty"
        free = self._limit - self._in_use()
        self._free = max(0, free)
        return {"free_connections": self._free}

    def _read_replication(self, now):
        rows = self._q("replication")
        if not rows:
            return {"replication": None}                   # not a replica
        r = rows[0]
        return {"replication": {"io_running": r.get("Replica_IO_Running"), "sql_running": r.get("Replica_SQL_Running"),
                                "lag_seconds": r.get("Seconds_Behind_Source")}}

    def _read_host(self, now):
        """CPU, disk busy time, free memory, swap from /proc. Anything unreadable is None."""
        out = {"cpu_busy": None, "disk_busy": None, "mem_available_bytes": None, "swap_used_bytes": None}
        cpu = idle = None
        disks = {}
        try:
            with open(os.path.join(self._proc, "stat")) as f:
                parts = f.readline().split()
            vals = [int(v) for v in parts[1:]]
            cpu, idle = sum(vals), vals[3] + (vals[4] if len(vals) > 4 else 0)
        except (OSError, ValueError, IndexError):
            pass
        try:
            with open(os.path.join(self._proc, "diskstats")) as f:
                for line in f:
                    p = line.split()
                    if len(p) > 12 and DISK.match(p[2]):
                        disks[p[2]] = int(p[12])
        except (OSError, ValueError):
            pass
        try:
            with open(os.path.join(self._proc, "meminfo")) as f:
                mem = {k: int(v.split()[0]) * 1024 for k, v in (ln.split(":", 1) for ln in f if ":" in ln)}
            out["mem_available_bytes"] = mem.get("MemAvailable")
            if "SwapTotal" in mem and "SwapFree" in mem:
                out["swap_used_bytes"] = mem["SwapTotal"] - mem["SwapFree"]
        except (OSError, ValueError, IndexError):
            pass
        prev, self._host_prev = self._host_prev, (now, cpu, idle, disks)
        if prev is not None and now > prev[0]:
            if cpu is not None and prev[1] is not None and cpu > prev[1]:
                out["cpu_busy"] = 1 - (idle - prev[2]) / (cpu - prev[1])
            busy = [(ticks - prev[3][d]) / 1000 / (now - prev[0]) for d, ticks in disks.items()
                    if d in prev[3] and ticks >= prev[3][d]]
            out["disk_busy"] = max(busy) if busy else None
        return {"host": out}


def connect_from_env():
    return pymysql.connect(host=os.environ.get("MYSQL_HOST", "127.0.0.1"), port=int(os.environ.get("MYSQL_PORT", "3306")),
                           user=os.environ.get("MYSQL_USER", "pmm"), password=os.environ["MYSQL_PMM_PASS"],
                           connect_timeout=2, read_timeout=2, write_timeout=2, autocommit=True)


def main(argv=None, connect=None, clock=time.monotonic, sleep=time.sleep, out=sys.stdout) -> int:
    parser = argparse.ArgumentParser(prog="python -m spike.sampler")
    parser.add_argument("--seconds", type=float, required=True)
    args = parser.parse_args(argv)
    if connect is None:
        if not os.environ.get("MYSQL_PMM_PASS"):
            print("error: MYSQL_PMM_PASS is not set", file=sys.stderr)
            return 2
        connect = connect_from_env
    sampler = Sampler(connect, clock)
    start = clock()
    tick = start
    taken = skipped = errored = 0
    while clock() - start < args.seconds:
        got = sampler.sample(clock())
        if got is None:
            skipped += 1
        else:
            taken += 1
            errored += bool(got.errors)
        tick += 1.0
        while tick <= clock():                              # never catch up on missed ticks
            tick += 1.0
        sleep(tick - clock())
    elapsed = max(clock() - start, 1e-9)
    print(f"samples={taken} skipped={skipped} with_errors={errored} mode={sampler.mode} "
          f"slow_reason={sampler.slow_reason} own_db_seconds={sampler.own_db_seconds():.3f} "
          f"own_db_core_fraction={sampler.own_db_seconds() / elapsed:.5f} "
          f"user_db_seconds={sampler.user_db_seconds():.3f} last_error={sampler.last_error}", file=out)
    for label, (count, total, worst) in sorted(sampler.stats.items()):
        print(f"query {label}: n={count} avg_ms={total / count * 1000:.2f} max_ms={worst * 1000:.2f}", file=out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
