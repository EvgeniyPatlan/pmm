"""Stage 1 overhead run (spec section 11): paired runs with and without the tool, at 30% and 70% load and in a lock storm.

One pair is a run without and a run with the tool, order alternating, with a settling pause between runs. "With" means the
sampler throughout and one `locks` burst from minute 3. Every finished run is saved at once and a repeated call resumes:
it redoes nothing that is saved, and a larger `pairs` only adds the missing ones. Judging the saved runs is `evaluate`.
Real I/O lives in labenv.Env; tests use a fake Env. Load and faults go through env.host (lab.sh).
"""
import json
import os
import re
import statistics
import sys
import time
from pathlib import Path

from spike.common import BURST_KIND, CLIENT_NODE, PMM_LAG_S, health, pump, wait_healthy
from spike.labenv import HostError
from spike.stats import MIN_PAIRS, paired_change, verdict_upper

OVERHEAD_JSON = Path("/work/results/overhead.json")            # round 1 (void for C3, design spec section 17)
OVERHEAD_V2_JSON = Path("/work/results/overhead-c3v2.json")
STABLE_JSON = Path("/work/results/stable_rate.json")
CONDITIONS = ("30", "70", "lock")
LOAD_PERCENT = {"30": 30, "70": 70, "lock": 70}      # lock storm: on top of 70% load, the busiest case
LIMITS = {"30": 0.02, "70": 0.02, "lock": 0.05}      # spec section 11: upper limit of the 95% interval of the median p99 change
LOCK_SESSIONS = 200
RUN_MINUTES = 10
SETTLE_S = 60
BURST_START_SHARE = 0.3                              # minute 3 of 10
BURST_MAX_S = 300
BURST_TAIL_S = 10
SQL_PMM_TOTAL = ("SELECT SUM(SUM_TIMER_WAIT) FROM performance_schema.events_statements_summary_by_user_by_event_name "
                 "WHERE USER = 'pmm'")


# Design spec section 17 (C3 redesign, fixed before any new run).
STABLE_MIN_RATE_SHARE = 0.98                         # the load kept up with the asked rate
STABLE_MAX_SPREAD = 3.0                              # p90 of the per-second p99 at most 3x its median
STABLE_MIN_SECONDS = 60
CALIBRATE_SHARES = (20, 30, 40, 50, 60, 70, 80, 90)  # percent of the closed-loop maximum, until the first unstable step
CALIBRATE_STEP_S = 180
QUIET_LOAD = 12.0                                    # 1-min and 5-min host load below this before every run and step
QUIET_POLL_S = 60
QUIET_TIMEOUT_S = 4 * 3600
WINDOW_SLACK_S = 120                                 # a run window this much longer than planned was interrupted (host sleep)


class OverheadError(RuntimeError):
    pass


def read_stats_text(text):
    m = re.fullmatch(r"median=([0-9.]+) p90=([0-9.]+) tps=([0-9.]+) n=(\d+)", str(text or "").strip())
    if not m:
        raise OverheadError(f"no load statistics from the load: {text!r}")
    return {"median": float(m.group(1)), "p90": float(m.group(2)), "tps": float(m.group(3)), "n": int(m.group(4))}


def read_stats(env):
    return read_stats_text(env.host("loadstats", timeout=60))


def stable(st, target_tps):
    """Section 17: the load kept up and its per-second p99 stayed steady over enough seconds."""
    return (st["n"] >= STABLE_MIN_SECONDS and st["tps"] >= STABLE_MIN_RATE_SHARE * target_tps
            and st["p90"] <= STABLE_MAX_SPREAD * st["median"])


def wait_quiet(env, timeout_s=QUIET_TIMEOUT_S, poll_s=QUIET_POLL_S):
    """Waits until the host's 1-min and 5-min load are below QUIET_LOAD; returns the load seen."""
    waited = 0.0
    while True:
        load = env.loadavg()
        if load[0] < QUIET_LOAD and load[1] < QUIET_LOAD:
            return load
        if waited >= timeout_s:
            raise OverheadError(f"host not quiet after {int(waited)} s (load {load}, needs below {QUIET_LOAD})")
        env.sleep(poll_s)
        waited += poll_s


def calibrate(env, closed_loop_tps, path=None, step_s=CALIBRATE_STEP_S, settle_s=SETTLE_S):
    """Finds the highest stable rate: steps up through CALIBRATE_SHARES of the closed-loop maximum, stops at the first unstable step."""
    path = Path(path or STABLE_JSON)
    steps, best = [], None
    for share in CALIBRATE_SHARES:
        target = round(closed_loop_tps * share / 100.0)
        _ensure_clean(env)
        load = wait_quiet(env)
        try:
            env.host("load_rate", str(int(target)), timeout=120)
            pump(env, step_s)
            st = read_stats(env)
        finally:
            problems = _stop_condition(env)
        ok = stable(st, target)
        steps.append({"share": share, "target_tps": float(target), "stats": st, "stable": ok, "host_load": load, "cleanup_failed": problems})
        env.sleep(settle_s)
        if not ok:
            break
        best = float(target)
    if best is None:
        raise OverheadError(f"no stable rate: the lowest step ({steps[0]['target_tps']} tps) was not stable")
    doc = {"stable_tps": best, "closed_loop_tps": closed_loop_tps, "measured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(env.wall())),
           "rule": {"min_rate_share": STABLE_MIN_RATE_SHARE, "max_spread": STABLE_MAX_SPREAD, "min_seconds": STABLE_MIN_SECONDS}, "steps": steps}
    _save(env, path, doc)
    return doc


def read_p99(env):
    """(median of sysbench's per-second p99 in ms, number of reports) from the load container."""
    text = env.host("loadp99", timeout=60)
    m = re.fullmatch(r"median=([0-9.]+) n=(\d+)", str(text).strip()) if text else None
    if not m or int(m.group(2)) == 0:
        raise OverheadError(f"no per-second p99 from the load: {text!r}")
    return float(m.group(1)), int(m.group(2))


def _pmm_total(env):
    try:
        return float(env.root(SQL_PMM_TOTAL)[0][0] or 0) / 1e12
    except Exception:                                  # noqa: BLE001 - the estimate is then missing; the run still counts
        return None


def _cpu(env, pid):
    try:
        return env.cpu_seconds(pid)
    except (OSError, TypeError):                       # a vanished or unknown process
        return None


def _delta(a, b):
    return None if a is None or b is None else b - a


def _drive(env, tool, seconds, burst_at, burst_s):
    """The run itself, with the tool when given. Returns measurements of the run."""
    out = {"burst_stops": [], "own_db_s": None, "estimated_db_s": None, "burst_min_free": None, "tool_cpu_s": None}
    if tool is None:
        pump(env, seconds)
        return out
    me, seen = os.getpid(), {}
    t_start, total_start, own_start = env.now(), _pmm_total(env), tool.own_db_seconds()
    cpu_me = _cpu(env, me)

    def each():
        seen["vmagent"] = _cpu(env, tool.pid) or seen.get("vmagent")
    pump(env, burst_at, tool, each)
    t0, total0, own0 = env.now(), _pmm_total(env), tool.own_db_seconds()
    tool.begin(BURST_KIND, burst_s)
    out["burst_stops"] += [reason for _, reason in pump(env, seconds - burst_at, tool, each)]
    tool.end()                                         # no-op when it already ended
    t1, total1, own1 = env.now(), _pmm_total(env), tool.own_db_seconds()
    out["own_db_s"], out["burst_min_free"] = own1 - own_start, tool.min_free
    if None not in (total_start, total0, total1) and t0 > t_start:
        rate = (total0 - total_start) / (t0 - t_start)
        out["estimated_db_s"] = (total1 - total0) - rate * (t1 - t0) - (own1 - own0)
    mine = _delta(cpu_me, _cpu(env, me))
    out["tool_cpu_s"] = None if mine is None else mine + (seen.get("vmagent") or 0.0)
    return out


def _target_tps(condition, stable_tps):
    return int(round(stable_tps * LOAD_PERCENT[condition] / 100.0))


def _start_condition(env, condition, stable_tps=None):
    if stable_tps is None:                             # round 1: percent of the closed-loop maximum
        ok = env.host("load", str(LOAD_PERCENT[condition]), timeout=120)
    else:
        ok = env.host("load_rate", str(_target_tps(condition, stable_tps)), timeout=120)
    if condition == "lock":
        env.host("fault", "lock", str(LOCK_SESSIONS), timeout=120)
    return ok


def _stop_condition(env):
    """Stops the fault and the load. Returns what failed: never swallowed, the caller records and prints it."""
    problems = []
    for words in (("fault", "none"), ("load_stop",)):
        try:
            env.host(*words, timeout=120)
        except Exception as exc:                       # noqa: BLE001 - returned, recorded in the run and printed
            problems.append(f"{words[0]}: {type(exc).__name__}: {exc}")
    return problems


def _ensure_clean(env):
    """Refuses to go on while a fault or load from an earlier run might still be there."""
    problems = _stop_condition(env)
    try:
        env.host("load_running", timeout=60)
        problems.append("the load is still running")
    except HostError:                                  # the broker answers an error when no load container exists
        pass
    if problems:
        raise OverheadError(f"the lab is not clean, not starting a run: {'; '.join(problems)}")


def run_once(env, condition, pair, arm, seconds, burst_at, burst_s, settle_s, stable_tps=None):
    """One run: wait until PMM is healthy, start the condition, drive, read p99, then PMM's own scrapes of the window."""
    _ensure_clean(env)
    if stable_tps is not None:
        wait_quiet(env)
    healthy, before, _ = wait_healthy(env)
    started, host_load = env.wall(), env.loadavg()
    cpu_pmm_pid = env.pmm_client_process("vmagent")
    cpu_pmm0 = _cpu(env, cpu_pmm_pid) if cpu_pmm_pid else None
    tool, cleanup = None, []
    try:
        _start_condition(env, condition, stable_tps)
        window_start = env.wall()
        if arm == "on":
            tool = env.new_tool(f"/tmp/atc-ovh-{pair}-{arm}", 18997)
        measured = _drive(env, tool, seconds, burst_at, burst_s)
        window_end = env.wall()
        p99, samples = read_p99(env)
        load_stats = read_stats(env) if stable_tps is not None else None
        cpu_pmm = _delta(cpu_pmm0, _cpu(env, cpu_pmm_pid) if cpu_pmm_pid else None)
    finally:
        if tool is not None:
            tool.close()
        cleanup = _stop_condition(env)
        if cleanup:
            print(f"overhead {condition} pair {pair} {arm}: cleanup failed: {'; '.join(cleanup)}", file=sys.stderr, flush=True)
    env.sleep(PMM_LAG_S)                               # remote write needs this long before PMM's data is complete
    detail = health(env, window_start, window_end)
    env.sleep(max(0.0, settle_s - PMM_LAG_S))
    return {"condition": condition, "pair": pair, "arm": arm, "started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started)),
            "run_s": seconds, "window_s": window_end - window_start, "healthy_before": healthy, "cleanup_failed": cleanup, "host_load": host_load, "p99_median_ms": p99, "p99_samples": samples,
            "missed": {j: v["missed"] for j, v in detail["jobs"].items() if v["node"] == CLIENT_NODE and v["missed"] is not None},
            "down": {j: v["down"] for j, v in detail["jobs"].items() if v["node"] == CLIENT_NODE},
            "pmm_vmagent_cpu_s": cpu_pmm, **measured, **_stability(condition, stable_tps, load_stats)}


def _stability(condition, stable_tps, load_stats):
    if stable_tps is None:
        return {}
    target = _target_tps(condition, stable_tps)
    return {"target_tps": target, "load_stats": load_stats, "stable": stable(load_stats, target)}


def arm_order(pair):
    return ("off", "on") if pair % 2 == 0 else ("on", "off")


def _load_doc(path):
    return json.loads(Path(path).read_text()) if Path(path).exists() else {"conditions": {}}


def _save(env, path, doc):
    from spike.scenarios import write_doc                # late: scenarios imports this module for its command line
    write_doc(env, path, doc)


def overhead(condition, pairs=10, env=None, path=None, minutes=RUN_MINUTES, settle_s=SETTLE_S, stable_path=None):
    """Runs the missing runs of `pairs` pairs for one condition, saving after each; returns evaluate() of everything saved.

    With `stable_path` (section 17) the load is a share of the calibrated stable rate and every run waits for a quiet host;
    without it, the round-1 method (share of the closed-loop maximum)."""
    if condition not in CONDITIONS:
        raise ValueError(f"unknown condition {condition!r}; known: {list(CONDITIONS)}")
    if env is None:
        from spike.labenv import Env
        env = Env()
    stable_tps = None
    if stable_path is not None:
        if not Path(stable_path).exists():
            raise OverheadError(f"no stable rate at {stable_path}: calibrate first")
        stable_tps = float(json.loads(Path(stable_path).read_text())["stable_tps"])
    path = Path(path or (OVERHEAD_V2_JSON if stable_tps is not None else OVERHEAD_JSON))
    seconds = int(minutes * 60)
    burst_at = int(seconds * BURST_START_SHARE)
    burst_s = max(1, min(BURST_MAX_S, seconds - burst_at - BURST_TAIL_S))
    doc = _load_doc(path)
    runs = doc["conditions"].setdefault(condition, {"runs": []})["runs"]
    for pair in range(pairs):
        for arm in arm_order(pair):
            if any(r["pair"] == pair and r["arm"] == arm for r in runs):
                continue
            runs.append(run_once(env, condition, pair, arm, seconds, burst_at, burst_s, settle_s, stable_tps))
            doc["conditions"][condition]["limit"] = LIMITS[condition]
            _save(env, path, doc)
            print(f"overhead {condition} pair {pair} {arm}: p99 {runs[-1]['p99_median_ms']} ms", flush=True)
    return evaluate(condition, runs)


# --- judging ---

def _pairs(runs):
    """{pair: (off, on)} for pairs with both arms that began healthy and a tool-off run that was not unstable; the pairs left out."""
    by = {}
    for r in runs:
        by.setdefault(r["pair"], {})[r["arm"]] = r
    whole = {p: (a["off"], a["on"]) for p, a in sorted(by.items()) if "off" in a and "on" in a}
    cut = set(_interrupted(runs))
    kept = {p: v for p, v in whole.items()
            if p not in cut and all(r["healthy_before"] and not r.get("cleanup_failed") for r in v) and v[0].get("stable", True)}
    return kept, sorted(set(whole) - set(kept))


def _interrupted(runs):
    """Pairs with a run whose wall-clock window outgrew its plan: the host slept, and PMM has no data for that time."""
    return sorted({r["pair"] for r in runs if r.get("window_s", 0) > r.get("run_s", 0) + WINDOW_SLACK_S})


def _void_unstable(runs):
    """Pairs whose tool-off run was marked unstable (section 17): void, not a fail and not a pass."""
    return sorted({r["pair"] for r in runs if r["arm"] == "off" and r.get("stable") is False})


def _extra_missed(off, on):
    return sum(max(0, n - off["missed"].get(job, 0)) for job, n in on["missed"].items())


def _extra_down(off, on):
    """Scrapes that ran and failed (up != 1) only with the tool."""
    return sum(max(0, n - off.get("down", {}).get(job, 0)) for job, n in on.get("down", {}).items())


def evaluate(condition, runs):
    """Verdict of one condition from its saved runs. Never pass without MIN_PAIRS measured pairs."""
    limit = LIMITS[condition]
    pairs, excluded = _pairs(runs)
    res = {"condition": condition, "limit": limit, "pairs_measured": len(pairs), "pairs_excluded": excluded,
           "pairs_void_unstable": _void_unstable(runs), "pairs_interrupted": _interrupted(runs),
           "result": "not run", "missed_result": "not run", "burst_result": "not run", "reason": "no pair finished"}
    if not pairs:
        return res
    offs, ons = [v[0] for v in pairs.values()], [v[1] for v in pairs.values()]
    extra_missed = sum(_extra_missed(a, b) for a, b in pairs.values())
    extra_down = sum(_extra_down(a, b) for a, b in pairs.values())
    extra = extra_missed + extra_down
    late = [p for p, (_, b) in pairs.items() if b["burst_stops"] != ["expired"]]
    res.update(extra_missed_scrapes=extra_missed, extra_down_scrapes=extra_down, bursts_not_on_time=late,
               missed_result="fail" if extra else "pass", burst_result="inconclusive" if late else "pass",
               median_p99_off_ms=statistics.median(r["p99_median_ms"] for r in offs),
               median_p99_on_ms=statistics.median(r["p99_median_ms"] for r in ons),
               tool_cpu_s_median=_median([r.get("tool_cpu_s") for r in ons]),
               pmm_vmagent_cpu_s_median={a: _median([r.get("pmm_vmagent_cpu_s") for r in rs]) for a, rs in (("off", offs), ("on", ons))},
               own_db_s_median=_median([r.get("own_db_s") for r in ons]),
               estimated_db_s_median=_median([r.get("estimated_db_s") for r in ons]))
    if len(pairs) >= MIN_PAIRS:
        est, low, high = paired_change([a["p99_median_ms"] for a, _ in pairs.values()], [b["p99_median_ms"] for _, b in pairs.values()])
        res.update(change=est, interval=[low, high])
        word = verdict_upper(low, high, limit)
    else:
        est = statistics.median((b["p99_median_ms"] - a["p99_median_ms"]) / a["p99_median_ms"] for a, b in pairs.values())
        res.update(change=est, interval=None)
        word = "inconclusive"
        res["reason"] = f"{len(pairs)} pairs; the 95% interval needs at least {MIN_PAIRS}, so the limit cannot be shown to hold"
    if extra:
        word, res["reason"] = "fail", f"{extra_missed} scrape(s) missed and {extra_down} failed only with the tool"
    elif late and word == "pass":
        word, res["reason"] = "inconclusive", f"bursts did not all end on time in pairs {late}"
    if word == "pass":
        res["reason"] = "interval upper end below the limit"
    elif word == "fail" and not extra:
        res["reason"] = "interval at or above the limit"
    elif word == "inconclusive" and len(pairs) >= MIN_PAIRS and res["reason"] == "no pair finished":
        res["reason"] = "the interval straddles the limit" + (f"; bursts did not all end on time in pairs {late}" if late else "")
    res["result"] = word
    return res


def _median(values):
    values = [v for v in values if v is not None]
    return statistics.median(values) if values else None


def run(env, conditions, pairs, minutes):
    """The command line: the named conditions (all when none), each to `pairs` pairs; prints each verdict."""
    unknown = [c for c in conditions if c not in CONDITIONS]
    if unknown:
        raise SystemExit(f"unknown conditions {unknown}; known: {list(CONDITIONS)}")
    for cond in conditions or CONDITIONS:
        print(cond, overhead(cond, pairs, env=env, minutes=minutes, stable_path=STABLE_JSON), flush=True)
    return 0
