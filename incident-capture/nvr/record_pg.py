"""One-connection PostgreSQL recorder: reads exactly what the agent's Go sampler reads.

The SQL texts are the ones in agent/agents/atc/engine/postgresql/sampler/sql.go (a test compares them). Once a
second: activity and pg_stat_database; settings every 60 s and after a reconnect; pg_stat_statements every 5 s,
whose mean (delta total_exec_time over delta calls) stands in for up to 15 s (signals.go meanCarryS). Replication is
not read (recording services are standalone). A lost connection gives a missing row and a reconnect with backoff;
only one connection is ever open.
"""
import os
import time
from collections.abc import Callable

import psycopg
from psycopg.rows import dict_row

from nvr.record import BACKOFF_FIRST_S, Recorder, read_diskstats
from spike.sampler import rate

COUNTERS = ("xact", "blks_read", "tup_returned", "temp_files", "deadlocks_conflicts")
SQL_ACTIVITY = """SELECT count(*) FILTER (WHERE state = 'active') AS active,
       count(*) AS total,
       count(*) FILTER (WHERE wait_event_type = 'Lock') AS lock_waiters,
       count(*) FILTER (WHERE state IN ('idle in transaction', 'idle in transaction (aborted)')) AS idle_in_xact,
       extract(epoch FROM now() - min(xact_start)) AS oldest_xact_age_s,
       (SELECT count(*) FROM pg_stat_activity WHERE backend_type = 'client backend') AS client_backends
FROM pg_stat_activity
WHERE backend_type = 'client backend' AND pid <> pg_backend_pid() AND usename <> current_user"""
SQL_DATABASE = """SELECT sum(xact_commit + xact_rollback) AS xact, sum(blks_read) AS blks_read, sum(tup_returned) AS tup_returned,
       sum(temp_files) AS temp_files, sum(deadlocks + conflicts) AS deadlocks_conflicts
FROM pg_stat_database"""
SQL_SETTINGS = ("SELECT current_setting('max_connections')::int AS max_connections, "
                "current_setting('superuser_reserved_connections')::int + "
                "coalesce((SELECT setting::int FROM pg_settings WHERE name = 'reserved_connections'), 0) AS reserved, "
                "current_setting('server_version_num')::int AS server_version_num")
SQL_STATEMENTS = """SELECT queryid, min(query) AS query, sum(calls) AS calls, sum(total_exec_time) AS total_exec_time,
       sum(rows) AS rows
FROM pg_stat_statements
WHERE userid <> (SELECT oid FROM pg_roles WHERE rolname = current_user)
GROUP BY queryid ORDER BY total_exec_time DESC LIMIT 50"""
SETTINGS_EVERY_S = 60.0
STATEMENTS_EVERY_S = 5.0
GROUP_SLACK_S = 0.5
MEAN_CARRY_S = 15.0
STATEMENTS_OFF_S = 600.0
OPTIONS = "-c default_transaction_read_only=on -c statement_timeout=200 -c lock_timeout=100"


def _num(v) -> float | None:
    return None if v is None else float(v)


def _lost(exc: Exception) -> bool:
    """Same rule as Go's lost(): connection-class or fatal errors; a cancelled query leaves the connection usable."""
    if isinstance(exc, OSError):
        return True
    if not isinstance(exc, psycopg.Error):
        return False
    state = getattr(exc, "sqlstate", None)
    if state is None:
        return isinstance(exc, (psycopg.OperationalError, psycopg.InterfaceError))
    return state.startswith("08") or state.startswith("57P") or state.startswith("XX")


class PgRecorder(Recorder):
    def __init__(self, conn_factory: Callable, service: str, clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep,
                 diskstats: Callable[[], str] = read_diskstats):
        super().__init__(conn_factory, service, clock, sleep, diskstats)
        self._reset_state()
        self._mean: tuple[float, float] | None = None  # (value, time read); survives a reconnect like Go's carry
        self._stmts_off = 0.0

    def _reset_state(self) -> None:
        self._last_run: dict[str, float] = {}
        self._prev_counters: tuple[float, dict[str, float]] | None = None
        self._prev_stmts: dict[str, tuple[int, float, int]] | None = None
        self._settings: dict | None = None

    def _missing(self, t: float) -> dict:
        return {"t": t, "svc": self.service, "ok": False, "g": {}, "r": {}, "query_mean_ms": None,
                "max_connections": None, "reserved": None, "disk_busy": None}

    def _drop(self, t: float) -> None:
        super()._drop(t)
        self._reset_state()

    def _due(self, name: str, period: float, t: float) -> bool:
        last = self._last_run.get(name)
        return last is None or t - last >= period - GROUP_SLACK_S

    def _connect(self, t: float) -> bool:
        if self.conn is not None:
            return True
        if t < self._retry_at:
            return False
        try:
            self.conn = self.conn_factory()
        except Exception as exc:  # noqa: BLE001
            if not _lost(exc):
                raise
            self._drop(t)
            return False
        self._reset_state()
        return True

    def tick(self) -> dict:
        t = self.clock()
        if not self._connect(t):
            return self._missing(t)
        try:
            g, r, mean_read = self._read_groups(t)
        except Exception as exc:  # noqa: BLE001
            if not _lost(exc):
                raise
            self._drop(t)
            return self._missing(t)
        self._backoff = BACKOFF_FIRST_S
        if mean_read is not None:
            self._mean = (mean_read, t)
        mean = self._mean[0] if self._mean and t - self._mean[1] <= MEAN_CARRY_S else None
        s = self._settings or {}
        return {"t": t, "svc": self.service, "ok": True, "g": g, "r": r, "query_mean_ms": mean,
                "max_connections": s.get("max_connections"), "reserved": s.get("reserved"),
                "disk_busy": self._disk_busy(t)}

    def _query(self, sql: str) -> list[dict]:
        with self.conn.cursor() as cur:
            cur.execute(sql)
            return list(cur.fetchall())

    def _attempt(self, name: str, period: float, t: float, read):
        """Run one group when due; a failed group (connection still usable) yields None."""
        if not self._due(name, period, t):
            return None
        self._last_run[name] = t
        try:
            return read(t)
        except Exception as exc:  # noqa: BLE001
            if _lost(exc):
                raise
            return None

    def _read_groups(self, t: float):
        self._attempt("settings", SETTINGS_EVERY_S, t, self._read_settings)
        g = self._attempt("activity", 1.0, t, self._read_activity) or {}
        r = self._attempt("database", 1.0, t, self._read_database) or {n: None for n in COUNTERS}
        mean = self._attempt("statements", STATEMENTS_EVERY_S, t, self._read_statements)
        return g, r, mean

    def _read_settings(self, t: float) -> None:
        rows = self._query(SQL_SETTINGS)
        if rows:
            self._settings = {"max_connections": int(rows[0]["max_connections"]), "reserved": int(rows[0]["reserved"])}

    def _read_activity(self, t: float) -> dict | None:
        rows = self._query(SQL_ACTIVITY)
        if not rows:
            return None
        a = rows[0]
        age = _num(a["oldest_xact_age_s"])
        return {"active": int(a["active"]), "connections": int(a["total"]), "lock_waiters": int(a["lock_waiters"]),
                "idle_in_xact": int(a["idle_in_xact"]), "oldest_xact_age_s": None if age is None else max(0.0, age),
                "client_backends": int(a["client_backends"])}

    def _read_database(self, t: float) -> dict | None:
        rows = self._query(SQL_DATABASE)
        if not rows:
            return None
        cur = {k: float(rows[0][k]) for k in COUNTERS if rows[0].get(k) is not None}
        prev, self._prev_counters = self._prev_counters, (t, cur)
        return {k: (rate(prev[1][k], cur[k], t - prev[0]) if prev and k in cur and k in prev[1] else None)
                for k in COUNTERS}

    def _read_statements(self, t: float) -> float | None:
        """Mean ms over the statements seen before whose counters did not go backwards; None when no call ran."""
        if t < self._stmts_off:
            return None
        try:
            rows = self._query(SQL_STATEMENTS)
        except psycopg.Error as exc:
            if getattr(exc, "sqlstate", None) in ("42P01", "55000"):
                self._stmts_off = t + STATEMENTS_OFF_S
            raise
        cur, calls, ms = {}, 0, 0.0
        for row in rows:
            if row["queryid"] is None:
                continue
            qid = str(int(row["queryid"]))
            c = (int(row["calls"]), float(row["total_exec_time"] or 0), int(row["rows"]))
            cur[qid] = c
            p = (self._prev_stmts or {}).get(qid)
            if p and c[0] >= p[0] and c[1] >= p[1] and c[2] >= p[2]:
                calls += c[0] - p[0]
                ms += c[1] - p[1]
        self._prev_stmts = cur
        return ms / calls if calls > 0 else None


def connect(host: str):
    """The observing user's single read-only connection (password from the environment, never logged)."""
    return psycopg.connect(host=host, port=5432, dbname="postgres", user="obs", password=os.environ["PG_OBS_PASS"],
                           sslmode="disable", application_name="atc-nvr-rec", options=OPTIONS,
                           connect_timeout=2, autocommit=True, row_factory=dict_row)
