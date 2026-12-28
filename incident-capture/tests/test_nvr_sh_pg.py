"""lab/nvr.sh in PostgreSQL mode (NVR_ENGINE=postgresql), run with bash and a fake docker that records its calls."""
import os
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
LAB = ROOT / "lab"
NVR_SH = LAB / "nvr.sh"
pytestmark = pytest.mark.skipif(not NVR_SH.exists(), reason="lab/nvr.sh is not visible here")
BASELINE = Path(__file__).resolve().parent / "data" / "nvr_sh_mysql_up_dev.calls"

ENV_FILE = {"MYSQL_ROOT_PASS": "mysqlroot0002", "MYSQL_OBS_PASS": "mysqlobs0003", "MYSQL_SBTEST_PASS": "sbtest0004",
            "PG_ROOT_PASS": "pgroot0005", "PG_APP_PASS": "pgapp0007", "PG_OBS_PASS": "pgobs0009"}
PG = {"NVR_ENGINE": "postgresql"}

FAKE_DOCKER = textwrap.dedent("""\
    #!/usr/bin/env bash
    all="$*"
    echo "docker ${all//$'\\n'/ }" >> "$FAKE_LOG"
    case "$1" in
      info) echo /tmp ;;
      run)
        name=; prev=; detached=
        for a in "$@"; do [ "$prev" = --name ] && name=$a; [ "$a" = -d ] && detached=1; prev=$a; done
        [ -z "$name" ] || echo "$name" >> "$FAKE_STATE"
        if [ -n "$detached" ]; then echo "cid-$name"; else printf '%s\\n' "${FAKE_RUN_OUT:-tps = 100.5 (without initial connection time)}"; fi ;;
      ps)
        for a in "$@"; do case "$a" in name=^/*) n=${a#name=^/}; n=${n%\\$}
          grep -qx "$n" "$FAKE_STATE" && echo "id-$n" ;; esac; done ;;
      rm)
        for a in "$@"; do case "$a" in id-*) grep -vx "${a#id-}" "$FAKE_STATE" > "$FAKE_STATE.new"; mv "$FAKE_STATE.new" "$FAKE_STATE" ;; esac; done ;;
      inspect) echo "${FAKE_NANO:-1000000000}" ;;
      exec) [ -z "${FAKE_EXEC_FAIL:-}" ] || exit 1
            case "$*" in *pgbench_accounts_pkey*) echo t ;; *atc-nvr-fault*) echo 0 ;; esac ;;
      network) exit 0 ;;
    esac
    exit 0
""")


def nvr(tmp_path, *words, env=None, state=(), load="1.0 1.0 1.0", env_file=ENV_FILE, extra_files=(), setup=None, max_rate=None):
    tmp_path.mkdir(parents=True, exist_ok=True)
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    for name, text in (("docker", FAKE_DOCKER), ("sleep", "#!/bin/sh\nexit 0\n"), ("df", "#!/bin/sh\necho Avail; echo 999999999999999\n")):
        (bindir / name).write_text(text)
        (bindir / name).chmod(0o755)
    work = tmp_path / "work"
    (work / "lab").mkdir(parents=True, exist_ok=True)
    shutil.copy(NVR_SH, work / "lab" / "nvr.sh")
    if not (work / "lab" / "pg").exists():
        (work / "lab" / "pg").symlink_to(LAB / "pg")
    (work / ".env").write_text("".join(f"{k}={v}\n" for k, v in env_file.items()))
    (work / "results").mkdir(exist_ok=True)
    results = tmp_path / "nvr-results"
    results.mkdir(exist_ok=True)
    for f in extra_files:
        (results / f).write_text("{}")
    if max_rate:
        (results / "max_rate-pg-dev.json").write_text(max_rate + "\n")
    if setup:
        (results / "setup-pg").write_text(setup + "\n")
        (results / "setup").write_text(setup + "\n")
    state_file = tmp_path / "state"
    state_file.write_text("".join(f"{n}\n" for n in state))
    log = tmp_path / "docker.log"
    log.touch()
    loadavg = tmp_path / "loadavg"
    loadavg.write_text(f"0.5 {load.split()[0]} 0.5 1/100 1\n")
    e = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}", "FAKE_LOG": str(log), "FAKE_STATE": str(state_file),
         "NVR_RESULTS": str(results), "NVR_LOADAVG": str(loadavg), "NVR_MIN_FREE_GB": "0", **(env or {})}
    done = subprocess.run(["bash", str(work / "lab" / "nvr.sh"), *words], cwd=work, env=e, capture_output=True, text=True, timeout=60)
    return done, log.read_text().splitlines(), results


def runs(calls):
    return [c for c in calls if c.startswith("docker run ")]


def name_of(call):
    words = call.split()
    return words[words.index("--name") + 1] if "--name" in words else None


def test_pg_up_names_and_labels(tmp_path):
    done, calls, _ = nvr(tmp_path, "up", "pg-dev", env=PG)
    assert done.returncode == 0, done.stderr
    named = [c for c in runs(calls) if name_of(c)]
    assert sorted(name_of(c) for c in named if name_of(c).startswith("atc-pgdb")) == ["atc-pgdb1", "atc-pgdb2", "atc-pgdb3"]
    for c in runs(calls):
        assert "--label atc-lab" in c, c
        assert name_of(c) is None or name_of(c) in {f"atc-pgdb{n}" for n in "123"} | {f"atc-pgb{n}" for n in "123"}, c
    for c in named:
        if name_of(c).startswith("atc-pgdb"):
            for flag in ("shared_preload_libraries=pg_stat_statements", "max_connections=100", "shared_buffers=256MB", "--network atc "):
                assert flag in c
    assert any("pgbench" in c and "-i" in c and "-s 20" in c for c in runs(calls))
    assert any("CREATE" not in c and "psql" in c and "atc-pgdb1" in c for c in calls if c.startswith("docker exec"))


def test_pg_never_touches_mysql_nvr(tmp_path):
    for i, words in enumerate((("up", "pg-dev"), ("max",), ("broker", "clean", "1"), ("broker", "cpus", "2", "0.5"),
                               ("broker", "load_stop", "3"))):
        done, calls, _ = nvr(tmp_path / f"w{i}", *words, env=PG, state=["atc-pgdb1", "atc-pgdb2", "atc-pgdb3"],
                             extra_files=("max_rate-pg-dev.json",), setup="pg-dev")
        assert calls
        for c in calls:
            for n in "123":
                assert f"atc-db{n}" not in c and f"atc-sb{n}" not in c, c


def test_pg_record_refuses_test_without_freeze(tmp_path):
    done, calls, _ = nvr(tmp_path, "record", "pg-test1", "1", env=PG)
    assert done.returncode != 0 and "freeze-pg2.json" in done.stderr
    assert not runs(calls)


def test_pg_record_test_needs_pg2_freeze_not_pg1(tmp_path):
    """Round PG-1 failed on dev (ruling S13): its freeze no longer opens pg-test1; round PG-2's does."""
    done, calls, _ = nvr(tmp_path, "record", "pg-test1", "1", env=PG, extra_files=("freeze-pg1.json",))
    assert done.returncode != 0 and "freeze-pg2.json" in done.stderr
    assert not runs(calls)


def test_pg_record_refuses_mysql_sets(tmp_path):
    done, calls, _ = nvr(tmp_path, "record", "dev", "1", env=PG)
    assert done.returncode != 0 and not runs(calls)


def test_pg_cpu_caps(tmp_path):
    done, calls, _ = nvr(tmp_path / "up", "up", "pg-dev", env=PG)
    assert done.returncode == 0, done.stderr
    caps = [c for c in runs(calls) if (name_of(c) or "").startswith("atc-pgdb")]
    assert len(caps) == 3 and all("--cpus 1 " in c for c in caps)
    state = ["atc-pgdb1", "atc-pgdb2", "atc-pgdb3"]
    done, calls, _ = nvr(tmp_path / "load", "broker", "load", "1", "50", env=PG, state=state, setup="pg-dev")
    assert done.returncode != 0 and "no max rate" in done.stderr  # no max_rate file yet
    done, calls, res = nvr(tmp_path / "ld3", "max", env=PG, state=state, setup="pg-dev")
    assert done.returncode == 0, done.stderr
    assert all("--cpus 1 " in c for c in runs(calls)) and len(runs(calls)) == 3
    assert (res / "max_rate-pg-dev.json").read_text().strip() == '{"1": 100.5, "2": 100.5, "3": 100.5}'


def test_pg_load_runs_a_capped_pgbench_at_the_rate(tmp_path):
    state = ["atc-pgdb1"]
    done, calls, _ = nvr(tmp_path, "broker", "load", "1", "25", env=PG, state=state, setup="pg-dev",
                         extra_files=("max_rate-pg-dev.json",), max_rate='{"1": 200.0, "2": 100.0, "3": 100.0}')
    assert done.returncode == 0, done.stderr
    [run] = [c for c in runs(calls) if name_of(c) == "atc-pgb1"]
    assert "--cpus 1 " in run and "--label atc-lab" in run and "--network atc " in run
    assert "-c 16 -j 4 -R 50 -P 1 -T 86400" in run and "PGDATABASE=app" in run and "PGUSER=app" in run
    assert "pgdb1 load 25 percent = 50 tps" in done.stdout


def test_pg_broker_cpu_range_and_reset(tmp_path):
    state = ["atc-pgdb1"]
    done, calls, _ = nvr(tmp_path / "a", "broker", "cpus", "1", "1.5", env=PG, state=state)
    assert done.returncode != 0 and "0.01..1" in done.stderr
    done, calls, _ = nvr(tmp_path / "b", "broker", "cpus", "1", "0.05", env=PG, state=state)
    assert done.returncode == 0 and any(c.startswith("docker update --cpus 0.05") for c in calls)
    done, calls, _ = nvr(tmp_path / "c", "broker", "cpus_reset", "1", env=PG, state=state)
    assert done.returncode == 0 and any(c.startswith("docker update --cpus 1 ") for c in calls)


def test_pg_clean_check(tmp_path):
    state = ["atc-pgdb1"]
    done, _, _ = nvr(tmp_path / "a", "broker", "clean", "1", env=PG, state=state)
    assert done.stdout.strip() == "clean", done.stdout + done.stderr
    # two CPUs (a MySQL-style value) is dirty
    bad = tmp_path / "b"
    done, _, _ = nvr(bad, "broker", "clean", "1", env={**PG, "FAKE_NANO": "2000000000"}, state=state)
    assert done.stdout.startswith("dirty cpus=2000000000"), done.stdout


def test_pg_passwords_not_in_argv(tmp_path):
    done, calls, _ = nvr(tmp_path, "up", "pg-dev", env=PG)
    assert done.returncode == 0, done.stderr
    for secret in ("pgobs0009", "pgapp0007", "pgroot0005"):
        assert not any(secret in c for c in calls), secret
    assert not any("pgobs0009" in done.stdout + done.stderr for _ in [0])


def test_pg_obs_pass_is_created_when_missing(tmp_path):
    env_file = {k: v for k, v in ENV_FILE.items() if k != "PG_OBS_PASS"}
    done, calls, _ = nvr(tmp_path, "up", "pg-dev", env=PG, env_file=env_file)
    assert done.returncode == 0, done.stderr
    text = (tmp_path / "work" / ".env").read_text()
    assert text.count("PG_OBS_PASS=") == 1


def test_mysql_mode_unchanged(tmp_path):
    done, calls, _ = nvr(tmp_path, "up", "dev")
    assert done.returncode == 0, done.stderr
    assert "\n".join(calls) + "\n" == BASELINE.read_text()


def test_pg_img_matches_lab_sh():
    import re
    pat = re.compile(r"^PG_IMG=(\S+)", re.M)
    assert pat.search(NVR_SH.read_text()).group(1) == pat.search((LAB / "lab.sh").read_text()).group(1)


def test_bad_engine_is_refused(tmp_path):
    done, _, _ = nvr(tmp_path, "status", env={"NVR_ENGINE": "oracle"})
    assert done.returncode != 0 and "NVR_ENGINE" in done.stderr


def test_pg_load_12_5_refuses_record_and_mysql_accepts_it(tmp_path):
    done, calls, _ = nvr(tmp_path / "pg", "record", "pg-dev", "1", env=PG, load="12.5", setup="pg-dev")
    assert done.returncode != 0 and "not below 12" in done.stderr and "12.5" in done.stderr
    assert not runs(calls)
    # just below the limit passes the load check; MySQL keeps its default of 80
    done, calls, _ = nvr(tmp_path / "pg2", "record", "pg-dev", "1", env=PG, load="11.9", setup="pg-dev")
    assert "not below" not in done.stderr
    done, calls, _ = nvr(tmp_path / "my", "record", "dev", "1", load="12.5", setup="dev")
    assert "not below" not in done.stderr and done.returncode == 0, done.stderr


def test_pg_set_ok_rejects_mysql_sets(tmp_path):
    for bad in ("dev", "test", "pg-test2", "pg-dev2"):
        done, calls, _ = nvr(tmp_path / bad, "up", bad, env=PG)
        assert done.returncode != 0 and "pg-dev or pg-test1" in done.stderr and not runs(calls), bad
        done, calls, _ = nvr(tmp_path / (bad + "r"), "record", bad, "1", env=PG, setup="pg-dev")
        assert done.returncode != 0 and not runs(calls), bad


def tool_run(calls):
    [run] = [c for c in runs(calls) if "atc-tool:dev" in c and "nvr.run" in c]
    return run


def test_tool_cpus_default_per_engine_and_override(tmp_path):
    done, calls, _ = nvr(tmp_path / "pg", "record", "pg-dev", "1", env=PG, setup="pg-dev")
    assert done.returncode == 0, done.stderr
    run = tool_run(calls)
    assert "--cpus 1 " in run and "-e PG_OBS_PASS -e PG_APP_PASS" in run and "MYSQL_" not in run
    done, calls, _ = nvr(tmp_path / "my", "record", "dev", "1", setup="dev")
    assert "--cpus 2 " in tool_run(calls)
    done, calls, _ = nvr(tmp_path / "ov", "record", "pg-dev", "1", env={**PG, "NVR_TOOL_CPUS": "0.5"}, setup="pg-dev")
    assert "--cpus 0.5 " in tool_run(calls)


def test_pg_record_passes_the_engine_to_the_tool(tmp_path):
    done, calls, _ = nvr(tmp_path / "pg", "record", "pg-dev", "0.5", "--trial", env=PG, setup="pg-dev")
    assert done.returncode == 0, done.stderr
    run = tool_run(calls)
    assert "nvr.run record pg-dev 0.5 --engine postgresql --out /work/results/nvr/pg-dev/" in run and run.endswith("--trial")
    done, calls, _ = nvr(tmp_path / "my", "record", "dev", "0.5", setup="dev")
    assert "--engine" not in tool_run(calls)


def test_pg_up_dies_when_a_service_never_gets_ready(tmp_path):
    done, calls, _ = nvr(tmp_path, "up", "pg-dev", env={**PG, "FAKE_EXEC_FAIL": "1", "NVR_PG_WAIT_FIRST": "2", "NVR_PG_WAIT_SETTLE": "2"})
    assert done.returncode != 0 and "atc-pgdb1 not ready" in done.stderr
    assert not any("pgbench" in c for c in calls)


def test_help_line_lists_the_pg_sets_for_up_and_record(tmp_path):
    done, _, _ = nvr(tmp_path, "nonsense")
    assert done.returncode != 0
    assert "up dev|pg-dev|pg-test1|" in done.stderr
    assert "record dev|test|test2|test3|test4|pg-dev|pg-test1 <hours>" in done.stderr
