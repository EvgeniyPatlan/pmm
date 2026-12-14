"""Stage 2 lab scenarios (stage-2 plan, Task 13): the Go incident capture inside pmm-agent, judged from PMM.

The lab client runs atc-client:dev in one mode (`lab/lab.sh up --atc <mode>`); a scenario run under another mode
is inconclusive. Each scenario runs 3 times through scenarios.run_one (PMM health before and after, cleanup) and
passes only 3 of 3; inconclusive is never a pass. Judgments are pure functions of what was observed.

    lab/lab.sh tool python -m spike.stage2 [scenario...]   writes results/stage2/<scenario>.json
"""
import argparse
import faulthandler
import json
import signal
import sys
from pathlib import Path

from spike.common import PMM_LAG_S, health, result, wait_healthy
from spike.labenv import HostError

OUT_DIR = Path("/work/results/stage2")
RUNS = 3
ATC_DIR = "/usr/local/percona/pmm/data/atc"
CAPTURE_WITHIN_S = 15
CAPTURE_WAIT_S = 90
COOLDOWN_S = 900
BURSTS_PER_HOUR = 2
STORM_S = 60
STORM_GAP_S = 240
STORMS = 8
SHADOW_WINDOW_S = 600
RULES_NEAR_S = 5
KILL_SETTLE_S = 60
PMM_CONN_LIMIT = 10
FREE_FOR_BLOCK = 3
GUARD_RELEASE_S = 60          # the agent lowers a measured guard 30 s after the last bad reading (guard.go lowerAfter)
FRESH_SETTLE_S = 60
BURST_MAX_S = 300                                     # the agent's length guard (spec 7.7)
OFF_WINDOW_S = 90
# These need a burst from a storm; pmm-agent restarts before each run, outside run_one's measured window.
FRESH_BEFORE = {"lock_capture", "up_unchanged", "guards_hold", "shadow_logs"}
LIMITS_S = {"lock_capture": 600, "up_unchanged": 600, "shadow_logs": 1200,
            "guards_hold": STORMS * (STORM_S + STORM_GAP_S) + COOLDOWN_S + STORM_S + 900, "kill_tests": 4000}


# ---- reading PMM ----------------------------------------------------------------------

def _values(env, expr, at=None):
    out = []
    for r in env.query(expr, at):
        if "value" in r:
            out.append((r.get("metric", {}), float(r["value"][1])))
    return out


def _one(env, expr):
    vals = _values(env, expr)
    return vals[0][1] if vals else None


def current_mode(env):
    vals = _values(env, "max by (mode) (last_over_time(atc_mode[1m]))")
    return vals[0][0].get("mode", "off") if vals else "off"


def _need(env, name, mode):
    have = current_mode(env)
    if have != mode:
        return result(name, "inconclusive", reason=f"needs mode {mode}, the lab runs {have}; restart with lab/lab.sh up --atc {mode}")
    return None


def burst_vmagents(env):
    return sorted(pid for pid, (argv, *_r) in env.processes().items()
                  if argv and argv[0].endswith("/vmagent") and any(ATC_DIR in a for a in argv))


def _wait_incident(env, since, cause):
    deadline = env.now() + CAPTURE_WAIT_S
    while env.now() < deadline:
        starts = [(v, m.get("id")) for m, v in _values(env, "max by (id) (atc_incident_start_timestamp_seconds)") if v >= since - 1]
        if starts:
            start, inc_id = min(starts)
            # Only this incident's info: an earlier run's series stays in PMM's lookback for ~5 min.
            info = [m for m, _v in _values(env, f'atc_incident_info{{id="{inc_id}"}}')] if inc_id else []
            pick = info[0] if info else {}
            return {"start": start, "id": inc_id, "type": pick.get("type"), "cause": pick.get("cause")}
        env.sleep(2)
    return None


def _fresh(env):
    """Restart pmm-agent: its guards (15 min cooldown, 2 bursts an hour) live in memory, so the next storm may burst."""
    env.host("agent", "restart")
    env.sleep(FRESH_SETTLE_S)


def _storm(env, kind="lock", fresh=False):
    if fresh:
        _fresh(env)
    at = env.wall()                                    # lab.sh answers ~4 s after the storm began
    env.host("fault", kind, "200")
    return at


def _calm(env):
    env.host("fault", "none")


# ---- judgments ------------------------------------------------------------------------

def judge_capture(fault_at, incident, burst_seen, burst_series):
    ev = {"fault_at": fault_at, "incident": incident, "burst_seen": burst_seen, "burst_series": burst_series}
    if incident is None:
        return result("lock_capture", "fail", reason="no capture within 90 s of the lock storm", **ev)
    delay = incident["start"] - fault_at
    ev["capture_delay_s"] = round(delay, 1)
    if delay > CAPTURE_WITHIN_S:
        return result("lock_capture", "fail", reason=f"capture {delay:.0f} s after the storm, late (limit {CAPTURE_WITHIN_S} s)", **ev)
    if incident["type"] is None:
        return result("lock_capture", "inconclusive", reason="no atc_incident_info for the new incident's id", **ev)
    if burst_seen is None:
        return result("lock_capture", "inconclusive", reason="no atc_burst_active sample landed after the storm", **ev)
    if incident["type"] != "locks" or incident["cause"] != "lock_contention":
        return result("lock_capture", "fail", reason=f"type {incident['type']} cause {incident['cause']}, want locks/lock_contention", **ev)
    if not burst_seen:
        return result("lock_capture", "fail", reason="no burst ran for the capture", **ev)
    if not burst_series:
        return result("lock_capture", "fail", reason="no atc_burst_* series reached PMM", **ev)
    return result("lock_capture", "pass", **ev)


def judge_up(before, during, atc_up, health_ok, burst_seen):
    ev = {"up_series_before": before, "up_series_during": during, "atc_up_series": atc_up, "pmm_health_ok": health_ok}
    if not burst_seen:
        return result("up_unchanged", "inconclusive", reason="no burst ran, nothing to compare", **ev)
    if atc_up:
        return result("up_unchanged", "fail", reason="burst scrapes created up series", **ev)
    if before != during:
        return result("up_unchanged", "fail", reason="the number of up series changed during the burst", **ev)
    if not health_ok:
        return result("up_unchanged", "fail", reason="PMM's own scrapes were missed during the burst", **ev)
    return result("up_unchanged", "pass", **ev)


def judge_guards(starts, ends, storms, conn_blocked):
    ev = {"burst_starts": starts, "burst_ends": ends, "storms": storms, "connection_guard_blocked": conn_blocked}
    if not starts:
        return result("guards_hold", "inconclusive", reason="no burst started, the guards were not exercised", **ev)
    for i, s in enumerate(starts):
        in_hour = [x for x in starts if s <= x < s + 3600]
        if len(in_hour) > BURSTS_PER_HOUR:
            return result("guards_hold", "fail", reason=f"{len(in_hour)} bursts within an hour", **ev)
        if i and i - 1 < len(ends) and s - ends[i - 1] < COOLDOWN_S:
            return result("guards_hold", "fail", reason=f"cooldown {s - ends[i - 1]:.0f} s, below {COOLDOWN_S} s", **ev)
    if conn_blocked is None:
        return result("guards_hold", "inconclusive", reason="the connection guard could not be shown to block", **ev)
    if not conn_blocked:
        return result("guards_hold", "fail", reason=f"a burst started with {FREE_FOR_BLOCK} free connections", **ev)
    return result("guards_hold", "pass", **ev)


def judge_kill(target, burst_was_on, burst_ended, leftovers, pmm_healthy):
    ev = {"target": target, "burst_was_on": burst_was_on, "burst_ended": burst_ended, "leftover_vmagents": leftovers,
          "pmm_healthy_after": pmm_healthy}
    if not burst_was_on:
        return result(f"kill_{target}", "inconclusive", reason="no burst was running when the kill came", **ev)
    if burst_ended is None:
        return result(f"kill_{target}", "inconclusive", reason="no atc_burst_active sample landed after the kill", **ev)
    if not burst_ended:
        return result(f"kill_{target}", "fail", reason="the burst did not end", **ev)
    if len(leftovers) > 1:
        return result(f"kill_{target}", "fail", reason=f"{len(leftovers)} burst vmagents left", **ev)
    if not pmm_healthy:
        return result(f"kill_{target}", "fail", reason="PMM's scrapes did not recover", **ev)
    return result(f"kill_{target}", "pass", **ev)


def judge_shadow(classifier_series, burst_starts, rules_fired):
    ev = {"classifier_series": classifier_series, "burst_starts": burst_starts, "rules_fired": sum(1 for _t, v in rules_fired if v >= 1)}
    if not classifier_series:
        return result("shadow_logs", "fail", reason="no atc_policy_action{policy=classifier} series", **ev)
    for s in burst_starts:
        if not any(abs(s - t) <= RULES_NEAR_S and v >= 1 for t, v in rules_fired):
            return result("shadow_logs", "fail", reason=f"a burst at {s:.0f} with no rules firing near it", **ev)
    return result("shadow_logs", "pass", **ev)


def judge_off(atc_series, procs, data_dir_exists):
    ev = {"atc_series": atc_series, "burst_vmagents": procs, "data_dir_exists": data_dir_exists}
    if atc_series:
        return result("off_is_off", "fail", reason="atc_* series reach PMM in off mode", **ev)
    if procs:
        return result("off_is_off", "fail", reason="a burst vmagent runs in off mode", **ev)
    if data_dir_exists:
        return result("off_is_off", "fail", reason=f"{ATC_DIR} exists in off mode", **ev)
    if data_dir_exists is None:
        return result("off_is_off", "inconclusive", reason=f"could not check whether {ATC_DIR} exists", **ev)
    return result("off_is_off", "pass", **ev)


# ---- scenarios ------------------------------------------------------------------------

def _burst_state(env, since):
    """atc_burst_active over (since, wall - PMM_LAG_S]: 1 if any sample is 1, 0 if samples landed and all are 0,
    None if no sample landed there (a dead vmagent or a down server writes nothing; nothing is not 'ended')."""
    at = env.wall() - PMM_LAG_S
    window = int(at - since)
    if window < 1:
        return None
    vals = _values(env, f"max(max_over_time(atc_burst_active[{window}s]))", at)
    if not vals:
        return None
    return 1 if vals[0][1] >= 1 else 0


def _landed(env, since, expr_fmt):
    """One value of expr_fmt (with {w} for the window) over (since, wall - PMM_LAG_S]; None if nothing landed."""
    at = env.wall() - PMM_LAG_S
    window = int(at - since)
    if window < 1:
        return None
    vals = _values(env, expr_fmt.format(w=window), at)
    return vals[0][1] if vals else None


def lock_capture(env):
    skip = _need(env, "lock_capture", "rules")
    if skip:
        return skip
    fault_at = _storm(env)
    try:
        incident = _wait_incident(env, fault_at, "lock_contention")
        env.sleep(20 + PMM_LAG_S)                         # let the burst's first samples land in PMM
        burst = _burst_state(env, fault_at)
        n = int(_landed(env, fault_at, "count(last_over_time(atc_burst_mysql_global_status_threads_running[{w}s]))") or 0)
    finally:
        _calm(env)
    return judge_capture(fault_at, incident, burst, n)


def up_unchanged(env):
    skip = _need(env, "up_unchanged", "rules")
    if skip:
        return skip
    before = int(_one(env, "count(up)") or 0)
    start = _storm(env)
    try:
        env.sleep(90)
        during = int(_one(env, "count(up)") or 0)
        atc_up = int(_one(env, 'count(up{job=~"atc.*"})') or 0)
        burst = _burst_state(env, start)
    finally:
        _calm(env)
    ok = health(env, start, env.wall() - 30).get("ok", False)
    return judge_up(before, during, atc_up, ok, burst)


def _edges(env, start, end):
    from spike.pmmq import export
    starts, ends = [], []
    for _labels, ts, vals in export("atc_burst_active", start, end):
        prev = 0.0
        for t, v in zip(ts, vals):
            if v >= 1 > prev:
                starts.append(t / 1000)
            if prev >= 1 > v:
                ends.append(t / 1000)
            prev = v
    return sorted(starts), sorted(ends)


def guards_hold(env):
    skip = _need(env, "guards_hold", "rules")
    if skip:
        return skip
    blocked = _connection_guard_blocks(env)                # first: repeat() gave a fresh budget; no restart inside
    env.sleep(GUARD_RELEASE_S)
    start = env.wall()
    for _ in range(STORMS):
        _storm(env)
        env.sleep(STORM_S)
        _calm(env)
        env.sleep(STORM_GAP_S)
    starts, ends = _edges(env, start, env.wall())
    return judge_guards(starts, ends, STORMS, blocked)


def _connection_guard_blocks(env):
    """On the fresh budget repeat() gives (after the storms Rate or Cooldown block first and hide it): hold
    connections, storm, and require that the agent saw at most FREE_FOR_BLOCK free, no burst sample is 1, and the
    connection guard was the one active. None when any of that cannot be shown."""
    held = [env.connect_pmm() for _ in range(PMM_CONN_LIMIT - FREE_FOR_BLOCK - 1)]
    try:
        env.sleep(PMM_LAG_S + 15)
        held_at = env.wall() - PMM_LAG_S - 15
        free = _landed(env, held_at, "max(last_over_time(atc_connections[{w}s]))")   # latest: the window can still hold the pre-hold sample
        storm_at = _storm(env)
        env.sleep(STORM_S + PMM_LAG_S)
        burst = _burst_state(env, storm_at)
        guard = _landed(env, storm_at, 'max(max_over_time(atc_guard_active{{guard="connections"}}[{w}s]))')
    finally:
        _calm(env)
        for c in held:
            c.close()
    if burst == 1:
        return False
    if free is None or free > FREE_FOR_BLOCK or burst is None or not guard:
        return None
    return True


KILLS = {
    "pmm_agent": lambda env: env.host("agent", "restart"),
    "vmagent": lambda env: [env.kill(p, signal.SIGKILL) for p in burst_vmagents(env)],
    "mysql": lambda env: (env.host("mysql", "kill"), env.sleep(20), env.host("mysql", "start")),
    "server": lambda env: (env.host("server", "stop"), env.sleep(30), env.host("server", "start")),
}


def _burst_ends_by(env, deadline):
    """Bursts must end on time (spec: 'including after each kill test'): by their length limit, not at once.
    True on a landed sample of 0, False if still 1 at the deadline, None if no sample landed by then."""
    while True:
        state = _burst_state(env, env.wall() - PMM_LAG_S - 20)
        if state == 0:
            return True
        if env.wall() >= deadline:
            return None if state is None else False
        env.sleep(10)


def kill_tests(env):
    skip = _need(env, "kill_tests", "rules")
    if skip:
        return skip
    cases = []
    for target, kill in KILLS.items():
        storm_at = _storm(env, fresh=True)
        try:
            env.sleep(30 + PMM_LAG_S)
            was_on = bool(burst_vmagents(env)) and _burst_state(env, storm_at) == 1
            kill(env)
        finally:
            _calm(env)
        env.sleep(KILL_SETTLE_S)
        ended = _burst_ends_by(env, storm_at + BURST_MAX_S + 2 * PMM_LAG_S + KILL_SETTLE_S + 20)
        healthy, _detail, _w = wait_healthy(env, since=env.wall())
        cases.append(judge_kill(target, was_on, ended, burst_vmagents(env), healthy))
    words = [c["result"] for c in cases]
    word = "fail" if "fail" in words else "inconclusive" if "inconclusive" in words else "pass"
    return result("kill_tests", word, cases=cases)


def shadow_logs(env):
    skip = _need(env, "shadow_logs", "shadow")
    if skip:
        return skip
    from spike.pmmq import export
    start = env.wall()
    _storm(env)
    env.sleep(STORM_S)
    _calm(env)
    env.sleep(SHADOW_WINDOW_S - STORM_S)
    end = env.wall()
    n = int(_one(env, f'count(last_over_time(atc_policy_action{{policy="classifier"}}[{SHADOW_WINDOW_S}s]))') or 0)
    starts, _ends = _edges(env, start, end)
    rules = [(t / 1000, v) for _l, ts, vals in export('atc_policy_action{policy="rules"}', start, end) for t, v in zip(ts, vals)]
    return judge_shadow(n, starts, rules)


def off_is_off(env):
    skip = _need(env, "off_is_off", "off")
    if skip:
        return skip
    # Only samples written after this scenario began: PMM's lookback keeps the previous mode's series visible ~5 min.
    env.sleep(OFF_WINDOW_S + PMM_LAG_S)
    vals = _values(env, f'count(count_over_time({{__name__=~"atc_.*"}}[{OFF_WINDOW_S}s]))', env.wall() - PMM_LAG_S)
    n = int(vals[0][1]) if vals else 0
    return judge_off(n, burst_vmagents(env), _atc_dir_exists(env))


def _atc_dir_exists(env):
    """Asked on the host: the tool container may not read the client's filesystem. None when unknown."""
    try:
        answer = env.host("atcdir").strip()
    except HostError:
        return None
    return {"exists": True, "absent": False}.get(answer)


SCENARIOS = [lock_capture, up_unchanged, guards_hold, kill_tests, shadow_logs, off_is_off]


# ---- running --------------------------------------------------------------------------

def repeat(env, fn, path, runs=RUNS, run=None):
    """Runs fn `runs` times; pass only when every run passes, fail when any fails."""
    if run is None:
        from spike.scenarios import run_one
        run = run_one
    entries = []
    for _ in range(runs):
        if fn.__name__ in FRESH_BEFORE:
            _fresh(env)
        entries.append(run(env, fn, limit=LIMITS_S.get(fn.__name__)))
    words = [e["result"] for e in entries]
    word = "fail" if "fail" in words else "pass" if words == ["pass"] * runs else "inconclusive"
    doc = {"name": fn.__name__, "result": word, "runs": entries}
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(doc, indent=2, default=str) + "\n"
    for s in env.secrets():
        text = text.replace(s, "[secret]")
    Path(path).write_text(text)
    return doc


def main(argv=None):
    p = argparse.ArgumentParser(prog="python -m spike.stage2")
    p.add_argument("scenario", nargs="*")
    a = p.parse_args(argv)
    faulthandler.register(signal.SIGUSR1)              # `docker kill -s USR1 <tool container>` dumps every stack
    names = [f.__name__ for f in SCENARIOS]
    unknown = [s for s in a.scenario if s not in names]
    if unknown:
        p.error(f"unknown scenario {', '.join(unknown)}; known: {', '.join(names)}")
    from spike.labenv import Env
    env = Env()
    chosen = [f for f in SCENARIOS if not a.scenario or f.__name__ in a.scenario]
    bad = 0
    for fn in chosen:
        doc = repeat(env, fn, OUT_DIR / f"{fn.__name__}.json")
        print(f"{fn.__name__}: {doc['result']}", flush=True)
        bad += doc["result"] != "pass"
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
