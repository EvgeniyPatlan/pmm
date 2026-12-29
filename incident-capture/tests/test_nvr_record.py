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
        elif "@@max_connections" in sql:
            self.rows = [{"v": self.conn.world.max_connections}]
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
        self.max_connections = 151
        self.diskstats = ""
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
    return w, c, Recorder(w.factory, "db1", clock=c, sleep=lambda s: None, diskstats=lambda: w.diskstats)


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


def diskstats(sda_busy_ms, nvme_busy_ms=0, part_busy_ms=0):
    def line(name, busy):
        return f"   8       0 {name} 100 0 800 50 200 0 1600 70 0 {busy} 120 0 0 0 0 0 0"
    return "\n".join([line("sda", sda_busy_ms), line("sda1", part_busy_ms), line("loop0", 99999),
                      line("nvme0n1", nvme_busy_ms)]) + "\n"


def test_recorder_row_has_gate_inputs():
    w, c, rec = make()
    w.max_connections = 200
    w.diskstats = diskstats(1000)
    first = rec.tick()
    assert first["max_connections"] == 200 and first["disk_busy"] is None  # no earlier reading to difference
    c.t += 1
    w.diskstats = diskstats(1400)
    row = rec.tick()
    assert row["max_connections"] == 200
    assert row["disk_busy"] == pytest.approx(0.4)


def test_disk_busy_is_the_busiest_whole_disk_and_skips_a_backwards_counter():
    w, c, rec = make()
    w.diskstats = diskstats(1000, nvme_busy_ms=5000, part_busy_ms=0)
    rec.tick()
    c.t += 2
    # sda 0.1, nvme0n1 0.75, the sda1 partition (900 ms/s) and loop0 are not disks the agent reads
    w.diskstats = diskstats(1200, nvme_busy_ms=6500, part_busy_ms=1800)
    assert rec.tick()["disk_busy"] == pytest.approx(0.75)
    c.t += 1
    w.diskstats = diskstats(1300, nvme_busy_ms=10)  # nvme counter went backwards: that disk is left out
    assert rec.tick()["disk_busy"] == pytest.approx(0.1)


def test_max_connections_is_read_once_per_connection():
    w, c, rec = make()
    for _ in range(3):
        rec.tick()
        c.t += 1
    assert sum("@@max_connections" in s for s in w.sqls) == 1
    w.fail_next = True
    rec.tick()                      # lost connection: a missing row without the new fields
    c.t += 60
    w.max_connections = 300
    assert rec.tick()["max_connections"] == 300
    assert sum("@@max_connections" in s for s in w.sqls) >= 2


def test_no_diskstats_gives_no_disk_busy():
    w, c, rec = make()
    rec.tick()
    c.t += 1
    assert rec.tick()["disk_busy"] is None
