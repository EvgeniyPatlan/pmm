import json
import threading

import pymysql
import pytest

from nvr.record import COUNTERS, GAUGES, Recorder


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.rows = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, args=None):
        self.conn.sqls.append(sql)
        if self.conn.fail_next:
            self.conn.fail_next = False
            raise pymysql.err.OperationalError(2013, "Lost connection")
        if "global_status" in sql:
            self.rows = [{"name": k, "val": str(v)} for k, v in self.conn.status.items()]
        elif "histogram" in sql:
            self.rows = [{"hi": hi, "n": n} for hi, n in self.conn.hist.items()]
        else:
            self.rows = []

    def fetchall(self):
        return self.rows


class FakeConn:
    def __init__(self, world):
        self.world = world
        self.sqls = world.sqls
        self.closed = False

    @property
    def status(self):
        return self.world.status

    @property
    def hist(self):
        return self.world.hist

    @property
    def fail_next(self):
        return self.world.fail_next

    @fail_next.setter
    def fail_next(self, v):
        self.world.fail_next = v

    def cursor(self):
        return FakeCursor(self)

    def close(self):
        self.closed = True
        self.world.open -= 1


class World:
    def __init__(self):
        self.sqls = []
        self.status = {n: 0 for n in GAUGES + COUNTERS}
        self.hist = {}
        self.fail_next = False
        self.open = 0
        self.max_open = 0
        self.opens = 0

    def factory(self):
        self.opens += 1
        self.open += 1
        self.max_open = max(self.max_open, self.open)
        return FakeConn(self)


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def make():
    w, c = World(), Clock()
    return w, c, Recorder(w.factory, "db1", clock=c, sleep=lambda s: None)


def test_row_has_rates_from_two_ticks():
    w, c, rec = make()
    w.status["Questions"] = 100
    w.status["Threads_running"] = 3
    first = rec.tick()
    assert first["ok"] and first["svc"] == "db1" and first["r"]["Questions"] is None
    assert first["g"]["Threads_running"] == 3.0
    c.t += 1
    w.status["Questions"] = 150
    second = rec.tick()
    assert second["r"]["Questions"] == pytest.approx(50.0)
    assert second["t"] == pytest.approx(1001.0)


def test_counter_reset_gives_missing_rate():
    w, c, rec = make()
    w.status["Questions"] = 100
    rec.tick()
    c.t += 1
    w.status["Questions"] = 50
    assert rec.tick()["r"]["Questions"] is None


def test_lost_connection_gives_missing_row_then_reconnects():
    w, c, rec = make()
    assert rec.tick()["ok"]
    w.fail_next = True
    c.t += 1
    lost = rec.tick()
    assert lost["ok"] is False and lost["g"] == {} and lost["p99_ms"] is None
    c.t += 1
    back = rec.tick()
    assert back["ok"]
    assert w.opens == 2 and w.max_open == 1


def test_reconnect_backs_off():
    w, c, rec = make()
    rec.tick()
    w.fail_next = True
    c.t += 1
    rec.tick()

    def refuse():
        w.opens += 1
        raise pymysql.err.OperationalError(2003, "refused")
    rec.conn_factory = refuse
    for _ in range(5):
        c.t += 0.5
        assert rec.tick()["ok"] is False
    assert w.opens <= 4  # 1 s, then 2 s between attempts, not one per tick


def test_queries_carry_time_limit_and_no_sql_text():
    w, c, rec = make()
    for _ in range(12):
        rec.tick()
        c.t += 1
    assert w.sqls
    for sql in w.sqls:
        assert "MAX_EXECUTION_TIME(200)" in sql and "LIMIT" in sql
        assert "SQL_TEXT" not in sql and "PROCESSLIST_INFO" not in sql


def test_p99_over_last_15_seconds():
    w, c, rec = make()
    us = 1_000_000  # picoseconds per microsecond
    w.hist = {1000 * us: 0, 50_000 * us: 0}
    rec.tick()
    for _ in range(16):
        c.t += 1
        w.hist = {1000 * us: w.hist[1000 * us] + 99, 50_000 * us: w.hist[50_000 * us] + 2}
        row = rec.tick()
    assert row["p99_ms"] == pytest.approx(50.0)


def test_run_writes_jsonl_until_stopped(tmp_path):
    w, c, rec = make()
    stop = threading.Event()
    ticks = []

    def sleep(s):
        c.t += 1
        ticks.append(s)
        if len(ticks) >= 3:
            stop.set()
    rec.sleep = sleep
    out = tmp_path / "rec-db1.jsonl"
    rec.run(out, stop)
    lines = [json.loads(x) for x in out.read_text().splitlines()]
    assert len(lines) >= 3 and all(x["svc"] == "db1" for x in lines)
