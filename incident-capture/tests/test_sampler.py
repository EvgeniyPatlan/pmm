"""Sampler tests. The fake database records every query; lab-marked tests run the real ones."""
import io
import os

import pymysql
import pytest

from spike.sampler import Sampler, histogram_quantile, main, rate

STATUS = {"Threads_running": 2, "Threads_connected": 5, "Innodb_row_lock_current_waits": 0,
          "Questions": 1000, "Innodb_row_lock_waits": 0, "Innodb_row_lock_time": 0}
PS = 10**12


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


class FakeDB:
    """Answers by table name. Rows are dicts keyed by the column aliases the sampler selects."""

    def __init__(self, clock):
        self.clock, self.queries = clock, []
        self.latency, self.fail = 0.0, []            # fail: [(substring, exception)], used once each
        self.status, self.limit, self.max_connections, self.in_use = dict(STATUS), 10, 151, 1
        self.own_ps, self.user_ps, self.locks, self.replica = 0, 0, [], []
        self.hist, self.digests, self.sessions = [], [], []
        self.connects, self.open, self.max_open, self.thread_id = 0, 0, 0, 100
        self.connect_failures, self.conn = 0, None

    def connect(self):
        self.connects += 1
        if self.connect_failures:
            self.connect_failures -= 1
            raise pymysql.err.OperationalError(2003, "Can't connect")
        self.open += 1
        self.max_open = max(self.max_open, self.open)
        self.thread_id += 1
        self.conn = FakeConn(self)
        return self.conn

    def answer(self, sql):
        if "events_statements_current" in sql: return self.sessions
        if "CONNECTION_ID()" in sql: return [{"id": self.thread_id, "conn": self.thread_id + 1000}]
        if "max_user_connections" in sql: return [{"lim": self.limit, "maxc": self.max_connections}]
        if "performance_schema.users" in sql: return [{"n": self.in_use}]
        if "'Threads_connected' LIMIT 1" in sql: return [{"n": str(self.status["Threads_connected"])}]
        if "global_status" in sql: return [{"name": k, "val": str(v)} for k, v in self.status.items()]
        if "by_thread_by_event_name" in sql: return [{"ps": self.own_ps}]
        if "by_user_by_event_name" in sql: return [{"ps": self.user_ps}]
        if "data_lock_waits" in sql: return self.locks
        if "histogram_global" in sql: return [{"hi": h, "n": n} for h, n in self.hist]
        if "summary_by_digest" in sql: return self.digests
        if "REPLICA STATUS" in sql: return self.replica
        raise AssertionError(f"unexpected query {sql}")


class FakeConn:
    def __init__(self, db):
        self.db, self.dead, self.closed = db, False, False

    def cursor(self):
        return FakeCursor(self)

    def close(self):
        if not self.closed:
            self.closed = True
            self.db.open -= 1


class FakeCursor:
    description = ()

    def __init__(self, conn):
        self.conn, self.rows = conn, []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        db = self.conn.db
        db.queries.append(sql)
        db.clock.t += db.latency
        if self.conn.dead:
            raise pymysql.err.OperationalError(2013, "Lost connection")
        for item in list(db.fail):
            if item[0] in sql:
                db.fail.remove(item)
                raise item[1]
        self.rows = db.answer(sql)
        self.description = [(k,) for k in self.rows[0]] if self.rows else ()

    def fetchall(self):
        return [tuple(r.values()) for r in self.rows]


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def fake_db(clock):
    return FakeDB(clock)


@pytest.fixture
def sampler(fake_db, clock, tmp_path):
    return Sampler(fake_db.connect, clock, proc_root=str(tmp_path / "no-proc"))


def run(sampler, clock, seconds, start=0):
    out = []
    for t in range(start, start + seconds):
        clock.t = float(t)
        out.append(sampler.sample(float(t)))
    return out


# ---- pure functions -------------------------------------------------------------------

def test_rate_backwards_is_none(): assert rate(100, 5, 1.0) is None          # Review Focus 5
def test_rate_forward(): assert rate(100, 160, 2.0) == 30.0
def test_rate_needs_time(): assert rate(1, 2, 0) is None


def test_quantile_of_window():                                              # buckets keyed by upper bound in us
    assert histogram_quantile(0.99, {1000: 0, 5000: 0}, {1000: 98, 5000: 2}) == pytest.approx(0.005, rel=0.5)


def test_median_is_in_the_low_bucket():
    assert histogram_quantile(0.5, {1000: 0, 5000: 0}, {1000: 98, 5000: 2}) == pytest.approx(0.001, rel=0.5)


def test_no_queries_in_window_is_none(): assert histogram_quantile(0.99, {1000: 5}, {1000: 5}) is None


def test_histogram_reset_is_none(): assert histogram_quantile(0.99, {1000: 50}, {1000: 3}) is None


# ---- modes ----------------------------------------------------------------------------

def test_three_late_samples_enter_slow_mode(fake_db, sampler, clock):
    fake_db.latency = 0.26
    run(sampler, clock, 3)
    assert sampler.mode == "slow"
    fake_db.latency = 0.0
    clock.t = 299.0
    assert sampler.sample(299.0).mode == "slow"
    clock.t = 303.0
    assert sampler.sample(303.0).mode == "normal"


def test_two_late_samples_are_not_enough(fake_db, sampler, clock):
    fake_db.latency = 0.26
    run(sampler, clock, 2)
    fake_db.latency = 0.0
    run(sampler, clock, 2, start=2)
    assert sampler.mode == "normal"


def test_low_headroom_enters_slow_mode(fake_db, sampler, clock):
    fake_db.in_use = 9                                         # 9 of 10 connections
    assert run(sampler, clock, 1)[0].mode == "slow"
    assert sampler.slow_reason == "low headroom"


def test_unreadable_headroom_enters_slow_mode(fake_db, sampler, clock):
    fake_db.fail.append(("performance_schema.users", pymysql.err.OperationalError(3024, "interrupted")))
    s = run(sampler, clock, 1)[0]
    assert s.mode == "slow" and sampler.slow_reason == "headroom unreadable"
    assert any("headroom" in e for e in s.errors)


def test_enough_headroom_stays_normal(fake_db, sampler, clock):
    fake_db.in_use = 7
    assert run(sampler, clock, 1)[0].mode == "normal"


def test_over_one_percent_db_time_enters_slow_mode(fake_db, sampler, clock):
    modes = []
    for t in range(0, 80, 5):                                  # +0.8 s of own time per 5 s = 16% of a core
        fake_db.own_ps = t * 160_000_000_000
        clock.t = float(t)
        sampler.sample(float(t))
        modes.append(sampler.mode)
    assert modes[0] == "normal" and modes[-1] == "slow"
    assert sampler.slow_reason == "own database time"


def test_cheap_sampler_stays_normal(fake_db, sampler, clock):
    for t in range(0, 130, 5):                                 # 0.1% of a core
        fake_db.own_ps = t * 1_000_000_000
        clock.t = float(t)
        sampler.sample(float(t))
    assert sampler.mode == "normal"


def test_slow_mode_samples_every_ten_seconds(fake_db, sampler, clock):
    fake_db.in_use = 9
    got = [s is not None for s in run(sampler, clock, 25)]
    assert [i for i, g in enumerate(got) if g] == [0, 10, 20]


# ---- timing ---------------------------------------------------------------------------

def test_late_tick_is_skipped_not_queued(sampler, clock):
    assert sampler.sample(0.0) is not None
    assert sampler.sample(0.5) is None                         # not due yet
    clock.t = 5.0
    assert sampler.sample(5.0) is not None                     # four ticks missed, one sample
    assert sampler.sample(5.2) is None
    assert sampler.sample(6.0) is not None


def test_slower_groups_run_at_their_own_cadence(fake_db, sampler, clock):
    run(sampler, clock, 7)
    count = lambda part: sum(part in q for q in fake_db.queries)
    assert count("global_status") == 7
    assert count("histogram_global") == 2                      # t=0 and t=5
    assert count("REPLICA STATUS") == 1                        # t=0 only; next at t=10


# ---- what is queried ------------------------------------------------------------------

def test_lock_pairs_read_only_when_waiting(fake_db, sampler, clock):
    run(sampler, clock, 1)
    assert not any("data_lock_waits" in q for q in fake_db.queries)
    fake_db.status["Innodb_row_lock_current_waits"] = 2
    fake_db.locks = [{"waiting": 7, "blocking": 3}]
    s = run(sampler, clock, 1, start=1)[0]
    assert any("data_lock_waits" in q for q in fake_db.queries)
    assert s.lock_pairs == [{"waiting": 7, "blocking": 3}]


def test_sql_text_never_selected(fake_db, sampler, clock):
    fake_db.status["Innodb_row_lock_current_waits"] = 1
    run(sampler, clock, 12)
    joined = " ".join(fake_db.queries).upper()
    assert "SQL_TEXT" not in joined
    assert "PROCESSLIST_INFO" not in joined
    assert " INFO" not in joined.replace("INFORMATION", "")
    assert "QUERY_SAMPLE_TEXT" not in joined


def test_every_query_has_time_and_row_limits(fake_db, sampler, clock):
    fake_db.status["Innodb_row_lock_current_waits"] = 1
    run(sampler, clock, 12)
    assert fake_db.queries
    for q in fake_db.queries:
        if q.startswith("SHOW REPLICA STATUS"):                 # SHOW takes no hint; the read timeout bounds it
            continue
        assert q.startswith("SELECT /*+ MAX_EXECUTION_TIME(200) */"), q
        assert " LIMIT " in q or " FROM " not in q, q


# ---- connection handling --------------------------------------------------------------

def test_reconnect_never_opens_a_second_connection(fake_db, sampler, clock):   # Review Focus 2
    for t in range(5):
        clock.t = float(t)
        sampler.sample(float(t))
        fake_db.conn.dead = True                               # the server killed the connection
    assert fake_db.max_open == 1
    assert fake_db.connects >= 3


def test_dead_connection_is_closed_before_reconnect(fake_db, sampler, clock):
    run(sampler, clock, 1)
    first = fake_db.conn
    first.dead = True
    run(sampler, clock, 1, start=1)
    assert first.closed
    run(sampler, clock, 1, start=2)
    assert fake_db.conn is not first and fake_db.open == 1


def test_connect_failure_backs_off_with_injected_clock(fake_db, sampler, clock):
    fake_db.connect_failures = 3
    results = [(t, sampler.sample(float(t)), clock.__setattr__("t", float(t + 1))) for t in range(12)]
    attempts = fake_db.connects
    assert [r[1] is None for r in results[:4]] == [True] * 4
    assert attempts < 8                                        # not one per tick: 1 s, 2 s, 4 s waits
    assert any(r[1] is not None for r in results)             # and it recovers


def test_reconnect_changes_thread_id_and_deltas_are_missing(fake_db, sampler, clock):
    fake_db.own_ps, fake_db.user_ps = 2 * PS, 5 * PS
    run(sampler, clock, 6)
    fake_db.own_ps, fake_db.user_ps = 3 * PS, 6 * PS
    first_thread = sampler.thread_id
    fake_db.conn.dead = True
    run(sampler, clock, 1, start=6)                            # detects the loss
    assert sampler.thread_id is None
    s = run(sampler, clock, 1, start=7)[0]                     # reconnects
    assert sampler.thread_id != first_thread
    assert s.own_db_delta is None and s.user_db_delta is None
    assert all(v is None for v in s.rates.values())


def test_killed_query_does_not_crash_or_drop_connection(fake_db, sampler, clock):
    run(sampler, clock, 1)
    conn = fake_db.conn
    fake_db.fail.append(("global_status", pymysql.err.OperationalError(3024, "Query execution was interrupted")))
    s = run(sampler, clock, 1, start=1)[0]
    assert s is not None and any("global_status" in e for e in s.errors)
    assert s.status is None
    assert fake_db.conn is conn and not conn.closed
    assert run(sampler, clock, 1, start=2)[0].status is not None


def test_lock_pairs_failure_keeps_status_and_rates(fake_db, sampler, clock):
    run(sampler, clock, 1)
    fake_db.status["Innodb_row_lock_current_waits"] = 3
    fake_db.status["Questions"] = 1050
    fake_db.fail.append(("data_lock_waits", pymysql.err.OperationalError(3024, "interrupted")))
    s = run(sampler, clock, 1, start=1)[0]
    assert s.lock_pairs is None and any(e.startswith("lock_pairs") for e in s.errors)
    assert s.status["Questions"] == 1050 and s.rates["Questions"] == pytest.approx(50.0)
    fake_db.status["Questions"] = 1100                         # the next tick's rate is against this tick's status
    assert run(sampler, clock, 1, start=2)[0].rates["Questions"] == pytest.approx(50.0)


# ---- free connections -----------------------------------------------------------------

def test_free_connections(fake_db, sampler, clock):
    fake_db.in_use = 3
    run(sampler, clock, 1)
    assert sampler.free_connections() == 7


def test_free_connections_unlimited_is_max_connections_minus_server_threads(fake_db, sampler, clock):
    fake_db.limit, fake_db.in_use = 0, 11                      # the user's own count is irrelevant when unlimited
    fake_db.status["Threads_connected"] = 20
    run(sampler, clock, 1)
    assert sampler.free_connections() == 131


def test_free_connections_unlimited_floors_at_zero(fake_db, sampler, clock):
    fake_db.limit, fake_db.max_connections = 0, 151
    fake_db.status["Threads_connected"] = 160
    run(sampler, clock, 1)
    assert sampler.free_connections() == 0


def test_free_connections_unlimited_unreadable_is_zero(fake_db, sampler, clock):
    fake_db.limit = 0
    run(sampler, clock, 1)
    fake_db.fail.append(("'Threads_connected' LIMIT 1", pymysql.err.OperationalError(3024, "interrupted")))
    assert sampler.free_connections() == 0


def test_free_connections_before_connect_is_zero(sampler):
    assert sampler.free_connections() == 0


def test_free_connections_fails_closed(fake_db, sampler, clock):
    run(sampler, clock, 1)
    fake_db.fail.append(("performance_schema.users", pymysql.err.OperationalError(3024, "interrupted")))
    assert sampler.free_connections() == 0
    fake_db.conn.dead = True
    assert sampler.free_connections() == 0
    assert sampler.free_connections() == 0                     # connection now gone


def test_limit_is_read_once(fake_db, sampler, clock):
    run(sampler, clock, 3)
    sampler.free_connections()
    assert sum("max_user_connections" in q for q in fake_db.queries) == 1


# ---- values ---------------------------------------------------------------------------

def test_units_are_seconds(fake_db, sampler, clock):
    fake_db.own_ps, fake_db.user_ps = 3 * PS // 2, 10 * PS
    run(sampler, clock, 1)
    assert sampler.own_db_seconds() == pytest.approx(1.5)
    assert sampler.user_db_seconds() == pytest.approx(10.0)


def test_own_seconds_add_up_across_reconnects(fake_db, sampler, clock):
    fake_db.own_ps = 2 * PS
    run(sampler, clock, 1)
    fake_db.conn.dead = True
    run(sampler, clock, 1, start=1)                            # connection lost
    assert sampler.own_db_seconds() == pytest.approx(2.0)      # not 0 during the outage
    fake_db.own_ps = PS // 2                                   # a new thread starts from zero
    run(sampler, clock, 1, start=2)
    assert sampler.own_db_seconds() == pytest.approx(2.5)


def test_user_seconds_survive_outage_and_epoch_marks_a_reset(fake_db, sampler, clock):
    fake_db.user_ps = 10 * PS
    run(sampler, clock, 1)
    epoch = sampler.user_epoch
    fake_db.conn.dead = True
    run(sampler, clock, 1, start=1)
    assert sampler.user_db_seconds() == pytest.approx(10.0) and sampler.user_epoch == epoch
    fake_db.user_ps = 12 * PS
    run(sampler, clock, 1, start=2)
    assert sampler.user_db_seconds() == pytest.approx(12.0) and sampler.user_epoch == epoch
    fake_db.user_ps = 3 * PS                                   # server restart
    run(sampler, clock, 1, start=7)
    assert sampler.user_db_seconds() == pytest.approx(3.0) and sampler.user_epoch == epoch + 1


def test_flapping_connection_cannot_reset_the_own_cost_guard(fake_db, sampler, clock):
    for t in range(0, 130, 5):                                 # 16% of a core, new connection every 20 s
        fake_db.own_ps = (t % 20) * 160_000_000_000
        clock.t = float(t)
        sampler.sample(float(t))
        if t % 20 == 15:
            fake_db.conn.dead = True
    assert sampler.mode == "slow" and sampler.slow_reason == "own database time"


def test_db_time_deltas_and_reset(fake_db, sampler, clock):
    fake_db.own_ps, fake_db.user_ps = PS, 4 * PS
    assert run(sampler, clock, 1)[0].own_db_delta is None
    fake_db.own_ps, fake_db.user_ps = 2 * PS, 7 * PS
    s = run(sampler, clock, 1, start=5)[0]
    assert (s.own_db_delta, s.user_db_delta) == (pytest.approx(1.0), pytest.approx(3.0))
    fake_db.user_ps = PS                                       # statistics were truncated
    assert run(sampler, clock, 1, start=10)[0].user_db_delta is None


def test_counter_rates_and_reset(fake_db, sampler, clock):
    run(sampler, clock, 1)
    fake_db.status["Questions"] = 1050
    assert run(sampler, clock, 1, start=1)[0].rates["Questions"] == pytest.approx(50.0)
    fake_db.status["Questions"] = 10                           # FLUSH STATUS or restart
    assert run(sampler, clock, 1, start=2)[0].rates["Questions"] is None


def test_histogram_quantiles_over_window(fake_db, sampler, clock):
    fake_db.hist = [(1_000_000_000, 10)]                       # 1000 us upper bound, in picoseconds
    run(sampler, clock, 1)
    fake_db.hist = [(1_000_000_000, 108), (5_000_000_000, 2)]
    s = run(sampler, clock, 1, start=5)[0]
    assert s.p50 == pytest.approx(0.001) and s.p99 == pytest.approx(0.005)
    run(sampler, clock, 1, start=10)
    s = run(sampler, clock, 1, start=25)[0]                    # nothing new in the last 15 s
    assert s.p50 is None and s.p99 is None


def test_digest_deltas(fake_db, sampler, clock):
    row = {"db": "sbtest", "digest": "abc", "text": "SELECT * FROM `t` WHERE `id` = ?", "n": 10, "ps": 2 * PS}
    fake_db.digests = [row]
    assert run(sampler, clock, 1)[0].digests[0]["count_delta"] is None
    fake_db.digests = [{**row, "n": 15, "ps": 3 * PS}]
    d = run(sampler, clock, 1, start=5)[0].digests[0]
    assert d["count_delta"] == 5 and d["seconds_delta"] == pytest.approx(1.0) and d["text"].endswith("?")


def test_replication_empty_is_none(fake_db, sampler, clock):
    assert run(sampler, clock, 1)[0].replication is None


def test_replication_row(fake_db, sampler, clock):
    fake_db.replica = [{"Replica_IO_Running": "Yes", "Replica_SQL_Running": "Yes", "Seconds_Behind_Source": 7}]
    assert run(sampler, clock, 1)[0].replication == {"io_running": "Yes", "sql_running": "Yes", "lag_seconds": 7}


def test_sessions_and_missing_host_signals(fake_db, sampler, clock):
    fake_db.sessions = [{"id": 9, "user": "app", "host": "10.0.0.1", "command": "Query", "state": "executing",
                         "time": 3, "digest": "d1", "digest_text": "SELECT ?"}]
    s = run(sampler, clock, 1)[0]
    assert s.sessions == fake_db.sessions
    assert s.host == {"cpu_busy": None, "disk_busy": None, "mem_available_bytes": None, "swap_used_bytes": None}


def test_host_signals_from_proc(fake_db, clock, tmp_path):
    (tmp_path / "meminfo").write_text("MemAvailable:    2048 kB\nSwapTotal:  1000 kB\nSwapFree:  400 kB\n")
    (tmp_path / "stat").write_text("cpu  100 0 100 800 0 0 0 0 0 0\n")
    (tmp_path / "diskstats").write_text("   8       0 sda 1 0 1 0 1 0 1 0 0 100 0 0 0 0 0 0 0\n")
    s = Sampler(fake_db.connect, clock, proc_root=str(tmp_path))
    first = s.sample(0.0)
    assert first.host["mem_available_bytes"] == 2048 * 1024 and first.host["swap_used_bytes"] == 600 * 1024
    assert first.host["cpu_busy"] is None                      # needs two readings
    (tmp_path / "stat").write_text("cpu  150 0 150 900 0 0 0 0 0 0\n")
    (tmp_path / "diskstats").write_text("   8       0 sda 1 0 1 0 1 0 1 0 0 600 0 0 0 0 0 0 0\n")
    clock.t = 5.0
    second = s.sample(5.0)
    assert second.host["cpu_busy"] == pytest.approx(0.5)
    assert second.host["disk_busy"] == pytest.approx(0.1)


# ---- command line ---------------------------------------------------------------------

def test_cli_prints_counts_mode_and_own_time_but_no_password(fake_db, clock, monkeypatch):
    monkeypatch.setenv("MYSQL_PMM_PASS", "s3cret-value")
    fake_db.own_ps = PS // 4
    out = io.StringIO()
    code = main(["--seconds", "3"], connect=fake_db.connect, clock=clock,
                sleep=lambda s: setattr(clock, "t", clock.t + s), out=out)
    text = out.getvalue()
    assert code == 0 and "samples=3" in text and "mode=normal" in text and "own_db_seconds=0.250" in text
    assert "s3cret-value" not in text


def test_cli_without_password_fails_without_printing(monkeypatch):
    monkeypatch.delenv("MYSQL_PMM_PASS", raising=False)
    out = io.StringIO()
    assert main(["--seconds", "1"], out=out) == 2


# ---- live ------------------------------------------------------------------------------

def live_sampler():
    import time
    from spike.sampler import connect_from_env
    return Sampler(connect_from_env, time.monotonic)


@pytest.mark.lab
def test_live_every_query_runs_as_the_pmm_user():
    s = live_sampler()
    first = s.sample(0.0)
    assert first is not None and first.errors == (), first.errors
    second = s.sample(5.0)                                     # the 5 s group again, with a window
    assert second.errors == ()
    assert second.status["Threads_connected"] >= 1
    assert second.sessions is not None
    assert not [k for r in second.sessions for k in r if "info" in k.lower()]
    assert second.replication is None                          # the lab server is not a replica
    assert second.digests and any(d["seconds_delta"] is not None for d in second.digests)
    assert s.own_db_seconds() > 0 and s.user_db_seconds() > 0
    assert 0 < s.free_connections() <= 10
    assert float(s._q("threads_connected")[0]["n"]) >= 1       # the unlimited-user headroom query is valid


@pytest.mark.lab
def test_live_lock_pairs_query_is_valid_when_forced():
    s = live_sampler()
    s.sample(0.0)
    assert s.read_lock_pairs() is not None                     # real column names, real privilege


@pytest.mark.lab
def test_live_histogram_quantiles_have_real_values():
    s = live_sampler()
    s.sample(0.0)
    import time
    time.sleep(1)
    got = s.sample(5.0)
    assert got.p99 is None or 0 < got.p99 < 60


@pytest.mark.lab
def test_live_killed_connection_is_replaced_by_one_connection():
    import time
    from tests.conftest import root_query
    s = live_sampler()
    s.sample(0.0)
    tid = s.thread_id
    conn_id = s.connection_id
    _kill(conn_id)
    time.sleep(0.2)
    s.sample(1.0)                                              # notices the loss
    time.sleep(0.05)
    got = s.sample(2.0)                                        # reconnects
    assert got is not None and s.thread_id != tid
    assert s.connection_id != conn_id
    assert root_query("SELECT COUNT(*) FROM performance_schema.threads WHERE PROCESSLIST_USER='pmm' "
                      f"AND PROCESSLIST_ID IN ({s.connection_id}, {conn_id})") == 1


def _kill(conn_id):
    conn = pymysql.connect(host="127.0.0.1", user="root", password=os.environ["MYSQL_ROOT_PASS"])
    with conn, conn.cursor() as cur:
        cur.execute(f"KILL CONNECTION {int(conn_id)}")
