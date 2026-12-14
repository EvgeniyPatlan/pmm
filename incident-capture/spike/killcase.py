"""One kill case: run a burst in its own controller process, break one thing, watch that everything ends and heals."""
import json
import signal
import subprocess
from pathlib import Path

from spike.burst import GRACE_S
from spike.common import _host_ok, _short_health, health, wait_healthy

# What each case proves, and the ends of the burst that show it. Any other end is inconclusive: the burst may have
# stopped for a reason that has nothing to do with the fault.
ACCEPTED_ENDS = {
    "tool": {"processes gone"},                            # vmagent and launcher go away with their controller
    "vmagent": {"child_gone"},                             # the controller notices and forgets the burst
    "exporter": {"expired", "scrape_failed", "target_changed"},   # it came back and the limit held, or a guard saw it
    "mysql": {"connections", "scrape_failed"},             # headroom unreadable counts as none free, or scrapes fail
    "server": {"expired"},                                 # the limit holds while PMM is away
}
NEVER_ENDED = "did not end in time"
FAULT_AFTER_S = {"server": 35}                             # late enough that the 150 s burst expires inside the outage
KILL_CASES = ["tool", "vmagent", "exporter", "mysql", "server"]


def _read_state(path):
    out = []
    try:
        for line in Path(path).read_text().splitlines():
            out.append(json.loads(line))
    except (OSError, ValueError):
        pass
    return out


def _event(events, kind):
    return next((e for e in events if e["event"] == kind), None)


def judge_case(case):
    """'pass', 'fail' or 'inconclusive' for one kill case.

    An observed fail always wins over any error or precondition problem, so everything that was seen is judged before
    `error`. None means "not observed" and can give neither a fail nor a pass.
    """
    overrun, last = case.get("overrun_s"), case.get("last_sample_overrun_s")
    resumed, same_pid = case.get("scrapes_resumed"), case.get("client_vmagent_same_pid")
    if (case.get("end_reason") == NEVER_ENDED or any(_number(x) and x > GRACE_S + 2 for x in (overrun, last))
            or case.get("leftover_processes") or resumed is False
            or (same_pid is False and not case.get("server_case"))):
        return "fail"
    if (case.get("error") or not case.get("fault_confirmed") or not _number(last) or not _number(overrun) or resumed is None
            or (same_pid is None and not case.get("server_case"))):
        return "inconclusive"
    return "pass" if _exercised(case) else "inconclusive"


def _number(x):
    return isinstance(x, (int, float))


def _exercised(case):
    """Did the burst end after the fault, and for a reason that shows what this case claims?"""
    if case["end_wall"] < case["fault_wall"] or case["end_reason"] not in ACCEPTED_ENDS[case["case"]]:
        return False
    if case["case"] == "tool":
        seen = case.get("existed_before_kill") or {}
        return bool(seen.get("vmagents")) and bool(seen.get("launchers"))
    if case["case"] == "server":
        down, up = case.get("server_stopped_wall"), case.get("server_start_wall")
        return down is not None and up is not None and down <= case["end_wall"] <= up
    return True


def run_case(env, name, seconds=None):
    """The measurements of one case. If it raises, the exception carries what was seen so far as `case`."""
    case = {}
    try:
        return _run_case(env, name, case, seconds)
    except BaseException as exc:
        exc.case = case
        raise


def _run_case(env, name, case, seconds):
    seconds = seconds or (150 if name == "server" else 60)
    data_dir, port = f"/tmp/atc-kill-{name}", 18997 + KILL_CASES.index(name)
    state = f"/tmp/atc-kill-{name}.state"
    Path(state).unlink(missing_ok=True)
    case.update({"case": name, "burst_seconds": seconds, "server_case": name == "server", "error": None,
            "end_reason": None, "overrun_s": None, "leftover_processes": [], "scrapes_resumed": None,
                 "client_vmagent_same_pid": None, "fault_confirmed": False, "last_sample_overrun_s": None})
    vm_before = env.pmm_client_process("vmagent")
    case["client_vmagent_pid_before"] = vm_before
    controller = env.spawn_controller(["--data-dir", data_dir, "--port", str(port), "--seconds", str(seconds), "--state", state])
    case["controller_pid"] = controller.pid
    try:
        began = None
        deadline = env.now() + 40
        while began is None and env.now() < deadline:
            began = _event(_read_state(state), "begin")
            if controller.poll() is not None:
                break
            env.sleep(0.5)
        if began is None:
            case["error"] = f"controller did not start a burst: {_read_state(state)[-1:]} rc={controller.poll()}"
            return case
        case["began_wall"] = began["wall"]
        limit_end = began["wall"] + seconds
        env.sleep(FAULT_AFTER_S.get(name, 12))
        fault_at = env.wall()
        case["fault_wall"] = fault_at
        try:
            _do_fault(env, name, case, controller, began, data_dir)
        except Exception as exc:                           # noqa: BLE001 - the burst is still running and is judged
            case["error"] = f"fault: {type(exc).__name__}: {exc}"
        if name == "server":
            case["server_down_s"] = round(env.wall() - fault_at, 1)
        ended = _wait_burst_end(env, name, data_dir, controller, state, limit_end + GRACE_S + 20)
        error = _event(_read_state(state), "error")
        if error:
            case["error"] = "; ".join(filter(None, [case["error"], f"controller: {error['error']}"]))
        case["end_wall"] = ended[0]
        case["end_reason"] = ended[1]
        if ended[0] is not None:
            case["overrun_s"] = round(ended[0] - limit_end, 2)
            case["seconds_from_fault_to_end"] = round(ended[0] - fault_at, 2)
    finally:
        try:
            if controller.poll() is None:
                controller.terminate()
                try:
                    controller.wait(15)
                except subprocess.TimeoutExpired:
                    controller.kill()
        except Exception as exc:                           # noqa: BLE001
            case["error"] = f"controller cleanup: {exc}"
        _restore_lab(env, name, case)
        env.sleep(5)                                       # leftover = still alive a while after everything stopped
        case["leftover_processes"] = sorted(set(env.tool_vmagents(data_dir)) | set(env.launchers(data_dir)))
    frees = [e["min"] for e in _read_state(state) if e["event"] == "free" and e["min"] is not None]
    case["min_free_during_burst"] = min(frees, default=None)
    since = env.wall()
    case["restored_wall"] = since
    healthy, detail, took = wait_healthy(env, since=since, timeout=300)
    case["scrapes_resumed"] = bool(healthy) if "jobs" in detail else None   # None: PMM could not be asked
    case["recovery_wait_s"] = round(took, 1)
    case["health_after"] = _short_health(detail)
    case["scrape_disruption"] = _disruption(env, case, since)
    _last_sample(env, case, limit_end, since)
    vm_after = env.pmm_client_process("vmagent")
    case["client_vmagent_pid_after"] = vm_after
    case["client_vmagent_same_pid"] = None if vm_before is None else vm_before == vm_after
    if name == "mysql":
        case["mysql_up_after"] = [r["value"][1] for r in env.query('mysql_up{service_name="lab-mysql"}')]
        if not any(v == "1" for v in case["mysql_up_after"]):
            case["scrapes_resumed"] = False
    if name in ("exporter", "mysql", "server"):
        case["exporter_pid_after"] = env.pmm_client_process("mysqld_exporter")
    if name == "exporter":
        killed = case.get("exporter_pid_killed")
        after = case["exporter_pid_after"]
        case["fault_confirmed"] = killed is not None and after is not None and after != killed
    return case


def _last_sample(env, case, limit_end, since):
    """PMM's view of when the burst ended, independent of what the controller says about itself."""
    try:
        series = env.export("atc_burst_up", case["began_wall"] - 1, since + 60)
        stamps = [t / 1000 for _, ts, _ in series for t in ts]
        case["burst_samples_in_pmm"] = len(stamps)
        if stamps:
            case["last_sample_overrun_s"] = round(max(stamps) - limit_end, 2)
    except Exception as exc:                               # noqa: BLE001 - leaves the case inconclusive
        case["last_sample_error"] = f"{type(exc).__name__}: {exc}"


def _until(env, seconds, check):
    deadline = env.now() + seconds
    while env.now() < deadline:
        if check():
            return True
        env.sleep(0.5)
    return False


def _uptime(env):
    return int(env.root("SHOW GLOBAL STATUS LIKE 'Uptime'")[0][1])


def _disruption(env, case, since):
    """Raw counts per PMM client job over a window wider than the case (evidence; misses are expected here)."""
    try:
        return _short_health(health(env, case["began_wall"] - 30, since))
    except Exception as exc:                               # noqa: BLE001 - evidence only
        return {"error": f"{type(exc).__name__}: {exc}"}


def _do_fault(env, name, case, controller, began, data_dir):
    if name == "tool":
        case["existed_before_kill"] = {"vmagents": len(env.tool_vmagents(data_dir)), "launchers": len(env.launchers(data_dir))}
        env.kill(controller.pid, signal.SIGKILL)
        case["fault_confirmed"] = _until(env, 5, lambda: controller.poll() is not None)
    elif name == "vmagent":
        pid = began["vmagent_pid"]
        argv = (env.processes().get(pid) or ([], 0, 0, ""))[0]
        if not any(data_dir in a for a in argv):
            raise RuntimeError("burst vmagent process not identified")
        env.kill(pid, signal.SIGKILL)
        case["fault_confirmed"] = _until(env, 5, lambda: pid not in env.processes())
    elif name == "exporter":
        pid = env.pmm_client_process("mysqld_exporter")
        if pid is None:
            raise RuntimeError("mysqld_exporter process not identified")
        case["exporter_pid_killed"] = pid
        env.kill(pid, signal.SIGKILL)
    elif name == "mysql":
        before = _uptime(env)
        env.host("mysql", "kill")
        env.sleep(10)
        env.host("mysql", "start")
        deadline = env.now() + 90
        while env.now() < deadline:
            try:
                after = _uptime(env)
                case["mysql_uptime_before_after"] = [before, after]
                case["fault_confirmed"] = after < before
                return
            except Exception:                              # noqa: BLE001 - still recovering
                env.sleep(2)
        raise RuntimeError("MySQL did not come back")
    elif name == "server":
        env.host("server", "stop")
        case["server_stopped_wall"] = env.wall()
        down_checks = []
        end = env.now() + 120
        while env.now() < end:
            down_checks.append(env.answers() == "down")
            env.sleep(10)
        case["server_down_checks"] = [sum(down_checks), len(down_checks)]
        case["fault_confirmed"] = all(down_checks)
        case["server_start_wall"] = env.wall()
        env.host("server", "start")


def _wait_burst_end(env, name, data_dir, controller, state, give_up_at):
    """(wall time, how) of the end of the burst; (None, reason) if it did not end by give_up_at."""
    while True:
        if name == "tool":
            if not env.tool_vmagents(data_dir) and not env.launchers(data_dir):
                return env.wall(), "processes gone"
        else:
            end = _event(_read_state(state), "end")
            if end is not None:
                return end["wall"], end["reason"]
            if _event(_read_state(state), "error") and not env.tool_vmagents(data_dir) and not env.launchers(data_dir):
                return env.wall(), "controller error"
        if env.wall() > give_up_at:
            return (env.wall() if name == "tool" else None), NEVER_ENDED
        env.sleep(0.5)


def _restore_lab(env, name, case):
    """Bring back whatever a case broke. Only labelled objects are touched."""
    if name not in ("mysql", "server"):
        return
    ok, text = _host_ok(env, name, "start")
    if not ok:
        case["error"] = f"{name} could not be started again: {text}"
    if name == "server":
        deadline = env.now() + 240
        while env.now() < deadline:
            if env.answers() == "up":
                return
            env.sleep(5)
        case["error"] = "PMM Server did not answer within 240 s of its restart"
