"""Shared by the scenario modules: constants, PMM health checks, ticking helpers."""
import functools
import math
import signal

from spike.stats import missed_scrapes

MIB = 1024 * 1024
PMM_LAG_S = 30                         # remote write needs this long before PMM data is complete
HEALTH_WINDOW_S = 60
UP_SUFFIX_INTERVAL = {"_hr": 5, "_mr": 10, "_lr": 60}
CLIENT_NODE = "lab-client"
BURST_KIND = "locks"                   # 2 s interval (spec 7.6)


class ScenarioTimeout(BaseException):
    """Not an Exception, so no scenario can swallow its own time limit."""


class time_limit:
    """Raises ScenarioTimeout in the main thread after `seconds`."""

    def __init__(self, seconds):
        self.seconds = seconds

    def __enter__(self):
        def fire(signum, frame):
            raise ScenarioTimeout(f"exceeded the {self.seconds} s limit")
        self._old = signal.signal(signal.SIGALRM, fire)
        signal.setitimer(signal.ITIMER_REAL, self.seconds)

    def __exit__(self, *exc):
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, self._old)
        return False


def percentile(values, q):
    """Nearest-rank percentile."""
    ordered = sorted(values)
    return ordered[max(1, math.ceil(q / 100 * len(ordered))) - 1]


def result(name, verdict, **evidence):
    assert verdict in {"pass", "fail", "inconclusive"}, verdict
    return {"name": name, "result": verdict, "evidence": evidence}


def pump(env, seconds, tool=None, each=None):
    """Tick the tool once a second for `seconds`; returns [(wall time, burst stop reason)]."""
    events, end = [], env.now() + seconds
    while env.now() < end:
        start = env.now()
        if tool:
            reason = tool.tick()
            if reason:
                events.append((env.wall(), reason))
        if each:
            each()
        env.sleep(max(0.05, 1.0 - (env.now() - start)))
    return events


def health(env, start, end):
    """Missed and down scrapes per PMM job in [start, end], raw sample counts included.

    "ok" covers the lab client's own jobs (interval known from the job suffix): every job of PMM's scrape config
    is there, nothing missed, all values 1. An absent job is a failure, not a job without misses.
    """
    jobs, ok, client_jobs = {}, True, 0
    for labels, ts, values in env.export("up", start, end):
        job = labels.get("job", "?")
        rec = jobs.setdefault(job, {"node": labels.get("node_name"), "samples": 0, "missed": None, "down": 0})
        rec["samples"] += len(ts)
        rec["down"] += sum(1 for v in values if v != 1.0)
        suffix = next((s for s in UP_SUFFIX_INTERVAL if job.endswith(s)), None)
        if suffix:
            rec["missed"] = (rec["missed"] or 0) + missed_scrapes(ts, UP_SUFFIX_INTERVAL[suffix], start, end)
        if rec["node"] == CLIENT_NODE and suffix:
            client_jobs += 1
            if rec["missed"] or rec["down"]:
                ok = False
    for job in env.expected_jobs() - set(jobs):
        suffix = next((s for s in UP_SUFFIX_INTERVAL if job.endswith(s)), None)
        missed = missed_scrapes([], UP_SUFFIX_INTERVAL[suffix], start, end) if suffix else None
        jobs[job] = {"node": CLIENT_NODE, "samples": 0, "missed": missed, "down": 0}
        ok = False
    return {"ok": ok and client_jobs > 0, "start": start, "end": end, "jobs": jobs}


def wait_healthy(env, since=None, window=HEALTH_WINDOW_S, timeout=300):
    """Wait for a clean window of PMM client scrapes that starts at or after `since` (wall time).

    PMM data lags, so the window ends PMM_LAG_S ago. Without `since` the newest such window counts. Returns
    (ok, detail of the last window, seconds waited). Never judges a window that began before `since`: a window
    from before a fault would pass without showing that anything recovered.
    """
    began = env.wall()
    while True:
        end = env.wall() - PMM_LAG_S
        detail = None
        if since is None or end - window >= since:
            try:
                detail = health(env, end - window, end)
            except Exception as exc:                       # noqa: BLE001 - PMM may still be restarting
                detail = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            if detail["ok"]:
                return True, detail, env.wall() - began
        if env.wall() - began > timeout:
            return False, detail or {"ok": False, "error": "no complete window in time"}, env.wall() - began
        env.sleep(5)


def _short_health(detail):
    if "jobs" not in detail or "end" not in detail:
        return detail
    return {"ok": detail["ok"], "window_s": round(detail["end"] - detail["start"], 1),
            "jobs": {j: {k: v[k] for k in ("node", "samples", "missed", "down")} for j, v in detail["jobs"].items()}}


def observed_fails_win(fn):
    """Wraps scenario fn(env, found): once a fail is in `found`, no later error or timeout can take it back."""
    @functools.wraps(fn)
    def run(env):
        found = []
        try:
            return fn(env, found)
        except (Exception, ScenarioTimeout) as exc:        # noqa: BLE001 - recorded, or raised again
            if not found:
                raise
            return result(fn.__name__, "fail", reason="; ".join(found), error=f"{type(exc).__name__}: {exc}")
    return run


def soften(res, problems, always=False):
    """A pass with problems is inconclusive. `always` also lists the problems on other results.

    The rule everywhere: an observed fail always wins over any error, timeout or missing precondition.
    """
    if problems and res["result"] == "pass":
        res = {**res, "result": "inconclusive"}
    if problems and (always or res["result"] == "inconclusive"):
        res["evidence"]["reason"] = "; ".join([*filter(None, [res["evidence"].get("reason")]), *problems])
    return res


def load_start(env, percent):
    return _host_ok(env, "load", str(percent))


def load_alive(env):
    return _host_ok(env, "load_running")


def load_problems(env):
    ok, text = load_alive(env)
    return [] if ok else [f"load was not running at the end: {text}"]


def _host_ok(env, *words, timeout=60, pump=None):
    try:
        return True, env.host(*words, timeout=timeout, pump=pump)
    except Exception as exc:                               # noqa: BLE001 - reported to the caller
        return False, f"{type(exc).__name__}: {exc}"
