"""PostgreSQL recorder: fake connections only; the SQL texts are compared with the agent's Go sampler."""
import re
from pathlib import Path

import psycopg
import pytest

from nvr import record_pg
from nvr.record_pg import PgRecorder

GO_DIRS = (Path("/work/pg-sampler-go"),
           Path(__file__).resolve().parents[2] / "agent/agents/atc/engine/postgresql/sampler")
ACT = {"active": 2, "total": 3, "lock_waiters": 0, "idle_in_xact": 1, "oldest_xact_age_s": 1.5, "client_backends": 4}
SETTINGS = {"max_connections": 100, "reserved": 3, "server_version_num": 160000}


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


class FakeConn:
    """Answers by SQL text from a script: a list of rows, or a callable returning rows (or raising)."""
    open_count = 0

    def __init__(self, script):
        self.script, self.closed, self.log = script, False, []
        FakeConn.open_count += 1

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql):
        self.log.append(sql)
        r = self.script[sql]
        self._rows = r() if callable(r) else r

    def fetchall(self):
        return self._rows

    def close(self):
        self.closed = True
        FakeConn.open_count -= 1


def db(xact, **kw):
    return [{"xact": xact, "blks_read": 0, "tup_returned": 0, "temp_files": 0, "deadlocks_conflicts": 0, **kw}]


def stmts(calls, ms, qid=7):
    return [{"queryid": qid, "query": "x", "calls": calls, "total_exec_time": ms, "rows": calls}]


def make(script, clock=None):
    clock = clock or Clock()
    conn = FakeConn({record_pg.SQL_ACTIVITY: [ACT], record_pg.SQL_SETTINGS: [SETTINGS],
                     record_pg.SQL_DATABASE: db(100), record_pg.SQL_STATEMENTS: [], **script})
    return PgRecorder(lambda: conn, "pg1", clock, lambda s: None, lambda: ""), conn, clock


def go_text():
    for d in GO_DIRS:
        if (d / "sql.go").exists():
            return (d / "sql.go").read_text()
    pytest.skip("agent sql.go not mounted")


def test_pg_recorder_sql_matches_go():
    src = go_text()
    q = src[src.index("var queries"):src.index("// statementsQuery")]
    texts = {}
    for name in ("activity", "database", "settings"):
        body = re.search(rf'"{name}":\s*(.*?)(?:,\n\t"|,\n\}})', q, re.S).group(1)
        texts[name] = "".join(re.findall(r"`([^`]*)`", body))
    assert record_pg.SQL_ACTIVITY == texts["activity"]
    assert record_pg.SQL_DATABASE == texts["database"]
    assert record_pg.SQL_SETTINGS == texts["settings"]
    assert record_pg.SQL_STATEMENTS == re.search(r"const statementsQuery = `([^`]*)`", src).group(1)


def test_pg_recorder_rates():
    cur = {"v": db(100)}
    rec, _, clock = make({record_pg.SQL_DATABASE: lambda: cur["v"]})
    first = rec.tick()
    assert first["r"]["xact"] is None and first["ok"]
    assert first["g"]["client_backends"] == 4 and first["g"]["connections"] == 3
    assert (first["max_connections"], first["reserved"]) == (100, 3)
    clock.t += 1
    cur["v"] = db(160)
    assert rec.tick()["r"]["xact"] == 60.0


def test_pg_recorder_counter_reset():
    cur = {"v": db(160)}
    rec, _, clock = make({record_pg.SQL_DATABASE: lambda: cur["v"]})
    rec.tick()
    clock.t += 1
    cur["v"] = db(10)
    assert rec.tick()["r"]["xact"] is None
    clock.t += 1
    cur["v"] = db(70)
    assert rec.tick()["r"]["xact"] == 60.0


def test_pg_recorder_statement_drop_gives_none_not_negative():
    cur = {"v": stmts(100, 1000.0)}
    rec, _, clock = make({record_pg.SQL_STATEMENTS: lambda: cur["v"]})
    rec.tick()
    clock.t += 5
    cur["v"] = stmts(50, 500.0)
    assert rec.tick()["query_mean_ms"] is None


def test_pg_recorder_mean_every_5s_carry_15s():
    cur = {"v": stmts(100, 1000.0)}
    rec, conn, clock = make({record_pg.SQL_STATEMENTS: lambda: cur["v"]})
    reads = lambda: conn.log.count(record_pg.SQL_STATEMENTS)  # noqa: E731
    assert rec.tick()["query_mean_ms"] is None  # nothing to difference yet
    out = {}
    for sec in range(1, 11):
        clock.t = 1000.0 + sec
        if sec == 5:
            cur["v"] = stmts(110, 1050.0)  # 10 calls, 50 ms -> 5 ms
        if sec == 10:
            cur["v"] = stmts(110, 1050.0)  # no calls this window
        out[sec] = rec.tick()["query_mean_ms"]
    assert reads() == 3  # t=0, 5, 10
    assert out[4] is None and out[5] == pytest.approx(5.0)
    assert out[9] == pytest.approx(5.0) and out[10] == pytest.approx(5.0)  # held (the t=10 read had no calls)
    clock.t = 1021.0  # over 15 s after the t=5 mean; the read at this tick had no calls
    assert rec.tick()["query_mean_ms"] is None
    assert reads() == 4


def test_pg_recorder_reconnects():
    clock = Clock()
    conns, calls = [], {"n": 0}

    def factory():
        calls["n"] += 1
        if calls["n"] <= 2:
            raise psycopg.OperationalError("down")
        c = FakeConn({record_pg.SQL_ACTIVITY: [ACT], record_pg.SQL_SETTINGS: [SETTINGS],
                      record_pg.SQL_DATABASE: db(1), record_pg.SQL_STATEMENTS: []})
        conns.append(c)
        return c

    FakeConn.open_count = 0
    rec = PgRecorder(factory, "pg1", clock, lambda s: None, lambda: "")
    seen = []
    for _ in range(8):
        row = rec.tick()
        seen.append((clock.t, row["ok"], calls["n"]))
        assert FakeConn.open_count <= 1
        clock.t += 0.5
    # attempt at 0 fails (retry in 1 s), attempt at 1.0 fails (retry in 2 s), attempt at 3.0 works
    assert [s[1] for s in seen] == [False] * 6 + [True, True]
    assert calls["n"] == 3 and len(conns) == 1


def test_pg_lost_connection_drops_and_rereads_settings():
    boom = {"on": False}

    def act():
        if boom["on"]:
            raise psycopg.OperationalError("server closed the connection")
        return [ACT]

    rec, conn, clock = make({record_pg.SQL_ACTIVITY: act})
    assert rec.tick()["ok"]
    boom["on"] = True
    clock.t += 1
    row = rec.tick()
    assert row["ok"] is False and conn.closed


def test_pg_cancelled_query_keeps_connection():
    def act():
        raise psycopg.errors.QueryCanceled("canceling statement due to statement timeout")

    rec, conn, _ = make({record_pg.SQL_ACTIVITY: act})
    row = rec.tick()
    assert row["ok"] is True and row["g"] == {} and not conn.closed


def test_pg_session_is_read_only(monkeypatch):
    seen = {}
    monkeypatch.setenv("PG_OBS_PASS", "s3cret")
    monkeypatch.setattr(psycopg, "connect", lambda **kw: seen.update(kw) or object())
    record_pg.connect("atc-pgdb1")
    for want in ("default_transaction_read_only=on", "statement_timeout=200", "lock_timeout=100"):
        assert want in seen["options"]
    assert seen["application_name"] == "atc-nvr-rec" and seen["user"] == "obs"
    assert seen["sslmode"] == "disable" and seen["autocommit"] is True
    assert seen["host"] == "atc-pgdb1" and seen["port"] == 5432 and seen["dbname"] == "postgres"
