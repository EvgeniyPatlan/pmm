"""Fault injection for one service (design section 0, rulings R1, R2).

The Injector drives one event: ramp the level from 0 to 1 over ramp_s (once a second), hold, stop, then
confirm the service is clean through the host broker. Every phase goes to the injection log. A failed stop
or an unclean service marks the service dirty; later events are skipped until it is confirmed clean.
The SqlActions class holds the real fault mechanics; the Injector only sequences them.
"""
import json
import random
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pymysql

from nvr.schedule import Event

RESERVE_CONNECTIONS = 30
LOCK_MAX_ROWS = 40_000          # of 100 000 rows per table, locked at intensity 1
QUERY_MAX_THREADS = 32        # 16 at intensity 0.5 raised p99 only ~3x (probes 2026-12-03)
SPIKE_MAX_THREADS = 8
CPU_MIN = 0.02                # hold level at intensity 1; the databases use 0.04-0.10 cores under the lab load
CPU_MAX_HOLD = 0.06           # hold level at intensity 0 (intensity is drawn from 0.5-1, so 0.02-0.04)


def conn_target(max_connections: int, connected: int, intensity: float) -> int:
    room = max(0, max_connections - RESERVE_CONNECTIONS - connected)
    return int(room * intensity)


LOAD_SKIP = 100.0  # 1-min host load above which no new fault starts (design 15.8: 5x the 20 cores)


def host_load(path: Path = Path("/proc/loadavg")) -> float:
    """1-min load average; /proc/loadavg is not namespaced, so inside a container it is the host's."""
    try:
        return float(Path(path).read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return float("inf")  # unreadable: fail closed, no new fault starts


class Injector:
    def __init__(self, service: str, number: int, actions, broker, log_path: Path,
                 clock: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep,
                 load: Callable[[], float] | None = None, load_skip: float = LOAD_SKIP):
        self.service = service
        self.number = number
        self.actions = actions
        self.broker = broker
        self.log_path = Path(log_path)
        self.clock = clock
        self.sleep = sleep
        self.dirty = False
        self.load = load or (lambda: host_load())
        self.load_skip = load_skip

    def _log(self, kind: str, phase: str, **params) -> None:
        row = {"t": self.clock(), "svc": self.service, "kind": kind, "phase": phase, "params": params}
        with open(self.log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")

    def _confirm_clean(self, kind: str) -> bool:
        try:
            if self.broker("clean", self.number).strip() == "clean":
                return True
            self.broker("cpus_reset", self.number)
            return self.broker("clean", self.number).strip() == "clean"
        except Exception as exc:  # noqa: BLE001 - recorded, and the service stays dirty
            self._log(kind, "error", error=str(exc)[:200])
            return False

    def run(self, event: Event, stop: threading.Event) -> None:
        kind = event.kind
        if self.dirty:
            if not self._confirm_clean(kind):
                self._log(kind, "skipped", reason="service not confirmed clean")
                return
            self.dirty = False
            self._log(kind, "clean", note="confirmed before the next event")
        busy = self.load()
        if busy > self.load_skip:
            self._log(kind, "skipped_load", load_1m=busy)
            return
        if hasattr(self.actions, "intensity"):
            self.actions.intensity = event.intensity
        self._log(kind, "start", intensity=event.intensity, ramp_s=event.ramp_s, hold_s=event.hold_s)
        failed = None
        try:
            started = self.clock()
            while not stop.is_set():
                frac = min(1.0, (self.clock() - started) / event.ramp_s) if event.ramp_s > 0 else 1.0
                self.actions.level(kind, frac)
                if frac >= 1.0:
                    break
                self.sleep(1.0)
            self._log(kind, "ramped")
            end = self.clock() + event.hold_s
            while not stop.is_set() and self.clock() < end:
                self.sleep(min(1.0, end - self.clock()))
        except Exception as exc:  # noqa: BLE001
            failed = str(exc)[:200]
        try:
            self.actions.stop(kind)
        except Exception as exc:  # noqa: BLE001
            failed = failed or str(exc)[:200]
        self._log(kind, "stop", error=failed)
        if failed or not self._confirm_clean(kind):
            self.dirty = True
            self._log(kind, "dirty", error=failed)
        else:
            self._log(kind, "clean")


class SqlActions:
    """Real fault mechanics on one service. Level is 0..1 of the event's maximum, already scaled by intensity."""

    def __init__(self, host: str, number: int, root_factory: Callable, broker, tables: int):
        self.host = host
        self.number = number
        self.root_factory = root_factory
        self.broker = broker
        self.intensity = 1.0
        self.tables = tables
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._holder = None
        self._locked_rows = 0
        self._cpu = 2.0
        self._target = 0

    def level(self, kind: str, frac: float) -> None:
        k = frac * self.intensity
        getattr(self, f"_level_{kind}")(k)

    def stop(self, kind: str) -> None:
        self._stop.set()
        if self._holder is not None:
            try:
                self._holder.rollback()
                self._holder.close()
            finally:
                self._holder = None
        for th in self._threads:
            th.join(timeout=60)
        alive = [th for th in self._threads if th.is_alive()]
        self._threads, self._locked_rows, self._target = [], 0, 0
        self._stop = threading.Event()
        if kind == "cpu" or self._cpu != 2.0:
            self.broker("cpus_reset", self.number)
            self._cpu = 2.0
        if alive:
            raise RuntimeError(f"{len(alive)} fault threads did not end")

    # lock storm: one transaction locks a growing prefix of every sysbench table
    def _level_lock(self, k: float) -> None:
        rows = int(LOCK_MAX_ROWS * k)
        if rows <= self._locked_rows:
            return
        if self._holder is None:
            self._holder = self.root_factory()
            with self._holder.cursor() as c:
                c.execute("SET SESSION innodb_lock_wait_timeout = 30")
                c.execute("BEGIN")
        try:
            with self._holder.cursor() as c:
                for t in range(1, self.tables + 1):
                    c.execute(f"SELECT COUNT(*) FROM sbtest.sbtest{t} WHERE id > %s AND id <= %s FOR UPDATE",
                              (self._locked_rows, rows))
        except pymysql.err.OperationalError as exc:
            if exc.args and exc.args[0] == 1205:
                return  # waited on the workload's own locks: the rows already held stay held, retried next second
            raise
        self._locked_rows = rows

    def _spawn_to(self, n: int, loop: Callable) -> None:
        while len(self._threads) < n:
            th = threading.Thread(target=loop, daemon=True)
            th.start()
            self._threads.append(th)

    def _loop_queries(self, sql_of: Callable[[random.Random], str]) -> Callable:
        def loop():
            rng = random.Random()
            conn = None
            while not self._stop.is_set():
                try:
                    if conn is None:
                        conn = self.root_factory()
                    with conn.cursor() as c:
                        c.execute(sql_of(rng))
                        c.fetchall()
                except pymysql.err.Error:
                    conn = None
                    time.sleep(0.2)
            if conn is not None:
                conn.close()
        return loop

    # connection storm: connect / query / disconnect churn, never closer than the reserve to the limit
    def _level_conn(self, k: float) -> None:
        if self._target == 0:
            conn = self.root_factory()
            with conn.cursor() as c:
                c.execute("SELECT @@max_connections AS m")
                maxc = int(c.fetchall()[0]["m"])
                c.execute("SELECT VARIABLE_VALUE AS v FROM performance_schema.global_status "
                          "WHERE VARIABLE_NAME = 'Threads_connected' LIMIT 1")
                connected = int(c.fetchall()[0]["v"])
            conn.close()
            self._target = max(1, conn_target(maxc, connected, 1.0))

        def churn():
            while not self._stop.is_set():
                try:
                    conn = self.root_factory()
                    with conn.cursor() as c:
                        c.execute("SELECT 1")
                    conn.close()
                except pymysql.err.Error:
                    time.sleep(0.2)
        self._spawn_to(int(self._target * k), churn)

    def _level_cpu(self, k: float) -> None:
        frac = k / self.intensity if self.intensity > 0 else 0.0
        final = CPU_MAX_HOLD - (CPU_MAX_HOLD - CPU_MIN) * self.intensity
        want = round(2.0 * (final / 2.0) ** frac, 2)  # geometric ramp: equal steps in starvation ratio
        if want != self._cpu:
            self.broker("cpus", self.number, want)
            self._cpu = want

    def _level_query(self, k: float) -> None:
        self._spawn_to(max(1, int(QUERY_MAX_THREADS * k)), self._loop_queries(
            lambda rng: f"SELECT COUNT(*) FROM sbtest.sbtest{rng.randint(1, self.tables)} WHERE c LIKE '%zq%' LIMIT 1"))

    def _level_spike(self, k: float) -> None:
        self._spawn_to(max(1, int(SPIKE_MAX_THREADS * k)), self._loop_queries(
            lambda rng: f"SELECT c FROM sbtest.sbtest{rng.randint(1, self.tables)} WHERE id = {rng.randint(1, 100000)}"))
