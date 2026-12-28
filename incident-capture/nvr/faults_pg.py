"""PostgreSQL fault mechanics for recordings (the PostgreSQL counterpart of faults.SqlActions).

Every fault session runs as the app role with application_name atc-nvr-fault, so stop can end them all with
pg_terminate_backend. The Injector sequences level() and stop(); a stop that cannot restore the primary key raises,
and the Injector then marks the service dirty.
"""
import os
import random
import threading
import time
from collections.abc import Callable

import psycopg
from psycopg import errors
from psycopg.rows import dict_row

from nvr.faults import CPU_MAX_HOLD, CPU_MIN, SPIKE_MAX_THREADS, conn_target

APP_NAME = "atc-nvr-fault"
LOAD_SKIP = 24.0                 # 1-min host load above which no PostgreSQL fault starts
LOCK_TIMEOUT = "1s"
INDEX_BUILD_TIMEOUT = "600s"
REPAIR_TRIES = 60
THREAD_JOIN_S = 60.0
CPU_START = 1.0                  # the PostgreSQL containers run with --cpus 1
TEMP_MAX_THREADS = 8
PKEY = "pgbench_accounts_pkey"
TERMINATE = ("SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
             f"WHERE application_name = '{APP_NAME}' AND pid <> pg_backend_pid()")
TEMP_SQL = "SELECT aid FROM pgbench_accounts ORDER BY abalance, filler LIMIT 1 OFFSET 100000"
SETTINGS_SQL = ("SELECT current_setting('max_connections')::int AS m, "
                "current_setting('superuser_reserved_connections')::int AS r, "
                "(SELECT count(*) FROM pg_stat_activity WHERE backend_type = 'client backend')::int AS c")


def app_connect(host: str):
    """A fault session as the app role (password from the environment, never logged)."""
    return psycopg.connect(host=host, port=5432, dbname="app", user="app", password=os.environ["PG_APP_PASS"],
                           sslmode="disable", application_name=APP_NAME, connect_timeout=2, autocommit=True,
                           row_factory=dict_row)


class PgActions:
    """Level is 0..1 of the event's maximum, scaled by intensity."""

    def __init__(self, host: str, number: int, app_factory: Callable, broker,
                 sleep: Callable[[float], None] = time.sleep):
        self.host = host
        self.number = number
        self.app_factory = app_factory
        self.broker = broker
        self.sleep = sleep
        self.intensity = 1.0
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._holder = None
        self._locked_rows = 0
        self._branches = 0
        self._cpu = CPU_START
        self._target = 0
        self._dropped = False

    def level(self, kind: str, frac: float) -> None:
        getattr(self, f"_level_{kind}")(frac * self.intensity)

    def _terminate_sessions(self) -> None:
        conn = self.app_factory()
        try:
            with conn.cursor() as c:
                c.execute(TERMINATE)
        finally:
            conn.close()

    def _close_holder(self) -> None:
        if self._holder is None:
            return
        try:
            with self._holder.cursor() as c:
                c.execute("ROLLBACK")
        finally:
            self._holder.close()
            self._holder = None

    def stop(self, kind: str) -> None:
        self._stop.set()
        problems: list[str] = []
        try:
            self._close_holder()
        except Exception as exc:  # noqa: BLE001 - every cleanup step runs; failures are raised together below
            problems.append(f"close_holder: {str(exc)[:100]}")
        deadline = time.monotonic() + THREAD_JOIN_S
        while True:
            try:
                self._terminate_sessions()
            except Exception as exc:  # noqa: BLE001
                problems.append(f"terminate: {str(exc)[:100]}")
            for th in self._threads:
                th.join(timeout=max(0.0, min(0.5, deadline - time.monotonic())))
            if not any(th.is_alive() for th in self._threads) or time.monotonic() >= deadline:
                break
        alive = [th for th in self._threads if th.is_alive()]
        self._threads, self._locked_rows, self._target = [], 0, 0
        self._stop = threading.Event()
        if kind == "cpu" or self._cpu != CPU_START:
            try:
                self.broker("cpus_reset", self.number)
                self._cpu = CPU_START
            except Exception as exc:  # noqa: BLE001
                problems.append(f"cpus_reset: {str(exc)[:100]}")
        if self._dropped:
            try:
                self._restore_pkey()
                self._dropped = False
            except Exception as exc:  # noqa: BLE001
                problems.append(str(exc)[:200])
        if alive:
            problems.append(f"{len(alive)} fault threads did not end")
        if problems:
            raise RuntimeError("; ".join(problems))

    def _restore_pkey(self) -> None:
        last = "primary key still missing"
        for attempt in range(REPAIR_TRIES):
            if attempt:
                self.sleep(1.0)
            try:
                conn = self.app_factory()
                try:
                    if self._rebuild_pkey(conn):
                        return
                finally:
                    conn.close()
            except Exception as exc:  # noqa: BLE001
                last = str(exc)[:100]
        raise RuntimeError(f"{PKEY} not restored after {REPAIR_TRIES} tries: {last}")

    @staticmethod
    def _has_pkey(c) -> bool:
        c.execute("SELECT 1 AS ok FROM pg_constraint WHERE conname = %s", (PKEY,))
        return bool(c.fetchone())

    def _rebuild_pkey(self, conn) -> bool:
        """The index is built without blocking the load (a seq-scanning load would starve a plain ADD PRIMARY KEY),
        then attached to the table by a metadata-only ALTER. Every step is safe to repeat."""
        with conn.cursor() as c:
            if self._has_pkey(c):
                return True
            c.execute("SELECT i.indisvalid AS valid FROM pg_index i JOIN pg_class x ON x.oid = i.indexrelid "
                      "WHERE x.relname = %s", (PKEY,))
            row = c.fetchone()
            if row and not row["valid"]:
                c.execute(f"DROP INDEX CONCURRENTLY IF EXISTS public.{PKEY}")
            c.execute(f"SET statement_timeout = '{INDEX_BUILD_TIMEOUT}'")
            c.execute(f"CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS {PKEY} ON public.pgbench_accounts (aid)")
            c.execute("SET statement_timeout = 0")
            c.execute(f"SET lock_timeout = '{LOCK_TIMEOUT}'")
            c.execute(f"ALTER TABLE public.pgbench_accounts ADD CONSTRAINT {PKEY} PRIMARY KEY USING INDEX {PKEY}")
            return self._has_pkey(c)

    # lock storm: one transaction locks a growing share of pgbench_branches
    def _level_lock(self, k: float) -> None:
        if self._holder is None:
            self._holder = self.app_factory()
            with self._holder.cursor() as c:
                c.execute(f"SET lock_timeout = '{LOCK_TIMEOUT}'")
                c.execute("BEGIN")
                c.execute("SELECT count(*) AS n FROM pgbench_branches")
                self._branches = int(c.fetchone()["n"])
        rows = int(self._branches * k)
        if rows <= self._locked_rows:
            return
        with self._holder.cursor() as c:
            c.execute("SAVEPOINT lock_step")
            try:
                c.execute("SELECT bid FROM pgbench_branches WHERE bid > %s AND bid <= %s ORDER BY bid FOR UPDATE",
                          (self._locked_rows, rows))
                c.fetchall()
            except errors.LockNotAvailable:
                # waited on the workload's own locks: the rows already held stay held, retried next second
                c.execute("ROLLBACK TO SAVEPOINT lock_step")
                return
            c.execute("RELEASE SAVEPOINT lock_step")
        self._locked_rows = rows

    def _spawn_to(self, n: int, loop: Callable) -> None:
        while len(self._threads) < n:
            th = threading.Thread(target=loop, daemon=True)
            th.start()
            self._threads.append(th)

    def _session_loop(self, body: Callable, setup: str | None = None) -> Callable:
        stop = self._stop

        def loop():
            rng = random.Random()
            conn = None
            while not stop.is_set():
                try:
                    if conn is None:
                        conn = self.app_factory()
                        if setup:
                            with conn.cursor() as c:
                                c.execute(setup)
                    with conn.cursor() as c:
                        body(c, rng)
                except psycopg.Error:
                    if conn is not None:
                        conn.close()
                    conn = None
                    time.sleep(0.2)
            if conn is not None:
                conn.close()
        return loop

    # connection storm: idle sessions, never closer than the reserve to max_connections
    def _level_conn(self, k: float) -> None:
        if self._target == 0:
            conn = self.app_factory()
            try:
                with conn.cursor() as c:
                    c.execute(SETTINGS_SQL)
                    row = c.fetchone()
            finally:
                conn.close()
            self._target = max(1, conn_target(row["m"] - row["r"], row["c"], 1.0))

        def sleep_query(c, rng):
            c.execute("SELECT pg_sleep(600)")
        self._spawn_to(int(self._target * k), self._session_loop(sleep_query))

    def _level_plan(self, k: float) -> None:
        if k <= 0 or self._dropped:
            return
        conn = self.app_factory()
        try:
            with conn.cursor() as c:
                c.execute(f"SET lock_timeout = '{LOCK_TIMEOUT}'")
                try:
                    c.execute(f"ALTER TABLE pgbench_accounts DROP CONSTRAINT {PKEY}")
                except errors.LockNotAvailable:
                    return  # retried next second
                except errors.UndefinedObject:
                    pass  # already missing: stop still restores it
        finally:
            conn.close()
        self._dropped = True

    def _level_temp(self, k: float) -> None:
        def sort_query(c, rng):
            c.execute(TEMP_SQL)
            c.fetchall()
        self._spawn_to(max(1, int(TEMP_MAX_THREADS * k)), self._session_loop(sort_query, "SET work_mem = '64kB'"))

    def _level_cpu(self, k: float) -> None:
        frac = k / self.intensity if self.intensity > 0 else 0.0
        final = CPU_MAX_HOLD - (CPU_MAX_HOLD - CPU_MIN) * self.intensity
        want = round(CPU_START * (final / CPU_START) ** frac, 2)  # geometric ramp: equal steps in starvation ratio
        if want != self._cpu:
            self.broker("cpus", self.number, want)
            self._cpu = want

    def _level_spike(self, k: float) -> None:
        def read(c, rng):
            c.execute("SELECT abalance FROM pgbench_accounts WHERE aid = %s", (rng.randint(1, 100000),))
            c.fetchall()
        self._spawn_to(max(1, int(SPIKE_MAX_THREADS * k)), self._session_loop(read))
