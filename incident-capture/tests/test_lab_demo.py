"""lab/demo.sh, run with bash against a stub lab.sh (DEMO_LAB) and an instant sleep. Needs lab/, which the tool
container does not see."""
import os
import shutil
import signal
import subprocess
import textwrap
import time
from pathlib import Path

import pytest

DEMO_SH = Path(__file__).resolve().parent.parent / "lab" / "demo.sh"
pytestmark = pytest.mark.skipif(not DEMO_SH.exists(), reason="lab/demo.sh is not visible here")

# Records each call; FAKE_FAIL names one call (words joined by spaces) that fails.
FAKE_LAB = textwrap.dedent("""\
    #!/usr/bin/env bash
    echo "$*" >> "$FAKE_CALLS"
    [ "$*" = "${FAKE_FAIL:-}" ] && { echo "fake failure"; exit 1; }
    echo "ok $*"
""")
QUICK = {"DEMO_WARM_S": "0", "DEMO_FAULT_S": "1", "DEMO_SPACING_S": "2", "DEMO_TAIL_S": "0", "DEMO_INHIBIT": "0"}


def setup(tmp_path, instant_sleep=True):
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    if instant_sleep:
        (bindir / "sleep").write_text("#!/bin/sh\nexit 0\n")
        (bindir / "sleep").chmod(0o755)
    fake = tmp_path / "fake-lab.sh"
    fake.write_text(FAKE_LAB)
    fake.chmod(0o755)
    work = tmp_path / "work"
    (work / "lab").mkdir(parents=True, exist_ok=True)
    shutil.copy(DEMO_SH, work / "lab" / "demo.sh")
    calls = tmp_path / "calls"
    calls.touch()
    env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}", "DEMO_LAB": str(fake), "FAKE_CALLS": str(calls)}
    for k in [k for k in env if k.startswith("DEMO_") and k != "DEMO_LAB"]:
        del env[k]
    return work, env, calls


def demo(tmp_path, *order, **extra):
    work, env, calls = setup(tmp_path)
    env.update(QUICK)
    env.update(extra)
    done = subprocess.run(["bash", str(work / "lab" / "demo.sh"), *order], cwd=tmp_path, env=env,
                          capture_output=True, text=True, timeout=60)
    logs = sorted((work / "results" / "demo").glob("demo-*.log")) if (work / "results" / "demo").exists() else []
    log = logs[-1].read_text() if logs else ""
    return done, calls.read_text().splitlines(), log


def events(log):
    """Log lines without their timestamp and without the "| ..." lab output."""
    out = [line.split(" ", 1)[1] for line in log.splitlines() if " " in line]
    return [e for e in out if not e.startswith("|")]


def test_default_order_is_the_mysql_demo_and_touches_no_postgresql(tmp_path):
    done, calls, log = demo(tmp_path)
    assert done.returncode == 0, done.stderr
    assert calls == ["load 16", "fault lock", "fault none", "fault plan", "fault none", "fault conn", "fault none",
                     "load stop"]
    ev = events(log)
    assert ev[0] == "demo start order=lock,plan,conn load=16 warm_s=0 fault_s=1 spacing_s=2 tail_s=0"
    assert ev[1] == "note: the agent allows 2 bursts an hour; fault 3 starts 4 s after fault 1 and may get no burst"
    assert ev[2:] == ["load start 16", "fault start lock", "fault stop lock", "fault start plan", "fault stop plan",
                      "fault start conn", "fault stop conn", "load stop", "demo end"]


def test_mixed_order_runs_postgresql_faults_through_lab_pg(tmp_path):
    done, calls, log = demo(tmp_path, "lock", "pg:lock", "pg:temp", DEMO_PG_LOAD="12")
    assert done.returncode == 0, done.stderr
    assert calls == ["load 16", "pg load 12", "fault lock", "fault none", "pg fault lock", "pg fault none",
                     "pg fault temp", "pg fault none", "load stop", "pg load stop"]
    ev = events(log)
    assert ev[0].endswith("tail_s=0 pg_load=12") and "order=lock,pg:lock,pg:temp" in ev[0]
    assert not any(e.startswith("note:") for e in ev)
    assert ev[1:] == ["load start 16", "pg load start 12", "fault start lock", "fault stop lock", "fault start pg:lock",
                      "fault stop pg:lock", "fault start pg:temp", "fault stop pg:temp", "load stop", "pg load stop",
                      "demo end"]


def test_postgresql_only_order_starts_no_mysql_load(tmp_path):
    done, calls, _log = demo(tmp_path, DEMO_ORDER="pg:plan")
    assert done.returncode == 0, done.stderr
    assert calls == ["pg load 10", "pg fault plan", "pg fault none", "pg load stop"]


def test_the_burst_note_counts_faults_per_engine(tmp_path):
    _done, _calls, log = demo(tmp_path, "pg:lock", "lock", "pg:temp", "pg:plan")
    notes = [e for e in events(log) if e.startswith("note:")]
    assert notes == ["note: the agent allows 2 bursts an hour; PostgreSQL fault 3 starts 6 s after PostgreSQL fault 1 "
                     "and may get no burst"]


@pytest.mark.parametrize("bad", ["pg:none", "pg:", "pg:lock2", "temp", "mysql:lock"])
def test_unknown_faults_are_refused_before_anything_runs(tmp_path, bad):
    done, calls, log = demo(tmp_path, "lock", bad)
    assert done.returncode == 2 and "unknown fault" in done.stderr
    assert calls == [] and log == ""


def test_bad_pg_load_is_refused(tmp_path):
    done, calls, _log = demo(tmp_path, "pg:lock", DEMO_PG_LOAD="ten")
    assert done.returncode == 2 and "DEMO_PG_LOAD" in done.stderr and calls == []


def test_a_failed_postgresql_fault_is_stopped_and_the_demo_goes_on(tmp_path):
    done, calls, log = demo(tmp_path, "pg:temp", "pg:lock", FAKE_FAIL="pg fault temp")
    assert done.returncode == 0, done.stderr
    assert calls == ["pg load 10", "pg fault temp", "pg fault none", "pg fault lock", "pg fault none", "pg load stop"]
    assert "fault failed pg:temp" in events(log)


def test_a_failed_pg_load_ends_the_demo_and_stops_both_loads(tmp_path):
    done, calls, log = demo(tmp_path, "lock", "pg:lock", FAKE_FAIL="pg load 10")
    assert done.returncode == 1
    assert calls == ["load 16", "pg load 10", "load stop", "pg load stop"]
    assert "pg load failed" in events(log)


def test_term_during_a_postgresql_fault_stops_it_and_the_loads(tmp_path):
    work, env, calls = setup(tmp_path, instant_sleep=False)
    env.update(QUICK, DEMO_FAULT_S="30", DEMO_SPACING_S="60")
    p = subprocess.Popen(["bash", str(work / "lab" / "demo.sh"), "lock", "pg:conn"], cwd=tmp_path, env=env,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        deadline = time.time() + 20
        while "fault lock" not in calls.read_text() and time.time() < deadline:
            time.sleep(0.1)
        time.sleep(0.3)
        p.send_signal(signal.SIGTERM)
        p.wait(timeout=20)
    finally:
        if p.poll() is None:
            p.kill()
    assert p.returncode == 130
    assert calls.read_text().splitlines() == ["load 16", "pg load 10", "fault lock", "fault none", "load stop",
                                              "pg load stop"]


def test_max_load_delays_the_fault_until_the_host_is_calm(tmp_path):
    work, env, calls = setup(tmp_path)
    loadavg = tmp_path / "loadavg"
    loadavg.write_text("20.0 14.5 9.0 1/1 1\n")
    # The first pause (the load wait) makes the host calm.
    (tmp_path / "bin" / "sleep").write_text(f"#!/bin/sh\necho '1.0 3.0 9.0 1/1 1' > {loadavg}\nexit 0\n")
    env.update(QUICK, DEMO_MAX_LOAD="12", DEMO_LOADAVG=str(loadavg))
    done = subprocess.run(["bash", str(work / "lab" / "demo.sh"), "pg:temp"], cwd=tmp_path, env=env,
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    log = next((work / "results" / "demo").glob("demo-*.log")).read_text()
    ev = events(log)
    assert ev[1] == "waiting: 5-minute load 14.5 is not below 12"
    assert ev.count("waiting: 5-minute load 14.5 is not below 12") == 1
    assert calls.read_text().splitlines() == ["pg load 10", "pg fault temp", "pg fault none", "pg load stop"]


def test_bad_max_load_is_refused(tmp_path):
    done, calls, _log = demo(tmp_path, "lock", DEMO_MAX_LOAD="high")
    assert done.returncode == 2 and "DEMO_MAX_LOAD" in done.stderr and calls == []
