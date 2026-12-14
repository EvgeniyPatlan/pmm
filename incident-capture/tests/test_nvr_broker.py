"""lab/nvr.sh host side, run with bash and a fake docker. Needs lab/, which the tool container does not see."""
import os
import subprocess
import textwrap
from pathlib import Path

import pytest

NVR_SH = Path(__file__).resolve().parent.parent / "lab" / "nvr.sh"
pytestmark = pytest.mark.skipif(not NVR_SH.exists() and not (Path(__file__).resolve().parent.parent / "lab").exists(),
                                reason="lab/ is not visible here")

FAKE_DOCKER = textwrap.dedent("""\
    #!/usr/bin/env bash
    echo "docker $*" >> "$FAKE_LOG"
    case "$1" in
      ps)
        # answer only for a name filter that matches one of FAKE_LABELLED
        for n in $FAKE_LABELLED; do
          case "$*" in *"name=^/$n\\$"*) echo "id-of-$n" ;; *"name=^/atc-nvr-"*) case "$n" in atc-nvr-*) echo "id-of-$n" ;; esac ;; esac
        done ;;
      inspect) echo "${FAKE_NANOCPUS:-2000000000}" ;;
      info) echo "$FAKE_ROOT" ;;
    esac
""")


def run(tmp_path, *words, labelled="atc-db1 atc-db2 atc-db3", nanocpus="2000000000", min_free=None, extra_env=None):
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    docker = bindir / "docker"
    docker.write_text(FAKE_DOCKER)
    docker.chmod(0o755)
    log = tmp_path / "docker.log"
    log.touch()
    env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}", "FAKE_LOG": str(log),
           "FAKE_LABELLED": labelled, "FAKE_NANOCPUS": nanocpus, "FAKE_ROOT": str(tmp_path)}
    if min_free is not None:
        env["NVR_MIN_FREE_GB"] = str(min_free)
    env.update(extra_env or {})
    script = f'source <(sed \'/^case "${{1:-}}" in/,$d\' "{NVR_SH}"); {" ".join(words)}'
    done = subprocess.run(["bash", "-c", script], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30)
    return done, log.read_text().splitlines()


def test_cpus_rejects_out_of_range(tmp_path):
    for value in ("0", "0.005", "2.5", "x"):
        done, calls = run(tmp_path, "broker_handle", "cpus", "1", value)
        assert done.returncode != 0
        assert not any(" update " in f" {c} " for c in calls)


def test_cpus_accepts_starvation_level(tmp_path):
    done, calls = run(tmp_path, "broker_handle", "cpus", "1", "0.02")
    assert done.returncode == 0
    assert "docker update --cpus 0.02 id-of-atc-db1" in calls


def test_cpus_only_touches_labelled_atc_db(tmp_path):
    done, calls = run(tmp_path, "broker_handle", "cpus", "4", "0.2")
    assert done.returncode != 0 and not any("update" in c for c in calls)
    done, calls = run(tmp_path, "broker_handle", "cpus", "2", "0.2", labelled="atc-db1")
    assert done.returncode != 0 and not any("update" in c for c in calls)
    done, calls = run(tmp_path, "broker_handle", "cpus", "1", "0.2")
    assert done.returncode == 0
    assert "docker update --cpus 0.2 id-of-atc-db1" in calls


def test_cpus_reset_restores_two(tmp_path):
    done, calls = run(tmp_path, "broker_handle", "cpus_reset", "3")
    assert done.returncode == 0 and "docker update --cpus 2 id-of-atc-db3" in calls


def test_clean_reports_dirty_when_cpu_not_restored(tmp_path):
    done, _ = run(tmp_path, "broker_handle", "clean", "1", nanocpus="200000000")
    assert done.stdout.strip() != "clean"
    done, _ = run(tmp_path, "broker_handle", "clean", "1", labelled="atc-db1 atc-nvr-db1-helper")
    assert done.stdout.strip() != "clean"
    done, _ = run(tmp_path, "broker_handle", "clean", "1")
    assert done.returncode == 0 and done.stdout.strip() == "clean"


def test_down_removes_only_nvr_objects(tmp_path):
    done, calls = run(tmp_path, "down", labelled="atc-db1 atc-db2 atc-db3 atc-sb1 atc-server atc-client atc-mysql atc-net")
    assert done.returncode == 0
    removed = [c for c in calls if c.startswith("docker rm") or c.startswith("docker volume rm")]
    assert removed, calls
    for c in removed:
        assert not any(name in c for name in ("atc-server", "atc-client", "atc-mysql", "atc-net"))
    assert any("id-of-atc-db1" in c for c in removed) and any("id-of-atc-sb1" in c for c in removed)


def test_record_refuses_below_20_gb(tmp_path):
    done, calls = run(tmp_path, "record", "dev", "1", min_free=10**9)
    assert done.returncode != 0 and "free" in done.stderr
    assert not any(c.startswith("docker run") for c in calls)


def test_record_refuses_when_the_host_is_busy(tmp_path):
    avg = tmp_path / "loadavg"
    avg.write_text("91.10 85.50 70.00 3/900 12345\n")
    done, calls = run(tmp_path, "record", "dev", "1", min_free=0, extra_env={"NVR_LOADAVG": str(avg)})
    assert done.returncode != 0 and "load" in done.stderr
    assert not any(c.startswith("docker run") for c in calls)


def test_tool_container_is_cpu_limited_and_single_threaded(tmp_path):
    done, _ = run(tmp_path, 'echo "${LIMITS[@]}"; declare -f tool unit')
    limits, body = done.stdout.split("\n", 1)
    assert "--cpus 2" in limits and "OMP_NUM_THREADS=1" in limits and "OPENBLAS_NUM_THREADS=1" in limits
    assert body.count('"${LIMITS[@]}"') == 2  # both tool and unit containers


@pytest.mark.parametrize("name,setup", [("test2", "384M 6"), ("test3", "320M 8")])
def test_test_setups_differ_from_dev_and_each_other(tmp_path, name, setup):
    done, _ = run(tmp_path, "setup_of", name)
    assert done.stdout.strip() == setup


@pytest.mark.parametrize("name", ["test2", "test3"])
def test_record_of_a_test_set_refuses_before_the_freeze(tmp_path, name):
    avg = tmp_path / "loadavg"
    avg.write_text("1.00 1.00 1.00 1/100 1\n")
    done, calls = run(tmp_path, "record", name, "1", min_free=0, extra_env={"NVR_LOADAVG": str(avg)})
    assert done.returncode != 0 and "freeze" in done.stderr
    assert not any(c.startswith("docker run") for c in calls)
