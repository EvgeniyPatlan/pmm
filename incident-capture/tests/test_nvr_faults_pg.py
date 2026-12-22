import json
import random
import threading
import time

import pytest
import psycopg
from psycopg import errors

from nvr import engines, faults_pg
from nvr.faults import Injector, conn_target
from nvr.faults_pg import PgActions
from nvr.run import record
from nvr.schedule import HARMFUL, HARMLESS, Event, draw_events


class FakeCur:
    def __init__(self, conn):
        self.conn = conn
        self.row = None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, args=None):
        self.conn.log.append((sql, args))
        for needle, outcome in self.conn.rules:
            if needle in sql:
                if isinstance(outcome, Exception):
                    raise outcome
                self.row = outcome
                return
        self.row = None

    def fetchone(self):
        return self.row

    def fetchall(self):
        return [self.row] if self.row else []


class FakeConn:
    def __init__(self, log, rules):
        self.log, self.rules = log, rules
        self.closed = False

    def cursor(self):
        return FakeCur(self)

    def close(self):
        self.closed = True


class Factory:
    def __init__(self, rules=()):
        self.log, self.rules, self.opened = [], list(rules), 0

    def __call__(self):
        self.opened += 1
        return FakeConn(self.log, self.rules)

    def sqls(self):
        return [s for s, _ in self.log]


class Broker:
    def __init__(self):
        self.calls = []

    def __call__(self, *words, **kw):
        self.calls.append(words)
        return "clean" if words[0] == "clean" else "ok"


def actions(rules=(), **kw):
    f = Factory(rules)
    return PgActions("atc-pgdb1", 1, f, Broker(), sleep=lambda s: None, **kw), f


def test_pg_lock_ramps():
    a, f = actions([("count(*)", {"n": 20})])
    for frac in (0.25, 0.5, 1.0):
        a.level("lock", frac)
    ranges = [args for s, args in f.log if "FOR UPDATE" in s]
    assert ranges == [(0, 5), (5, 10), (10, 20)]
    assert f.opened == 1


def test_pg_lock_keeps_held_rows_when_a_step_waits():
    a, f = actions([("count(*)", {"n": 20})])
    a.level("lock", 0.5)
    f.rules.insert(0, ("FOR UPDATE", errors.LockNotAvailable()))
    a.level("lock", 1.0)
    assert any("ROLLBACK TO SAVEPOINT" in s for s in f.sqls())
    assert a._locked_rows == 10
    f.rules.pop(0)
    a.level("lock", 1.0)
    assert a._locked_rows == 20


def test_pg_conn_target_respects_reserve():
    rules = [("max_connections", {"m": 100, "r": 3, "c": 20})]
    a, f = actions(rules)
    a._spawn_to = lambda n, loop: None
    a.level("conn", 1.0)
    assert a._target == conn_target(97, 20, 1.0) == 47


class PkeyDb:
    """A table that keeps its primary key state: constraint, index (None, 'valid' or 'invalid') and ALTER failures."""

    def __init__(self, index=None, alter_failures=0, create_fails=False):
        self.has_pkey, self.index, self.alter_failures, self.create_fails = False, index, alter_failures, create_fails
        self.log = []

    def __call__(self):
        return PkeyConn(self)

    def sqls(self):
        return [s for s, _ in self.log]


class PkeyConn:
    def __init__(self, db):
        self.db, self.row = db, None

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def close(self):
        pass

    def fetchone(self):
        return self.row

    def execute(self, sql, args=None):
        db = self.db
        db.log.append((sql, args))
        self.row = None
        if "FROM pg_constraint" in sql:
            self.row = {"ok": 1} if db.has_pkey else None
        elif "FROM pg_index" in sql:
            self.row = None if db.index is None else {"valid": db.index == "valid"}
        elif sql.startswith("DROP INDEX CONCURRENTLY"):
            db.index = None
        elif sql.startswith("CREATE UNIQUE INDEX CONCURRENTLY"):
            if db.create_fails:
                raise errors.QueryCanceled()
            db.index = db.index or "valid"
        elif "ADD CONSTRAINT" in sql:
            if db.alter_failures:
                db.alter_failures -= 1
                raise errors.LockNotAvailable()
            db.has_pkey = True


def plan_actions(db):
    a = PgActions("atc-pgdb1", 1, db, Broker(), sleep=lambda s: None)
    a._dropped = True
    return a


def test_pg_plan_drops_once_and_restores():
    a, f = actions()
    for frac in (0.0, 0.3, 0.6, 1.0):
        a.level("plan", frac)
    assert len([s for s in f.sqls() if "DROP CONSTRAINT" in s]) == 1


def test_pg_restore_builds_the_index_then_attaches_it():
    db = PkeyDb()
    plan_actions(db).stop("plan")
    sqls = db.sqls()
    create = next(i for i, s in enumerate(sqls) if s.startswith("CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS "
                                                                  "pgbench_accounts_pkey ON public.pgbench_accounts (aid)"))
    alter = next(i for i, s in enumerate(sqls) if s == "ALTER TABLE public.pgbench_accounts ADD CONSTRAINT "
                 "pgbench_accounts_pkey PRIMARY KEY USING INDEX pgbench_accounts_pkey")
    assert create < alter and "SET statement_timeout = '600s'" in sqls[:create]
    assert "SET lock_timeout = '1s'" in sqls[create:alter]
    assert db.has_pkey and not any("DROP INDEX" in s for s in sqls)


def test_pg_restore_drops_an_invalid_index_first():
    db = PkeyDb(index="invalid")
    plan_actions(db).stop("plan")
    sqls = db.sqls()
    drop = next(i for i, s in enumerate(sqls) if s.startswith("DROP INDEX CONCURRENTLY"))
    assert drop < next(i for i, s in enumerate(sqls) if s.startswith("CREATE UNIQUE INDEX")) and db.has_pkey


def test_pg_restore_does_nothing_when_the_key_is_there():
    db = PkeyDb()
    db.has_pkey = True
    plan_actions(db).stop("plan")
    assert not any(s.startswith(("CREATE", "ALTER", "DROP")) for s in db.sqls())


def test_pg_restore_sends_no_statement_inside_a_transaction_block():
    db = PkeyDb(index="invalid", alter_failures=2)
    plan_actions(db).stop("plan")
    for sql in db.sqls():
        assert not sql.lstrip().upper().startswith(("BEGIN", "DO"))
        assert "DO $$" not in sql and ";" not in sql.strip().rstrip(";")


def test_pg_restore_retries_the_attach_on_a_lock_timeout():
    db = PkeyDb(alter_failures=3)
    plan_actions(db).stop("plan")
    assert db.has_pkey
    assert len([s for s in db.sqls() if "ADD CONSTRAINT" in s]) == 4


def test_pg_plan_drop_retried_while_lock_unavailable():
    a, f = actions([("DROP CONSTRAINT", errors.LockNotAvailable())])
    a.level("plan", 0.5)
    assert not a._dropped
    f.rules.clear()
    a.level("plan", 0.6)
    assert a._dropped


def test_pg_plan_restore_failure_marks_dirty(tmp_path):
    f = PkeyDb(alter_failures=10_000)
    acts = plan_actions(f)
    with pytest.raises(RuntimeError, match="not restored after 60"):
        acts.stop("plan")
    assert sum(1 for s in f.sqls() if "ADD CONSTRAINT" in s) == 60
    log = tmp_path / "inject-pg1.jsonl"
    f2 = PkeyDb(alter_failures=10_000)
    acts2 = PgActions("atc-pgdb1", 1, f2, acts.broker, sleep=lambda s: None)
    t = [0.0]
    inj = Injector("pg1", 1, acts2, acts2.broker, log, clock=lambda: t[0],
                   sleep=lambda s: t.__setitem__(0, t[0] + s), load=lambda: 1.0, load_skip=24.0)
    inj.run(Event("plan", 0, 2, 2, 1.0), threading.Event())
    phases = [json.loads(x)["phase"] for x in log.read_text().splitlines()]
    assert "dirty" in phases and inj.dirty


def test_pg_stop_terminates_fault_sessions():
    a, f = actions()
    a.stop("lock")
    assert any("pg_terminate_backend" in s and "application_name = 'atc-nvr-fault'" in s for s in f.sqls())


def test_pg_cpu_ramp_starts_at_one_and_resets():
    a, f = actions()
    a.intensity = 1.0
    a.level("cpu", 0.0)
    assert a.broker.calls == []
    a.level("cpu", 0.5)
    a.level("cpu", 1.0)
    cpus = [c[2] for c in a.broker.calls if c[0] == "cpus"]
    assert cpus[0] < 1.0 and cpus[-1] == 0.02
    a.stop("cpu")
    assert a.broker.calls[-1] == ("cpus_reset", 1)


def test_pg_fault_sessions_are_threads_that_end():
    a, f = actions([("pg_sleep", None)])
    a.level("spike", 1.0)
    assert len(a._threads) == 8
    a.stop("spike")
    assert a._threads == []


def test_injector_load_skip_is_configurable(tmp_path):
    log = tmp_path / "l.jsonl"
    a, f = actions()
    inj = Injector("pg1", 1, a, a.broker, log, load=lambda: 30.0, load_skip=24.0)
    inj.run(Event("spike", 0, 1, 1, 1.0), threading.Event())
    assert json.loads(log.read_text().splitlines()[0])["phase"] == "skipped_load"


# draw_events(Random(7), 1) as produced before the harmful/harmless parameters existed
PINNED = [('spike', 698.9, 30.7, 8.4, 0.68), ('lock', 805.0, 16.7, 43.8, 0.62), ('lock', 991.6, 25.5, 8.1, 0.79), ('cpu', 1132.8, 17.1, 71.5, 0.71), ('lock', 1346.3, 40.2, 24.0, 0.79), ('spike', 1547.2, 35.5, 16.9, 0.81), ('query', 1719.2, 50.0, 11.9, 0.68), ('spike', 1870.9, 35.1, 5.7, 0.76), ('lock', 2076.7, 28.0, 45.8, 0.76), ('lock', 2230.3, 48.2, 2.4, 0.88), ('query', 2409.7, 29.1, 53.4, 0.79), ('lock', 2606.9, 57.5, 22.9, 0.53), ('cpu', 2831.5, 59.7, 9.1, 0.86), ('lock', 3066.7, 48.7, 2.1, 0.75), ('query', 3203.7, 38.8, 8.4, 0.54), ('cpu', 3364.8, 54.8, 8.2, 0.85)]


def test_draw_events_mysql_pinned_and_pg_kinds():
    ev = draw_events(random.Random(7), 1)
    assert [(e.kind, e.start_s, e.ramp_s, e.hold_s, e.intensity) for e in ev] == PINNED
    assert ev == draw_events(random.Random(7), 1, harmful=HARMFUL, harmless=HARMLESS)
    pg = engines.POSTGRESQL
    kinds = {e.kind for e in draw_events(random.Random(3), 24, harmful=pg.harmful, harmless=pg.harmless)}
    assert {"plan", "temp"} <= kinds and "query" not in kinds




class RecConn:
    def cursor(self):
        return FakeCur(FakeConn([], []))

    def close(self):
        pass


def test_record_meta_has_engine(tmp_path, monkeypatch):
    monkeypatch.setattr("nvr.faults.host_load", lambda *a: 0.0)

    class Act:
        intensity = 1.0

        def level(self, kind, frac):
            pass

        def stop(self, kind):
            pass
    hosts = []
    record("pg-dev", hours=2 / 3600, out=tmp_path, seed=5, broker=Broker(),
           recorder_conn=lambda host: (hosts.append(host), RecConn)[1], actions_for=lambda n: Act(),
           events_for=lambda n, rng: [], period=0.2, engine=engines.POSTGRESQL)
    meta = json.loads((tmp_path / "meta.json").read_text())
    assert meta["engine"] == "postgresql" and meta["tables"] == 20
    assert (tmp_path / "rec-pg1.jsonl").exists() and (tmp_path / "rec-pg3.jsonl").exists()
    assert sorted(hosts) == ["atc-pgdb1", "atc-pgdb2", "atc-pgdb3"]


class LateConn:
    """A session whose pg_sleep blocks until a terminate has been issued after it connected."""

    def __init__(self, shared):
        self.shared = shared
        self.born = shared["terminates"]

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def close(self):
        pass

    def fetchone(self):
        return None

    def execute(self, sql, args=None):
        sh = self.shared
        if "pg_terminate_backend" in sql:
            with sh["lock"]:
                sh["terminates"] += 1
            sh["first"].set()
        elif "pg_sleep" in sql:
            while sh["terminates"] <= self.born:
                time.sleep(0.01)
            raise psycopg.OperationalError("terminated")


def test_pg_stop_ends_a_session_opened_after_the_first_terminate():
    sh = {"terminates": 0, "lock": threading.Lock(), "first": threading.Event(), "entered": threading.Event(), "workers": 0}

    def factory():
        if threading.current_thread() is not threading.main_thread() and sh["workers"] == 0:
            sh["workers"] = 1
            sh["entered"].set()
            sh["first"].wait(5)  # connects only after the first terminate ran
        return LateConn(sh)
    a = PgActions("atc-pgdb1", 1, factory, Broker(), sleep=lambda s: None)
    a._target = 1
    a.level("conn", 1.0)
    # the worker must be between its stop check and its connect when stop() starts, or it never connects at all
    assert sh["entered"].wait(5)
    t0 = time.monotonic()
    a.stop("conn")
    assert time.monotonic() - t0 < 10
    assert a._threads == [] and sh["terminates"] >= 2


def test_pg_stop_restores_pkey_even_when_cpus_reset_fails():
    f = PkeyDb()
    a = plan_actions(f)

    def broker(*words, **kw):
        if words[0] == "cpus_reset":
            raise OSError("broker down")
        return "ok"
    a.broker = broker
    a._cpu = 0.5  # a cpu ramp left the limit lowered
    with pytest.raises(RuntimeError, match="cpus_reset: broker down"):
        a.stop("plan")
    assert f.has_pkey
