import json
import random
import threading

import pytest

from nvr.faults import Injector, conn_target
from nvr.schedule import HARMFUL, HARMLESS, WARMUP_S, Event, draw_events


def test_events_respect_bounds():
    events = draw_events(random.Random(1), hours=3)
    assert len(events) > 40
    assert events[0].start_s >= WARMUP_S
    for e in events:
        total = e.ramp_s + e.hold_s
        assert 30 <= total <= 90
        assert 15 <= e.ramp_s <= 60
        assert 0.5 <= e.intensity <= 1.0
        assert e.kind in HARMFUL + HARMLESS
    for a, b in zip(events, events[1:]):
        gap = b.start_s - (a.start_s + a.ramp_s + a.hold_s)
        assert 60 <= gap <= 180
    assert events[-1].start_s + events[-1].ramp_s + events[-1].hold_s <= 3 * 3600
    harmless = sum(e.kind in HARMLESS for e in events) / len(events)
    assert 0.08 < harmless < 0.35
    assert {e.kind for e in events} == set(HARMFUL + HARMLESS)


def test_events_are_reproducible_from_the_seed():
    assert draw_events(random.Random(7), 1) == draw_events(random.Random(7), 1)


def test_conn_storm_keeps_reserve():
    assert conn_target(max_connections=151, connected=20, intensity=1.0) == 151 - 30 - 20
    assert conn_target(max_connections=151, connected=140, intensity=1.0) == 0
    assert conn_target(max_connections=151, connected=20, intensity=0.5) == (151 - 30 - 20) // 2


class FakeActions:
    def __init__(self, fail_stop=False):
        self.calls = []
        self.fail_stop = fail_stop

    def level(self, kind, frac):
        self.calls.append(("level", kind, round(frac, 2)))

    def stop(self, kind):
        self.calls.append(("stop", kind))
        if self.fail_stop:
            raise RuntimeError("could not restore")


class FakeBroker:
    def __init__(self, clean=True):
        self.calls = []
        self.clean = clean

    def __call__(self, *words, **kw):
        self.calls.append(words)
        if words[0] == "clean":
            return "clean" if self.clean else "dirty cpus=200000000 helpers=0"
        return "ok"


def make(tmp_path, actions=None, broker=None, load=lambda: 1.0):
    t = [0.0]
    log = tmp_path / "inject-db1.jsonl"
    inj = Injector("db1", 1, actions or FakeActions(), broker or FakeBroker(), log,
                   clock=lambda: t[0], sleep=lambda s: t.__setitem__(0, t[0] + s), load=load)
    return inj, log


def phases(log):
    return [json.loads(x)["phase"] for x in log.read_text().splitlines()]


def test_every_phase_is_logged(tmp_path):
    actions = FakeActions()
    inj, log = make(tmp_path, actions)
    inj.run(Event("lock", 0, ramp_s=20, hold_s=15, intensity=0.8), threading.Event())
    assert phases(log) == ["start", "ramped", "stop", "clean"]
    levels = [c for c in actions.calls if c[0] == "level"]
    assert levels[0][2] < levels[-1][2] == 1.0
    assert actions.calls[-1] == ("stop", "lock")
    rows = [json.loads(x) for x in log.read_text().splitlines()]
    assert rows[0]["params"]["intensity"] == 0.8 and rows[0]["svc"] == "db1" and rows[0]["kind"] == "lock"


def test_failed_restore_marks_service_dirty(tmp_path):
    broker = FakeBroker(clean=False)
    actions = FakeActions(fail_stop=True)
    inj, log = make(tmp_path, actions, broker)
    inj.run(Event("cpu", 0, ramp_s=15, hold_s=15, intensity=1.0), threading.Event())
    assert "dirty" in phases(log) and inj.dirty
    inj.run(Event("query", 0, ramp_s=15, hold_s=15, intensity=1.0), threading.Event())
    assert phases(log)[-1] == "skipped" and inj.dirty
    assert ("cpus_reset", 1) in broker.calls
    broker.clean = True
    actions.fail_stop = False
    inj.run(Event("query", 0, ramp_s=15, hold_s=15, intensity=1.0), threading.Event())
    assert not inj.dirty and phases(log)[-1] == "clean"


def test_stop_event_ends_a_fault_early_and_still_cleans(tmp_path):
    actions = FakeActions()
    inj, log = make(tmp_path, actions)
    stop = threading.Event()
    stop.set()
    inj.run(Event("spike", 0, ramp_s=30, hold_s=30, intensity=1.0), stop)
    assert actions.calls[-1] == ("stop", "spike") and phases(log)[-1] == "clean"


def test_lock_ramp_survives_a_lock_wait_timeout():
    import pymysql

    from nvr.faults import SqlActions

    class Cur:
        def __init__(self, conn):
            self.conn = conn

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql, args=None):
            self.conn.sqls.append(sql)
            if "FOR UPDATE" in sql and self.conn.fail_once:
                self.conn.fail_once = False
                raise pymysql.err.OperationalError(1205, "Lock wait timeout exceeded")

    class Conn:
        def __init__(self):
            self.sqls, self.fail_once = [], True

        def cursor(self):
            return Cur(self)

        def rollback(self):
            self.sqls.append("ROLLBACK")

        def close(self):
            pass

    conn = Conn()
    acts = SqlActions("atc-db1", 1, lambda: conn, FakeBroker(), tables=2)
    acts.level("lock", 0.5)  # the first FOR UPDATE times out: no error, retried next second
    acts.level("lock", 1.0)
    acts.stop("lock")
    assert any("innodb_lock_wait_timeout = 30" in s for s in conn.sqls)
    assert conn.sqls[-1] == "ROLLBACK"
    assert acts._locked_rows == 0


def test_cpu_fault_starves_below_the_databases_own_use():
    # measured idle-load use is 0.04-0.10 cores, so the hold level must sit at 0.02-0.04
    from nvr.faults import SqlActions
    for intensity, final in ((1.0, 0.02), (0.5, 0.04)):
        broker = FakeBroker()
        a = SqlActions("h", 1, root_factory=None, broker=broker, tables=1)
        a.intensity = intensity
        a.level("cpu", 0.5)
        a.level("cpu", 1.0)
        values = [c[2] for c in broker.calls if c[0] == "cpus"]
        assert values[-1] == pytest.approx(final)
        assert 2.0 > values[0] > values[-1]  # a geometric ramp from 2 cores, not a jump


def test_query_fault_uses_up_to_32_threads():
    from nvr import faults
    assert faults.QUERY_MAX_THREADS == 32


def test_new_fault_is_skipped_while_the_host_is_busy(tmp_path):
    actions = FakeActions()
    inj, log = make(tmp_path, actions, load=lambda: 120.5)
    inj.run(Event("cpu", 0, ramp_s=20, hold_s=15, intensity=0.8), threading.Event())
    assert phases(log) == ["skipped_load"] and actions.calls == []
    row = json.loads(log.read_text().splitlines()[0])
    assert row["params"]["load_1m"] == 120.5


def test_host_load_reads_the_one_minute_average(tmp_path):
    from nvr.faults import host_load
    p = tmp_path / "loadavg"
    p.write_text("3.25 2.00 1.00 1/100 42\n")
    assert host_load(p) == 3.25
    assert host_load(tmp_path / "missing") == float("inf")  # fail closed: no new faults
