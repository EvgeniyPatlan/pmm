"""The PostgreSQL commands of lab/lab.sh, run with bash and a fake docker. Needs lab.sh, which the tool container does not see."""
import os
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

LAB = Path(__file__).resolve().parent.parent / "lab"
LAB_SH = LAB / "lab.sh"
pytestmark = pytest.mark.skipif(not LAB_SH.exists(), reason="lab/lab.sh is not visible here")

PASSWORDS = {
    "PMM_PASS": "pmmsecret0001", "MYSQL_ROOT_PASS": "mysqlroot0002", "MYSQL_PMM_PASS": "mysqlpmm0003",
    "MYSQL_SBTEST_PASS": "sbtest0004", "PG_ROOT_PASS": "pgroot0005", "PG_PMM_PASS": "pgpmm0006",
    "PG_APP_PASS": "pgapp0007", "PG_REPL_PASS": "pgrepl0008",
}
MYSQL_ONLY = {k: v for k, v in PASSWORDS.items() if not k.startswith("PG_")}

# Containers started with --name are kept in a state file until removed, so `ps --filter name=` answers as Docker would.
FAKE_DOCKER = textwrap.dedent("""\
    #!/usr/bin/env bash
    all="$*"
    echo "docker ${all//$'\\n'/ }" >> "$FAKE_LOG"
    case "$1" in
      run)
        name=; prev=; detached=
        for a in "$@"; do [ "$prev" = --name ] && name=$a; [ "$a" = -d ] && detached=1; prev=$a; done
        [ -z "$name" ] || echo "$name" >> "$FAKE_STATE"
        [ -n "$detached" ] && echo "cid-$name" || printf '%s\\n' "${FAKE_RUN_OUT:-}" ;;
      ps)
        # FAKE_EXITED names containers that exist but are not running: only `ps -a` lists them.
        all_=; for a in "$@"; do case "$a" in -a|-aq) all_=1 ;; esac; done
        for a in "$@"; do case "$a" in name=^/*) n=${a#name=^/}; n=${n%\\$}
          [ -z "$all_" ] && [[ " ${FAKE_EXITED:-} " == *" $n "* ]] && continue
          grep -qx "$n" "$FAKE_STATE" && echo "id-$n" ;; esac; done ;;
      rm)
        for a in "$@"; do case "$a" in id-*) grep -vx "${a#id-}" "$FAKE_STATE" > "$FAKE_STATE.new"; mv "$FAKE_STATE.new" "$FAKE_STATE" ;; esac; done ;;
      exec)
        case "$*" in
          *pg_stat_wal_receiver*) echo streaming ;;
          *to_regclass*) echo t ;;
        esac ;;
      logs) echo "fault started" ;;
      inspect) case "$*" in *State.Running*) echo false ;; *) echo 4242 ;; esac ;;
      top) printf 'PID ARGS\\n4242 %s\\n' "${FAKE_MAIN:-postgres -c port=5432}" ;;
    esac
    exit 0
""")


def lab(tmp_path, *words, env_vars=PASSWORDS, running=("atc-net", "atc-client"), run_out="", exited=""):
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    for name, text in (("docker", FAKE_DOCKER), ("sleep", "#!/bin/sh\nexit 0\n")):
        (bindir / name).write_text(text)
        (bindir / name).chmod(0o755)
    work = tmp_path / "work"
    (work / "lab").mkdir(parents=True, exist_ok=True)
    shutil.copy(LAB_SH, work / "lab" / "lab.sh")
    if not (work / "lab" / "pg").exists():
        (work / "lab" / "pg").symlink_to(LAB / "pg")
    env_file = work / ".env"
    if not env_file.exists():
        env_file.write_text("".join(f"{k}={v}\n" for k, v in env_vars.items()))
    state = tmp_path / "state"
    if not state.exists():
        state.write_text("".join(f"{n}\n" for n in running))
    log = tmp_path / "docker.log"
    log.touch()
    env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}", "FAKE_LOG": str(log),
           "FAKE_STATE": str(state), "FAKE_RUN_OUT": run_out, "FAKE_EXITED": exited}
    done = subprocess.run(["bash", str(work / "lab" / "lab.sh"), *words], cwd=tmp_path, env=env,
                          capture_output=True, text=True, timeout=60)
    return done, log.read_text().splitlines()


def runs_named(calls, name):
    return [c for c in calls if c.startswith("docker run ") and f"--name {name} " in c]


def test_pg_up_runs_the_primary_in_the_lab_namespace(tmp_path):
    done, calls = lab(tmp_path, "pg", "up")
    assert done.returncode == 0, done.stderr
    [primary] = runs_named(calls, "atc-pg")
    assert "--network container:atc-net" in primary and "--label atc-lab" in primary
    assert "--cpus 2 --memory 2g" in primary
    for flag in ("shared_preload_libraries=pg_stat_statements", "compute_query_id=on", "max_connections=100"):
        assert flag in primary


def test_pg_up_runs_the_replica_on_5433_in_the_lab_namespace(tmp_path):
    done, calls = lab(tmp_path, "pg", "up")
    assert done.returncode == 0, done.stderr
    [replica] = runs_named(calls, "atc-pg-replica")
    assert "--network container:atc-net" in replica and "--label atc-lab" in replica
    assert "port=5433" in replica and "pg_basebackup" in replica


def test_pg_up_registers_both_services_with_pmm(tmp_path):
    done, calls = lab(tmp_path, "pg", "up")
    assert done.returncode == 0, done.stderr
    adds = [c for c in calls if "pmm-admin add postgresql" in c]
    assert any("lab-pg-1 5432" in c for c in adds), adds
    assert any("lab-pg-replica-1 5433" in c for c in adds), adds
    assert all("--username=pmm" in c and "--host=127.0.0.1" in c for c in adds)


def test_pg_up_needs_the_lab(tmp_path):
    done, calls = lab(tmp_path, "pg", "up", running=())
    assert done.returncode != 0 and not runs_named(calls, "atc-pg")


def test_pg_up_adds_missing_passwords_to_env(tmp_path):
    done, calls = lab(tmp_path, "pg", "up", env_vars=MYSQL_ONLY)
    assert done.returncode == 0, done.stderr
    lines = dict(line.split("=", 1) for line in (tmp_path / "work" / ".env").read_text().split())
    for var in ("PG_ROOT_PASS", "PG_PMM_PASS", "PG_APP_PASS", "PG_REPL_PASS"):
        assert len(lines[var]) >= 16
        assert not any(lines[var] in c for c in calls)
    assert {k: lines[k] for k in MYSQL_ONLY} == MYSQL_ONLY


@pytest.mark.parametrize("kind", ["lock", "conn", "plan", "idle_xact", "temp", "replica"])
def test_pg_fault_runs_one_fault_container(tmp_path, kind):
    done, calls = lab(tmp_path, "pg", "fault", kind, running=("atc-net", "atc-client", "atc-pg", "atc-pg-replica"))
    assert done.returncode == 0, done.stderr
    [fault] = runs_named(calls, "atc-pg-fault")
    assert "--network container:atc-net" in fault and "--label atc-lab" in fault
    assert f"fault.sh {kind}" in fault
    assert len([c for c in calls if c.startswith("docker run ")]) == 1


def test_pg_fault_idle_xact_runs_exactly_one_container(tmp_path):
    done, calls = lab(tmp_path, "pg", "fault", "idle_xact", running=("atc-net", "atc-client", "atc-pg"))
    assert done.returncode == 0, done.stderr
    assert len(runs_named(calls, "atc-pg-fault")) == 1


def test_pg_fault_that_dies_at_start_fails(tmp_path):
    done, calls = lab(tmp_path, "pg", "fault", "lock", running=("atc-net", "atc-pg"), exited="atc-pg-fault")
    assert done.returncode != 0 and "atc-pg-fault is not running" in done.stderr
    assert len(runs_named(calls, "atc-pg-fault")) == 1


def test_pg_load_that_dies_at_start_fails(tmp_path):
    results = tmp_path / "work" / "results"
    results.mkdir(parents=True)
    (results / "pg_max_rate.json").write_text('{"tps": 1000.0, "clients": 16}\n')
    done, calls = lab(tmp_path, "pg", "load", "30", running=("atc-net", "atc-pg"), exited="atc-pg-load")
    assert done.returncode != 0 and "atc-pg-load is not running" in done.stderr
    assert "tps" not in done.stdout


def test_final_repair_waits_longer_for_the_lock_than_the_fault(tmp_path):
    done, calls = lab(tmp_path, "pg", "fault", "none", running=("atc-net", "atc-pg"))
    assert done.returncode == 0, done.stderr
    [repair] = [c for c in calls if c.startswith("docker exec -i") and "-f -" in c]
    assert "lock_timeout=10s" in repair
    assert "-v lock_timeout=2s -f /lab-pg/repair.sql" in (LAB / "pg" / "fault.sh").read_text()


def test_pg_fault_replaces_a_running_fault(tmp_path):
    done, calls = lab(tmp_path, "pg", "fault", "temp", running=("atc-net", "atc-pg", "atc-pg-fault"))
    assert done.returncode == 0, done.stderr
    stop = next(i for i, c in enumerate(calls) if c.startswith("docker stop") and "id-atc-pg-fault" in c)
    run = next(i for i, c in enumerate(calls) if c.startswith("docker run "))
    assert stop < run


def test_pg_fault_none_stops_the_fault_and_repairs(tmp_path):
    done, calls = lab(tmp_path, "pg", "fault", "none", running=("atc-net", "atc-pg", "atc-pg-replica", "atc-pg-fault"))
    assert done.returncode == 0, done.stderr
    assert any(c.startswith("docker stop") and "id-atc-pg-fault" in c for c in calls)
    assert not [c for c in calls if c.startswith("docker run ")]
    assert any("pg_wal_replay_resume" in c for c in calls)
    assert any(c.startswith("docker exec -i") and "atc-pg " in c for c in calls)


@pytest.mark.parametrize("words", [["bogus"], ["lock", "x"], ["lock", "0"], []])
def test_pg_fault_bad_arguments_exit_2_with_usage(tmp_path, words):
    done, calls = lab(tmp_path, "pg", "fault", *words)
    assert done.returncode == 2
    assert done.stderr.startswith("usage: lab/lab.sh pg fault ")
    assert not [c for c in calls if c.startswith("docker run ")]


def test_pg_bad_subcommand_exits_2_with_usage(tmp_path):
    done, _ = lab(tmp_path, "pg", "bogus")
    assert done.returncode == 2 and done.stderr.startswith("usage: lab/lab.sh pg ")


def test_pg_max_writes_the_measured_rate(tmp_path):
    done, calls = lab(tmp_path, "pg", "max", running=("atc-net", "atc-pg"),
                      run_out="tps = 512.345678 (without initial connection time)")
    assert done.returncode == 0, done.stderr
    assert '"tps": 512.345678' in (tmp_path / "work" / "results" / "pg_max_rate.json").read_text()
    [bench] = [c for c in calls if c.startswith("docker run ")]
    assert "--entrypoint pgbench" in bench and "-T 60" in bench and "--label atc-lab" in bench


def test_pg_load_runs_pgbench_at_a_share_of_the_rate(tmp_path):
    results = tmp_path / "work" / "results"
    results.mkdir(parents=True)
    (results / "pg_max_rate.json").write_text('{"tps": 1000.0, "clients": 16}\n')
    done, calls = lab(tmp_path, "pg", "load", "30", running=("atc-net", "atc-pg"))
    assert done.returncode == 0, done.stderr
    [load] = runs_named(calls, "atc-pg-load")
    assert "--network container:atc-net" in load and "--label atc-lab" in load and "-R 300 " in load
    assert "300 tps" in done.stdout


def test_pg_load_stop_removes_only_the_load(tmp_path):
    done, calls = lab(tmp_path, "pg", "load", "stop", running=("atc-net", "atc-pg", "atc-pg-load"))
    assert done.returncode == 0, done.stderr
    removed = [c for c in calls if c.startswith("docker rm") or c.startswith("docker stop")]
    assert removed and all("id-atc-pg-load" in c for c in removed)


def test_no_docker_argument_carries_a_password(tmp_path):
    every = []
    for words, running, out in (
        (["pg", "up"], ("atc-net", "atc-client"), ""),
        (["pg", "max"], ("atc-net", "atc-pg"), "tps = 100.0 (without initial connection time)"),
        (["pg", "load", "30"], ("atc-net", "atc-pg"), ""),
        *[(["pg", "fault", k], ("atc-net", "atc-pg", "atc-pg-replica"), "")
          for k in ("lock", "conn", "plan", "idle_xact", "temp", "replica", "none")],
        (["pg", "load", "stop"], ("atc-net", "atc-pg", "atc-pg-load"), ""),
    ):
        (tmp_path / "state").unlink(missing_ok=True)
        done, calls = lab(tmp_path, *words, running=running, run_out=out)
        assert done.returncode == 0, (words, done.stderr)
        assert not any(p in done.stdout + done.stderr for p in PASSWORDS.values()), words
        every += calls
    assert len(every) > 20
    leaks = [c for c in every for p in PASSWORDS.values() if p in c]
    assert not leaks, leaks


def test_mysql_commands_do_not_touch_postgresql(tmp_path):
    done, calls = lab(tmp_path, "fault", "bogus")
    assert done.returncode == 1 and "usage: lab/lab.sh fault lock|conn|plan|none" in done.stderr
    assert not calls


# --- the broker words stage2 sends for PostgreSQL (lab/lab.sh stage2 --engine postgresql) ---

PG_LAB = ("atc-net", "atc-client", "atc-pg", "atc-pg-replica")


def broker(tmp_path, *words, running=PG_LAB, main=None, func="broker_handle"):
    """Runs one broker request (or another lab.sh function) with lab.sh sourced, as with_broker does."""
    (tmp_path / "state").unlink(missing_ok=True)
    lab(tmp_path, "pg", "bogus", running=running)          # builds the work dir, .env, fakes and state
    (tmp_path / "docker.log").write_text("")
    env = {**os.environ, "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}", "FAKE_LOG": str(tmp_path / "docker.log"),
           "FAKE_STATE": str(tmp_path / "state"), "FAKE_RUN_OUT": "", "FAKE_EXITED": ""}
    if main:
        env["FAKE_MAIN"] = main
    lab_sh = tmp_path / "work" / "lab" / "lab.sh"
    script = f'source <(sed \'/^case "${{1:-}}" in/,$d\' "{lab_sh}"); set -a; . ./.env; set +a; {func} {" ".join(words)}'
    done = subprocess.run(["bash", "-c", script], cwd=tmp_path / "work" / "lab", env=env,
                          capture_output=True, text=True, timeout=60)
    return done, (tmp_path / "docker.log").read_text().splitlines()


def changes(calls):
    return [c for c in calls if c.split()[1:2] in (["run"], ["rm"], ["stop"], ["kill"], ["start"], ["volume"])]


@pytest.mark.parametrize("kind", ["lock", "conn", "plan", "idle_xact", "temp", "replica"])
def test_broker_pg_fault_runs_the_fault(tmp_path, kind):
    done, calls = broker(tmp_path, "pg", "fault", kind)
    assert done.returncode == 0, done.stderr
    [fault] = runs_named(calls, "atc-pg-fault")
    assert f"fault.sh {kind} 0" in fault


def test_broker_pg_fault_passes_the_session_count(tmp_path):
    done, calls = broker(tmp_path, "pg", "fault", "conn", "88")
    assert done.returncode == 0, done.stderr
    [fault] = runs_named(calls, "atc-pg-fault")
    assert "fault.sh conn 88" in fault


def test_broker_pg_fault_none_stops_the_fault(tmp_path):
    done, calls = broker(tmp_path, "pg", "fault", "none", running=PG_LAB + ("atc-pg-fault",))
    assert done.returncode == 0 and "stopped" in done.stdout, done.stderr
    assert any(c.startswith("docker stop") and "id-atc-pg-fault" in c for c in calls)
    assert not runs_named(calls, "atc-pg-fault")


@pytest.mark.parametrize("words", [["pg"], ["pg", "up"], ["pg", "down"], ["pg", "max"], ["pg", "bogus"],
                                   ["pg", "fault", "bogus"], ["pg", "fault", "lock", "x"], ["pg", "fault", "lock", "201"],
                                   ["pg", "load", "x"], ["pg", "load"]])
def test_broker_refuses_other_pg_words(tmp_path, words):
    done, calls = broker(tmp_path, *words)
    assert done.returncode != 0
    assert not changes(calls), calls


def test_broker_pg_load_starts_and_stops_only_the_pg_load(tmp_path):
    results = tmp_path / "work" / "results"
    results.mkdir(parents=True)
    (results / "pg_max_rate.json").write_text('{"tps": 1000.0, "clients": 16}\n')
    done, calls = broker(tmp_path, "pg", "load", "20")
    assert done.returncode == 0, done.stderr
    [load] = runs_named(calls, "atc-pg-load")
    assert "-R 200 " in load
    done, calls = broker(tmp_path, "pg", "load", "stop", running=PG_LAB + ("atc-pg-load",))
    assert done.returncode == 0, done.stderr
    assert changes(calls) and all("id-atc-pg-load" in c for c in changes(calls))


def test_broker_pg_kill_kills_only_a_postgres_main_process(tmp_path):
    done, calls = broker(tmp_path, "pg", "kill")
    assert done.returncode == 0 and "killed" in done.stdout, done.stderr
    assert changes(calls) == ["docker kill -s KILL id-atc-pg"]
    done, calls = broker(tmp_path, "pg", "kill", main="sleep infinity")
    assert done.returncode != 0 and not changes(calls)
    done, calls = broker(tmp_path, "pg", "kill", running=("atc-net", "atc-client"))
    assert done.returncode != 0 and not changes(calls)


def test_broker_pg_start_starts_only_atc_pg(tmp_path):
    done, calls = broker(tmp_path, "pg", "start")
    assert done.returncode == 0 and "started" in done.stdout, done.stderr
    assert changes(calls) == ["docker start id-atc-pg"]


def serve_then_cleanup(tmp_path, *words, running):
    """with_broker's steps for one request file, then its EXIT cleanup, in one shell."""
    ctl = tmp_path / "work" / "results" / "scratch" / "ctl"
    ctl.mkdir(parents=True, exist_ok=True)
    req = ctl / "1-1.req"
    req.write_text(" ".join(words) + "\n")
    done, calls = broker(tmp_path, func=f"broker_serve {req}; quick_cleanup", running=running)
    return done, calls, (ctl / "1-1.res")


def test_broker_cleanup_after_a_pg_request_ends_the_pg_fault_and_load_and_starts_postgresql(tmp_path):
    done, calls, res = serve_then_cleanup(tmp_path, "pg", "start", running=PG_LAB + ("atc-pg-fault", "atc-pg-load"))
    assert done.returncode == 0, done.stderr
    assert res.read_text().startswith("ok started")
    after = calls[calls.index("docker start id-atc-pg") + 1:]
    assert any(c.startswith("docker stop") and "id-atc-pg-fault" in c for c in after)
    assert any(c.startswith("docker rm") and "id-atc-pg-load" in c for c in after)
    assert "docker start id-atc-pg" in after


def test_broker_cleanup_after_only_mysql_requests_leaves_postgresql_alone(tmp_path):
    done, calls, res = serve_then_cleanup(tmp_path, "atcdir", running=PG_LAB + ("atc-pg-fault", "atc-pg-load"))
    assert done.returncode == 0, done.stderr
    assert res.exists()
    assert not [c for c in changes(calls) if "atc-pg" in c], calls


def test_broker_cleanup_without_postgresql_touches_no_pg_container(tmp_path):
    done, calls = broker(tmp_path, func="PG_SERVED=1 quick_cleanup", running=("atc-net", "atc-client", "atc-mysql"))
    assert done.returncode == 0, done.stderr
    assert not [c for c in changes(calls) if "atc-pg" in c], calls


# --- lab/stage2-run.sh --engine ---

FAKE_LAB_SH = '#!/bin/bash\necho "$*" >> "$FAKE_LAB_LOG"\n'


def stage2_run(tmp_path, *args):
    work = tmp_path / "run"
    (work / "lab").mkdir(parents=True, exist_ok=True)
    shutil.copy(LAB / "stage2-run.sh", work / "lab" / "stage2-run.sh")
    (work / "lab" / "lab.sh").write_text(FAKE_LAB_SH)
    (work / "lab" / "lab.sh").chmod(0o755)
    log = tmp_path / "lab.log"
    log.write_text("")
    done = subprocess.run(["bash", str(work / "lab" / "stage2-run.sh"), *args], cwd=tmp_path,
                          env={**os.environ, "FAKE_LAB_LOG": str(log)}, capture_output=True, text=True, timeout=30)
    return done, log.read_text().splitlines()


def test_stage2_run_defaults_to_the_mysql_groups(tmp_path):
    done, calls = stage2_run(tmp_path)
    assert done.returncode == 0, done.stderr
    assert calls == [
        "client-image",
        "client --atc rules", "stage2 --engine mysql lock_capture up_unchanged guards_hold kill_tests",
        "client --atc shadow", "stage2 --engine mysql shadow_logs",
        "client --atc off", "stage2 --engine mysql off_is_off"]


def test_stage2_run_postgresql_registers_postgresql_after_each_client_switch(tmp_path):
    done, calls = stage2_run(tmp_path, "--engine", "postgresql")
    assert done.returncode == 0, done.stderr
    assert calls == [
        "client-image", "pg max",
        "client --atc rules", "pg up",
        "stage2 --engine postgresql lock_capture types_capture up_unchanged guards_hold kill_tests",
        "client --atc off", "pg up", "stage2 --engine postgresql off_is_off"]


def test_stage2_run_postgresql_keeps_a_measured_max_rate(tmp_path):
    (tmp_path / "run" / "results").mkdir(parents=True)
    (tmp_path / "run" / "results" / "pg_max_rate.json").write_text('{"tps": 1328.7}\n')
    done, calls = stage2_run(tmp_path, "--engine", "postgresql")
    assert done.returncode == 0, done.stderr
    assert "pg max" not in calls and calls[:2] == ["client-image", "client --atc rules"]


def test_stage2_run_mysql_does_not_measure_postgresql(tmp_path):
    done, calls = stage2_run(tmp_path)
    assert done.returncode == 0 and "pg max" not in calls


@pytest.mark.parametrize("args", [["--engine"], ["--engine", "oracle"], ["postgresql"]])
def test_stage2_run_refuses_an_unknown_engine(tmp_path, args):
    done, calls = stage2_run(tmp_path, *args)
    assert done.returncode == 2 and "usage: lab/stage2-run.sh" in done.stderr and not calls
