"""The host broker of lab/lab.sh, run with bash and a fake docker. Needs lab.sh, which the tool container does not see."""
import os
import subprocess
import textwrap
from pathlib import Path

import pytest

LAB_SH = Path(__file__).resolve().parent.parent / "lab" / "lab.sh"
pytestmark = pytest.mark.skipif(not LAB_SH.exists(), reason="lab/lab.sh is not visible here")

FAKE_DOCKER = textwrap.dedent("""\
    #!/usr/bin/env bash
    echo "docker $*" >> "$FAKE_LOG"
    case "$1" in
      logs) printf '%b' "${FAKE_LOGS:-}" ;;
      ps) [ -n "${FAKE_LABELLED:-}" ] && echo "id-of-$FAKE_LABELLED" ;;
      inspect) echo 4242 ;;
      top) printf 'PID ARGS\\n4242 %s\\n' "$FAKE_CMD" ;;
      exec)
        # the container has no kill binary: that form fails as it does for real
        if [ "$3" = kill ]; then echo 'exec: "kill": executable file not found in $PATH' >&2; exit 127; fi
        # the builtin form: the pid must arrive as the argument after the script, not inside it
        case "$5" in *kill*) [ "$5" = 'kill -TERM "$0"' ] || exit 3; echo "KILLED pid=$6" >> "$FAKE_LOG"; exit 0 ;; esac
        # the pid search: answers come one per call from FAKE_PIDS, the last one repeats
        n=$(cat "$FAKE_STATE" 2>/dev/null || echo 0); echo $((n + 1)) > "$FAKE_STATE"
        set -- $FAKE_PIDS
        [ "$n" -lt "$#" ] && shift "$n" || shift $(($# - 1))
        echo "${1:-}" | tr -d '-' ;;
    esac
""")


def broker(tmp_path, *words, labelled="atc-client", cmd="pmm-agent-entrypoint pmm-agent run", pids="100 200"):
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    docker = bindir / "docker"
    docker.write_text(FAKE_DOCKER)
    docker.chmod(0o755)
    work = tmp_path / "work" / "deeper"
    work.mkdir(parents=True, exist_ok=True)
    log = tmp_path / "docker.log"
    log.touch()
    env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}", "FAKE_LOG": str(log), "FAKE_CMD": cmd,
           "FAKE_LABELLED": labelled or "", "FAKE_PIDS": pids, "FAKE_STATE": str(tmp_path / "state"),
           "AGENT_WAIT_S": "3", "AGENT_POLL_S": "1"}
    script = f'source <(sed \'/^case "${{1:-}}" in/,$d\' "{LAB_SH}"); broker_handle {" ".join(words)}'
    done = subprocess.run(["bash", "-c", script], cwd=work, env=env, capture_output=True, text=True, timeout=30)
    return done, log.read_text().splitlines()


def never_touches_the_container(calls):
    return not any(c.split()[1:2] in (["restart"], ["stop"], ["kill"], ["rm"]) for c in calls)


def test_agent_restart_succeeds_when_a_new_pid_appears(tmp_path):
    done, calls = broker(tmp_path, "agent", "restart")
    assert done.returncode == 0 and done.stdout.strip() == "restarted"
    assert "KILLED pid=100" in calls and never_touches_the_container(calls)


def test_agent_restart_waits_for_the_new_pid(tmp_path):
    done, calls = broker(tmp_path, "agent", "restart", pids="100 100 -  200")
    assert done.returncode == 0 and done.stdout.strip() == "restarted"


def test_agent_restart_fails_when_no_new_pid_appears(tmp_path):
    done, calls = broker(tmp_path, "agent", "restart", pids="100")
    assert done.returncode != 0 and "restarted" not in done.stdout and never_touches_the_container(calls)


def test_agent_restart_fails_when_the_agent_is_gone_and_does_not_return(tmp_path):
    done, calls = broker(tmp_path, "agent", "restart", pids="100 -")
    assert done.returncode != 0 and "restarted" not in done.stdout


def test_agent_restart_fails_without_an_agent_process(tmp_path):
    done, calls = broker(tmp_path, "agent", "restart", pids="-")
    assert done.returncode != 0 and not any("KILLED" in c for c in calls)


def test_agent_restart_refuses_a_container_without_our_label(tmp_path):
    done, calls = broker(tmp_path, "agent", "restart", labelled="")
    assert done.returncode != 0 and not any("KILLED" in c for c in calls) and never_touches_the_container(calls)


def test_agent_restart_refuses_another_main_process(tmp_path):
    done, calls = broker(tmp_path, "agent", "restart", cmd="sleep infinity")
    assert done.returncode != 0 and not any("KILLED" in c for c in calls) and never_touches_the_container(calls)


def test_the_old_client_restart_request_is_gone(tmp_path):
    done, calls = broker(tmp_path, "client", "restart")
    assert done.returncode != 0 and never_touches_the_container(calls)


def test_agent_accepts_only_restart(tmp_path):
    done, calls = broker(tmp_path, "agent", "stop")
    assert done.returncode != 0 and not any("KILLED" in c for c in calls)


def test_the_broker_never_restarts_a_container():
    assert "docker restart" not in LAB_SH.read_text()


# --- loadp99 and the overhead command ---

def test_loadp99_is_the_median_of_the_reports_after_the_ramp(tmp_path, monkeypatch):
    lines = "".join(f"[ {i}s ] thds: 32 tps: 1.0 qps: 2 (r/w/o: 1/1/0) lat (ms,99%): {100 if i <= 10 else i} err/s: 0.00 reconn/s: 0.00\\n"
                    for i in range(1, 16))
    monkeypatch.setenv("FAKE_LOGS", lines)
    done, calls_ = broker(tmp_path, "loadp99", labelled="atc-load")
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "median=13 n=5"
    assert any(c.startswith("docker logs") for c in calls_)


def test_loadp99_fails_without_reports(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_LOGS", "")
    done, _ = broker(tmp_path, "loadp99", labelled="atc-load")
    assert done.returncode != 0


def test_overhead_runs_under_the_broker():
    assert "overhead() { with_broker overhead" in LAB_SH.read_text()
