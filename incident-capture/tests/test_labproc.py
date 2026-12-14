"""The pieces around the scenarios: request files to the host, the burst controller, the fault sessions."""
import argparse
import json
import signal
import threading
import time

import pytest

from spike import labenv, labproc


def answer(directory, text, seen):
    def run():
        for _ in range(100):
            for req in directory.glob("*.req"):
                seen.append(req.read_text().strip())
                tmp = req.with_suffix(".out")
                tmp.write_text(text)
                req.unlink()
                tmp.rename(req.with_suffix(".res"))
                return
            time.sleep(0.02)
    threading.Thread(target=run, daemon=True).start()


def test_broker_sends_words_and_returns_the_answer(tmp_path):
    seen, pumped = [], []
    answer(tmp_path, "ok load 70 percent\n", seen)
    assert labenv.HostBroker(tmp_path)("load", 70, pump=lambda: pumped.append(1)) == "load 70 percent"
    assert seen == ["load 70"] and not list(tmp_path.glob("*.res"))


def test_broker_error_answer_raises(tmp_path):
    answer(tmp_path, "err refused\n", [])
    with pytest.raises(labenv.HostError, match="refused"):
        labenv.HostBroker(tmp_path)("mysql", "kill")


def test_broker_timeout_raises(tmp_path):
    with pytest.raises(labenv.HostError, match="did not answer"):
        labenv.HostBroker(tmp_path)("context", timeout=0.1)


def test_broker_without_a_helper_raises(tmp_path):
    with pytest.raises(labenv.HostError, match="no host helper"):
        labenv.HostBroker(tmp_path / "none")("context")


def test_proc_memory_has_the_high_water_mark():
    import os
    mem = labenv.proc_memory(os.getpid())
    assert mem["VmHWM"] >= mem["VmRSS"] > 0 and {"RssAnon", "RssFile"} <= set(mem)


def test_processes_lists_this_one():
    import os
    argv, ppid, uid, _ = labenv.Env().processes()[os.getpid()]
    assert argv and ppid >= 0 and uid == os.getuid()


def test_no_pmm_process_is_identified_outside_the_lab():
    assert labenv.Env().pmm_client_process("vmagent") is None


class Tool:
    pid = 4000

    def __init__(self, reasons, frees):
        self.reasons, self.frees, self.min_free, self.closed = reasons, frees, None, False

    def begin(self, kind, seconds):
        self.min_free = self.frees.pop(0)

    def tick(self):
        if self.frees:
            self.min_free = min(self.min_free, self.frees.pop(0))
        reason = self.reasons.pop(0)
        if isinstance(reason, Exception):
            raise reason
        if not self.reasons:
            signal.raise_signal(signal.SIGTERM)
        return reason

    def close(self):
        self.closed = True


def run_controller(monkeypatch, tmp_path, tool):
    monkeypatch.setattr(labproc, "Env", lambda: argparse.Namespace(new_tool=lambda *a: tool))
    old = signal.getsignal(signal.SIGTERM)
    state = tmp_path / "state"
    try:
        labproc.controller(argparse.Namespace(data_dir="/d", port=1, seconds=5, state=str(state)))
    finally:
        signal.signal(signal.SIGTERM, old)
        run_controller.events = [json.loads(line) for line in state.read_text().splitlines()]
    return run_controller.events


def test_controller_reports_begin_lowest_free_and_the_first_end(monkeypatch, tmp_path):
    monkeypatch.setattr(labproc.time, "sleep", lambda s: None)
    tool = Tool([None, "expired", "child_gone"], [8, 6, 7])
    events = run_controller(monkeypatch, tmp_path, tool)
    assert [e["event"] for e in events] == ["begin", "free", "end", "closed"]
    assert events[0]["vmagent_pid"] == 4000 and events[1]["min"] == 6 and events[2]["reason"] == "expired"
    assert tool.closed


def test_controller_reports_an_error_and_closes(monkeypatch, tmp_path):
    tool = Tool([RuntimeError("cannot watch")], [8])
    with pytest.raises(RuntimeError):
        run_controller(monkeypatch, tmp_path, tool)
    assert run_controller.events[-1]["event"] == "error" and tool.closed


class Cursor:
    def __init__(self, db):
        self.db = db

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, *a):
        self.db.sql.append(sql)
        self.last = sql

    def fetchone(self):
        return ("x", str(self.db.maxc if "max_connections" in self.last else self.db.used))


class Db:
    def __init__(self, maxc, used):
        self.maxc, self.used, self.sql, self.opened = maxc, used, [], 0

    def connect(self, **kw):
        assert kw["user"] == "sbtest"
        self.opened += 1
        return argparse.Namespace(cursor=lambda: Cursor(self), commit=lambda: None)


class Done(Exception):
    pass


def run_fault(monkeypatch, db, kind, count):
    import pymysql

    def stop(_):
        raise Done
    monkeypatch.setenv("MYSQL_SBTEST_PASS", "x")
    monkeypatch.setattr(pymysql, "connect", db.connect)
    monkeypatch.setattr(labproc.time, "sleep", stop)
    old = signal.getsignal(signal.SIGTERM)
    try:
        with pytest.raises((Done, SystemExit)):
            labproc.fault_sessions(kind, count)
    finally:
        signal.signal(signal.SIGTERM, old)


def test_fault_conn_stays_below_the_limit(monkeypatch, capsys):
    db = Db(151, 3)
    run_fault(monkeypatch, db, "conn", 200)
    assert db.opened == 1 + 128 and "using=128" in capsys.readouterr().out


def test_fault_lock_never_raises_a_global_limit(monkeypatch, capsys):
    db = Db(151, 140)
    run_fault(monkeypatch, db, "conn", 5)
    assert db.opened == 1                                  # nothing safe to open
    db = Db(151, 120)
    run_fault(monkeypatch, db, "lock", 200)
    assert "using=11" in capsys.readouterr().out
    assert not any("GLOBAL" in s and "SET" in s for s in db.sql) and any("FOR UPDATE" in s for s in db.sql)


@pytest.mark.parametrize("exc,state", [(ConnectionRefusedError(), "down"), (OSError(113, "no route"), "down"),
                                       (__import__("socket").gaierror(-2, "unknown"), "down"), (TimeoutError(), "slow"),
                                       (None, "up"), ("query", "slow")])
def test_answers_tells_a_failed_connection_from_a_slow_reply(monkeypatch, exc, state):
    monkeypatch.setenv("PMM_URL", "https://atc-server:8443")

    class Sock:
        def close(self):
            pass

    def connect(addr, timeout):
        assert addr == ("atc-server", 8443) and timeout <= 2
        if isinstance(exc, Exception):
            raise exc
        return Sock()

    def query(expr, at=None):
        if exc is not None:
            raise labenv.pmmq.PmmError("cannot reach PMM for query: TimeoutError")
        return []
    monkeypatch.setattr("socket.create_connection", connect)
    monkeypatch.setattr(labenv.pmmq, "query", query)
    assert labenv.Env().answers() == state and labenv.pmmq.TIMEOUT_S == 60


def test_env_code_version_covers_the_spike_and_what_the_host_reports(monkeypatch):
    env = labenv.Env()
    env.host = lambda *w, **k: "lab123 sha256:image"
    first = env.code_version()
    env.host = lambda *w, **k: "lab456 sha256:image"
    assert first != env.code_version()
    env.host = lambda *w, **k: "lab123 sha256:image"
    assert first == env.code_version()


def test_plan_statement_is_an_unindexed_scan_cycling_the_ten_tables():
    stmts = [labproc.plan_statement(i) for i in range(12)]
    assert stmts[0] == "SELECT COUNT(*) FROM sbtest.sbtest1 WHERE pad LIKE '%zz9%'"
    assert [s.split()[3] for s in stmts] == [f"sbtest.sbtest{k}" for k in [*range(1, 11), 1, 2]]


class LoopConn:
    def __init__(self, stop_after, fail_at=()):
        self.sql, self.commits, self.stop_after, self.fail_at = [], 0, stop_after, fail_at
        self.stop = threading.Event()

    def cursor(self):
        conn = self

        class Cur(Cursor):
            def __init__(self):
                pass

            def execute(self, sql, *a):
                conn.sql.append(sql)
                if len(conn.sql) in conn.fail_at:
                    raise RuntimeError("killed")
                if len(conn.sql) >= conn.stop_after:
                    conn.stop.set()

            def fetchone(self):
                return (0,)
        return Cur()

    def commit(self):
        self.commits += 1


def test_plan_loop_scans_until_stopped_and_ends_each_read_view():
    conn = LoopConn(stop_after=4)
    labproc.plan_loop(lambda: conn, 9, conn.stop)
    assert [s.split()[3] for s in conn.sql] == ["sbtest.sbtest10", "sbtest.sbtest1", "sbtest.sbtest2", "sbtest.sbtest3"]
    assert conn.commits == 4                               # no read view stays open under the write load


def test_plan_loop_reconnects_after_a_failed_scan():
    conns = [LoopConn(stop_after=99, fail_at=(1,)), None]
    conns[1] = LoopConn(stop_after=2)
    conns[1].stop = conns[0].stop = threading.Event()
    made = iter(conns)
    labproc.plan_loop(lambda: next(made), 0, conns[0].stop)
    assert len(conns[0].sql) == 1 and len(conns[1].sql) == 2


def test_fault_plan_opens_capped_sessions(monkeypatch, capsys):
    db = Db(151, 3)
    run_fault(monkeypatch, db, "plan", 8)
    assert "using=8" in capsys.readouterr().out and db.opened == 1 + 8
    db = Db(151, 125)
    run_fault(monkeypatch, db, "plan", 8)
    assert "using=6" in capsys.readouterr().out


def test_fault_cli_accepts_plan(monkeypatch):
    from spike import scenarios
    seen = []
    monkeypatch.setattr(scenarios, "fault_sessions", lambda kind, n: seen.append((kind, n)) or 0)
    scenarios.main(["fault", "plan", "8"])
    assert seen == [("plan", 8)]
