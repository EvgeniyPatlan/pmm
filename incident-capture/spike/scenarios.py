"""Stage 1 quick scenarios: short real experiments against the running lab (spec section 11).

Each scenario returns {"name", "result", "evidence"} with result "pass", "fail" or "inconclusive".
run_one() adds timing, host context, a check of PMM's own scrapes around the scenario and cleanup.
A scenario that cannot run, times out or raises reports "inconclusive" with the reason; it never passes.
Real I/O lives in labenv.Env; tests use a fake Env. Docker-driven steps go through env.host (lab.sh).
"""
import argparse
import hashlib
import itertools
import json
import logging
import os
import random
import re
import signal
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

from spike import overhead
from spike.burst import GRACE_S
from spike.common import (BURST_KIND, CLIENT_NODE, HEALTH_WINDOW_S, PMM_LAG_S, ScenarioTimeout, _host_ok, _short_health, health,  # noqa: F401
                          load_problems, load_start, observed_fails_win, percentile, pump, result, soften, time_limit, wait_healthy)
from spike.killcase import ACCEPTED_ENDS, KILL_CASES, judge_case, run_case
from spike.labenv import Env, HostError, code_version  # noqa: F401
from spike.labproc import controller, fault_sessions
from spike.memcase import judge_rss, memory, memory_pmm_outage  # noqa: F401

QUICK_JSON = Path("/work/results/quick.json")
RETEST_DIR = Path("/work/results")
RETEST_RUNS = 3
RETEST_ORDER = ["memory", "memory_pmm_outage", "kill_tests"]
LOCK_P95_LIMIT_MS = 200.0
LOCK_SAMPLES = 60
LOCK_WANTED = 200
LOCK_MIN_WAITING = 50
HEADROOM_SECONDS, HEADROOM_ATTEMPTS, HEADROOM_SPAN_S = 600, 100, 300
DB_TIME_PAIRS, DB_TIME_TOLERANCE = 5, 0.25
RENAMED_BURST_S = 120
DISRUPTS_PMM = {"kill_tests", "db_time_estimate", "memory_pmm_outage"}   # they break PMM scrapes on purpose

log = logging.getLogger(__name__)
PMM_TOTAL_SQL = ("SELECT SUM(SUM_TIMER_WAIT) FROM performance_schema.events_statements_summary_by_user_by_event_name "
                 "WHERE USER = 'pmm'")


def up_counts(env):
    out = {}
    for key in ("node_name", "service_name"):
        out[key] = {r["metric"].get(key, ""): float(r["value"][1]) for r in env.query(f"count by ({key})(up)")}
    return out


def all_jobs(env):
    return {r["metric"].get("job", "") for r in env.query('count by (job)({__name__!=""})')}


@observed_fails_win
def renamed_series(env, found):
    name = "renamed_series"
    started = env.wall()
    before, jobs_before = up_counts(env), all_jobs(env)
    tool = env.new_tool("/tmp/atc-renamed", 18991)
    try:
        tool.begin(BURST_KIND, RENAMED_BURST_S)
        stops = pump(env, RENAMED_BURST_S / 2, tool)
        during, jobs_during = up_counts(env), all_jobs(env)
        if during != before:
            found.append("up counts changed during the burst")
        stops += pump(env, RENAMED_BURST_S / 2 + 5, tool)
    finally:
        tool.end()
        tool.close()
    env.sleep(PMM_LAG_S + 15)
    after = up_counts(env)
    series = env.export('{job=~"atc_.*"}', started - 10, env.wall())
    named = env.export('{__name__=~"atc_.*"}', started - 10, env.wall())
    ours = sorted({labels["__name__"] for labels, *_ in series})
    jobs = sorted({labels.get("job", "") for labels, *_ in series + named})
    bad_names = [n for n in ours if not n.startswith("atc_")]
    if bad_names or after != before:
        found.append(f"names without prefix {bad_names[:5]}, up counts after {after} before {before}")
    stock_leak = env.query('count({__name__!~"atc_.*",job=~"atc_.*"})') if not bad_names else []
    leak = env.query('mysql_global_status_threads_running{job="atc_burst"}')
    burst_up = env.export('atc_burst_up', started - 10, env.wall())
    burst_samples = sum(len(ts) for _, ts, _ in burst_up)
    unexpected_jobs = [j for j in jobs if j not in ("atc_burst", "atc_agent")]
    evidence = dict(names_total=len(ours), names_without_prefix=bad_names, jobs_on_atc_names=jobs,
                    unexpected_jobs=unexpected_jobs, stock_name_with_burst_job=len(leak),
                    any_unprefixed_series_with_our_job=len(stock_leak), up_before=before, up_during=during,
                    up_after=after, burst_stop_events=stops, burst_up_samples=burst_samples, min_free_during_burst=tool.min_free,
                    burst_seconds=RENAMED_BURST_S,
                    names=ours, new_jobs_during=sorted(jobs_during - jobs_before))
    stray_jobs = [j for j in jobs_during - jobs_before if j not in ("atc_burst", "atc_agent")]
    if stray_jobs or bad_names or unexpected_jobs or leak or stock_leak or during != before or after != before:
        return result(name, "fail", **evidence)
    if burst_samples == 0:
        return result(name, "inconclusive", reason="no atc_burst_up samples arrived, the burst did not scrape", **evidence)
    if [r for _, r in stops] != ["expired"]:
        return result(name, "inconclusive", reason="the burst did not run its full length", **evidence)
    return result(name, "pass", **evidence)


@observed_fails_win
def late_timestamps(env, found):
    name = "late_timestamps"
    run = f"r{int(env.wall())}"
    cases = {"t10": 10, "t60": 60, "t300": 300}
    tool = env.new_tool("/tmp/atc-late", 18992)
    imported_at = env.wall()
    expected = {}
    try:
        lines = []
        for i, (case, age) in enumerate(cases.items(), 1):
            ts = int((imported_at - age) * 1000)
            expected[case] = (ts, float(i))
            lines.append(f'atc_test{{case="{case}",run="{run}"}} {i} {ts}')
        try:
            tool.import_samples("\n".join(lines) + "\n")
        except Exception as exc:                           # noqa: BLE001 - any refusal is a reason, not a pass
            return result(name, "inconclusive", reason=f"import failed: {type(exc).__name__}: {exc}")
        pump(env, 60, tool)
    finally:
        tool.close()
    held = {}
    for labels, ts, values in env.export(f'atc_test{{run="{run}"}}', imported_at - 400, env.wall() + 5):
        held[labels.get("case")] = list(zip(ts, values))
    moved = []
    for case, (ts, value) in expected.items():
        got = held.get(case, [])
        if got != [(ts, value)]:
            moved.append({"case": case, "expected": [ts, value], "got": got})
    if moved:
        found.append(f"samples not at their original times: {moved}")
    # PMM's dashboards read recent windows: check the value is what an instant query returns at its own time.
    window = {}
    for case, (ts, value) in expected.items():
        rows = env.query(f'last_over_time(atc_test{{case="{case}",run="{run}"}}[2m])', at=ts / 1000 + 30)
        window[case] = [r["value"][1] for r in rows]
    evidence = dict(expected={k: v[0] for k, v in expected.items()}, stored=held, misplaced=moved,
                    query_2m_window_at_plus_30s=window, export_after_s=60)
    if not moved and any([float(v) for v in window[c]] != [expected[c][1]] for c in expected):
        return result(name, "inconclusive", reason="stored in place, but PMM's 2 min window query does not show it", **evidence)
    return result(name, "fail" if moved else "pass", **evidence)


@observed_fails_win
def headroom(env, found):
    name = "headroom"
    ok, load_note = load_start(env, 70)
    if not ok:
        return result(name, "inconclusive", reason=f"load did not start: {load_note}", load=load_note)
    tool = env.new_tool("/tmp/atc-headroom", 18993)
    min_free = None
    free_counts, rng = {}, random.Random(20261201)
    allowed = blocked = errors = 0
    error_texts = []
    try:
        end = env.now() + HEADROOM_SECONDS
        next_second = 0.0
        while env.now() < end:
            start = env.now()
            free = tool.free()
            free_counts[free] = free_counts.get(free, 0) + 1
            if env.now() >= next_second:
                tool.tick()
                next_second = env.now() + 1.0
            env.sleep(max(0.01, 0.1 - (env.now() - start)))
        offsets = sorted(rng.uniform(0, HEADROOM_SPAN_S) for _ in range(HEADROOM_ATTEMPTS))
        began = env.now()
        for offset in offsets:
            while env.now() < began + offset:
                tool.tick()
                env.sleep(min(1.0, max(0.05, began + offset - env.now())))
            try:
                tool.begin(BURST_KIND, 5)
                tool.end()
                allowed += 1
                min_free = tool.min_free if min_free is None else min(min_free, tool.min_free)
            except RuntimeError as exc:
                if "free connections" in str(exc):
                    blocked += 1
                else:
                    errors += 1
                    error_texts.append(str(exc)[:150])
                if blocked + errors == HEADROOM_ATTEMPTS - 50 + 1:
                    found.append(f"{blocked} attempts blocked and {errors} errors; 50 allowed can no longer be reached")
        pump(env, 2, tool)
        load_gone = load_problems(env)
    finally:
        tool.close()
    total = sum(free_counts.values())
    values = sorted(free_counts)
    median = percentile([v for v in values for _ in range(free_counts[v])], 50) if total else None
    evidence = dict(attempts=allowed + blocked + errors, allowed=allowed, blocked=blocked, errors=errors,
                    error_texts=error_texts[:5], pass_threshold=50, load=load_note,
                    free_samples=total, free_distribution={str(k): free_counts[k] for k in values},
                    free_min=values[0] if values else None, free_median=median,
                    note="sampler connection counts as one of the ten; free = 10 minus pmm connections in use",
                    burst_needs_free=4, min_free_during_burst=min_free)
    if found:
        return result(name, "fail", reason="; ".join(found), **evidence)
    if allowed + blocked + errors < HEADROOM_ATTEMPTS:
        return result(name, "inconclusive", reason="fewer than 100 attempts made", **evidence)
    return soften(result(name, "pass" if allowed >= 50 else "fail", **evidence), load_gone)


def pmm_total_seconds(env):
    return float(env.root(PMM_TOTAL_SQL)[0][0] or 0) / 1e12


def _estimate_arm(env, i):
    """Cost of a burst as the tool would estimate it: user total, minus baseline rate, minus sampler."""
    tool = env.new_tool(f"/tmp/atc-dbe{i}", 18994)
    try:
        pump(env, 10, tool)
        t0, total0 = env.now(), pmm_total_seconds(env)
        pump(env, 60, tool)
        t1, total1 = env.now(), pmm_total_seconds(env)
        rate = (total1 - total0) / (t1 - t0)
        own1 = tool.own_db_seconds()
        tool.begin(BURST_KIND, 60)
        stops = [r for _, r in pump(env, 60.5, tool)]
        tool.end()
        stops += [r for _, r in pump(env, 2, tool)]
        t2, total2 = env.now(), pmm_total_seconds(env)
        own2 = tool.own_db_seconds()
        estimate = (total2 - total1) - rate * (t2 - t1) - (own2 - own1)
    finally:
        tool.close()
    return {"baseline_rate_s_per_s": rate, "burst_seconds": 60, "estimate_s": estimate,
            "estimate_s_per_s": estimate / 60.0, "window_s": t2 - t1, "estimate_stops": stops, "estimate_min_free": tool.min_free}


def _wait_for_quiet_second(env):
    """Start just after a minute boundary so QAN's once-a-minute collection is outside the burst."""
    while not 3 <= (env.wall() % 60) < 8:
        env.sleep(0.25)


def _truth_arm(env, i):
    """Cost of a burst measured in isolation: PMM's vmagent stopped, sampler off, QAN avoided; a raw total."""
    tool = env.new_tool(f"/tmp/atc-dbt{i}", 18995, with_sampler=False)
    pid = env.pmm_client_process("vmagent")
    if pid is None:
        tool.close()
        raise HostError("PMM vmagent process not found")
    idle = 0.0
    try:
        _wait_for_quiet_second(env)
        env.kill(pid, signal.SIGSTOP)
        try:
            t0, total0 = env.now(), pmm_total_seconds(env)
            tool.tick()
            env.sleep(5)
            idle_total = pmm_total_seconds(env) - total0
            idle = idle_total / max(1e-9, env.now() - t0)
            t1, start_total = env.now(), pmm_total_seconds(env)
            tool.begin(BURST_KIND, 45)
            stops = [r for _, r in pump(env, 45.5, tool)]
            tool.end()
            stops += [r for _, r in pump(env, 2, tool)]
            t2, end_total = env.now(), pmm_total_seconds(env)
        finally:
            env.kill(pid, signal.SIGCONT)
    finally:
        tool.close()
    truth = end_total - start_total                        # raw: nothing is subtracted
    return {"truth_s": truth, "truth_s_per_s": truth / 45.0, "truth_stops": stops, "truth_min_free": tool.min_free, "idle_rate_s_per_s": idle,
            "idle_share_of_truth": (idle * (t2 - t1) / truth) if truth > 0 else None}


def _bad_pairs(pairs):
    """Pairs outside the tolerance whose bursts ran fully and whose truth was clean."""
    return [p for p in pairs if not _contaminated(p) and p["estimate_stops"] == p["truth_stops"] == ["expired"]
            and p["relative_error"] > DB_TIME_TOLERANCE]


def _contaminated(p):
    return (p["idle_share_of_truth"] or 0) > 0.1 or p["truth_s"] <= 0


@observed_fails_win
def db_time_estimate(env, found):
    name = "db_time_estimate"
    definition = ("estimate = growth of performance_schema user 'pmm' total (events_statements_summary_by_user_by_event_name) "
                  "over the burst window, minus pre-burst rate times the window, minus the sampler's own total; "
                  "truth = the same user total over a burst with PMM's vmagent SIGSTOPped, sampler off, "
                  "started just after a minute boundary to avoid QAN; both read by a root connection; per-second rates compared")
    pairs, why = [], None
    ok, load_note = load_start(env, 30)
    if not ok:
        return result(name, "inconclusive", reason=f"load did not start: {load_note}", load=load_note, definition=definition)
    if env.pmm_client_process("vmagent") is None:
        return result(name, "inconclusive", reason="PMM vmagent process not found, no independent truth possible",
                      definition=definition)
    try:
        for i in range(DB_TIME_PAIRS):
            est = _estimate_arm(env, i) if i % 2 == 0 else None
            truth = _truth_arm(env, i)
            if est is None:
                est = _estimate_arm(env, i)
            err = abs(est["estimate_s_per_s"] - truth["truth_s_per_s"]) / truth["truth_s_per_s"] if truth["truth_s_per_s"] > 0 else None
            pairs.append({"pair": i, **est, **truth, "relative_error": err})
            if len(_bad_pairs(pairs)) == DB_TIME_PAIRS - 4 + 1:
                found.append(f"4 of 5 pairs can no longer be within tolerance: {[p['relative_error'] for p in pairs]}")
            pump(env, 15)                                  # let PMM's scrapes recover
    except Exception as exc:                               # noqa: BLE001 - recorded, never hidden
        why = f"{type(exc).__name__}: {exc}"
    load_gone = load_problems(env)
    within = sum(1 for p in pairs if p["relative_error"] is not None and p["relative_error"] <= DB_TIME_TOLERANCE)
    contaminated = [p["pair"] for p in pairs if _contaminated(p)]
    evidence = dict(definition=definition, pairs=pairs, within_25pct=within, needed=4, contaminated_pairs=contaminated,
                    error=why, load=load_note,
                    caveat="estimate and truth come from different bursts and read the same table; the truth uses no baseline "
                    "and no subtraction, only isolation", note="truth isolation stops PMM's vmagent, which leaves gaps in PMM by design; "
                    "other host load makes these numbers indicative")
    if found:
        return result(name, "fail", reason="; ".join(found), **evidence)
    if len(pairs) < DB_TIME_PAIRS or why:
        return result(name, "inconclusive", reason=why or "not all pairs finished", **evidence)
    if any(p["estimate_stops"] != ["expired"] or p["truth_stops"] != ["expired"] for p in pairs):
        return result(name, "inconclusive", reason="a burst did not run its full length", **evidence)
    if contaminated:
        return result(name, "inconclusive", reason="isolated truth was contaminated or not measurable", **evidence)
    return soften(result(name, "pass" if within >= 4 else "fail", **evidence), load_gone)


def _waiting(env):
    return int(env.root("SELECT COUNT(*) FROM information_schema.innodb_trx WHERE trx_state = 'LOCK WAIT'")[0][0])


@observed_fails_win
def lock_query_cost(env, found):
    name = "lock_query_cost"
    ok, text = _host_ok(env, "fault", "lock", str(LOCK_WANTED))
    if not ok:
        return result(name, "inconclusive", reason=f"could not start the lock fault: {text}")
    waiting_end = None
    durations, errors, waiting, pair_counts, first_error = [], 0, 0, [], None
    try:
        stable, last, deadline = 0, -1, env.now() + 90
        while env.now() < deadline:
            waiting = _waiting(env)
            stable = stable + 1 if waiting == last and waiting >= LOCK_MIN_WAITING else 0
            last = waiting
            if stable >= 5:
                break
            env.sleep(1)
        max_conn = int(env.root("SELECT @@max_connections")[0][0])
        if waiting < LOCK_MIN_WAITING:
            return result(name, "inconclusive", reason=f"only {waiting} sessions were waiting on the row",
                          requested_sessions=LOCK_WANTED, waiting_sessions=waiting, max_connections=max_conn)
        tool = env.new_tool("/tmp/atc-lock", 18996)
        try:
            pump(env, 2, tool)
            for _ in range(LOCK_SAMPLES):
                tool.tick()
                start = env.now()
                try:
                    pair_counts.append(len(tool.read_lock_pairs()))
                    durations.append((env.now() - start) * 1000.0)
                except Exception as exc:                   # noqa: BLE001 - a killed query is a slow one, not a pass
                    errors += 1
                    durations.append(max(1000.0, (env.now() - start) * 1000.0))
                    first_error = first_error or f"{type(exc).__name__}: {exc}"
                    found.append(f"lock query failed: {first_error}")
                if sum(d >= LOCK_P95_LIMIT_MS for d in durations) == LOCK_SAMPLES // 20 + 1:
                    found.append("too many slow lock queries for p95 to stay under the limit")
                env.sleep(max(0.05, 1.0 - (env.now() - start)))
            waiting_end = _waiting(env)
        finally:
            tool.close()
    finally:
        _host_ok(env, "fault", "none")
    p95 = percentile(durations, 95)
    evidence = dict(samples=len(durations), p50_ms=percentile(durations, 50), p95_ms=p95, max_ms=max(durations),
                    errors=errors, first_error=first_error,
                    pairs_returned_min=min(pair_counts, default=0), fault_says=text, limit_ms=LOCK_P95_LIMIT_MS,
                    requested_sessions=LOCK_WANTED, waiting_sessions=waiting, max_connections=max_conn,
                    rows_limit=100, waiting_sessions_at_end=waiting_end,
                    note="sessions are capped at max_connections minus those in use minus 20; max_connections was not raised")
    word = "pass" if p95 < LOCK_P95_LIMIT_MS and errors == 0 else "fail"
    if word == "pass" and pair_counts and min(pair_counts) == 0:
        return result(name, "inconclusive", reason="some lock queries returned no pairs, so they timed nothing", **evidence)
    gone = [] if waiting_end >= LOCK_MIN_WAITING else [f"only {waiting_end} sessions were still waiting at the end"]
    return soften(result(name, word, **evidence), gone)


def _exporter_missing(env):
    try:
        return None if env.pmm_client_process("mysqld_exporter") is not None else "no mysqld_exporter process"
    except Exception as exc:                               # noqa: BLE001 - reported as the reason
        return f"mysqld_exporter process not readable: {type(exc).__name__}: {exc}"


def _fresh_client(env):
    """Restart pmm-agent inside pmm-client (pmm-agent 3.11.0 stops supervising a process after its second restart in one lifetime, see
    results/pmm-agent-restart-bug.md), then wait until PMM is healthy again. (None, evidence) if all is well, else
    (reason, evidence)."""
    ok, text = _host_ok(env, "agent", "restart", timeout=120)
    restarted = env.wall()
    ev = {"agent_restarted_wall": restarted}
    if not ok:
        return f"pmm-agent could not be restarted: {text}", ev
    healthy, detail, took = wait_healthy(env, since=restarted, timeout=300)
    ev.update(agent_restart_wait_s=round(took, 1), health_after_restart=_short_health(detail))
    if not healthy:
        return "the lab was not healthy within 300 s of the pmm-agent restart", ev
    missing = _exporter_missing(env)
    return (f"after the pmm-agent restart: {missing}" if missing else None), ev


def _lab_problem(env):
    """Why a case must not start now, or None: the exporter exists and the newest complete health window is ok."""
    missing = _exporter_missing(env)
    now = env.wall()
    try:
        detail = health(env, now - PMM_LAG_S - HEALTH_WINDOW_S, now - PMM_LAG_S)
    except Exception as exc:                               # noqa: BLE001 - an unreadable lab is not a healthy one
        detail = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    if missing or not detail["ok"]:
        return {"exporter": missing, "health": _short_health(detail)}
    return None


def kill_tests(env=None, run_case=None):
    env = env or Env()
    name = "kill_tests"
    run_case = run_case or globals()["run_case"]
    reason, restart = _fresh_client(env)
    if reason:
        return result(name, "inconclusive", reason=reason, cases=[], **restart)
    cases, timeout = [], None
    for case_name in KILL_CASES:
        try:
            problem = _lab_problem(env)
            if problem:
                case = {"case": case_name, "verdict": "inconclusive", "not_run": True,
                        "reason": "lab unhealthy before the case", "detail": problem}
            else:
                case = run_case(env, case_name)
        except (Exception, ScenarioTimeout) as exc:        # noqa: BLE001 - recorded with what the case saw so far
            case = {"server_case": case_name == "server", **getattr(exc, "case", {}), "case": case_name,
                    "error": f"{type(exc).__name__}: {exc}"}
            timeout = exc if isinstance(exc, ScenarioTimeout) else None
        try:
            if not case.get("not_run"):
                case["verdict"] = judge_case(case)
        except Exception as exc:                           # noqa: BLE001 - one malformed case, not all of them
            case = {"case": case_name, "verdict": "inconclusive", "error": f"not judgeable: {type(exc).__name__}: {exc}",
                    "raw": repr(case)[:500]}
        cases.append(case)
        if timeout:
            break
    if timeout and not any(c["verdict"] == "fail" for c in cases):
        raise timeout
    verdicts = [c["verdict"] for c in cases]
    verdict = "fail" if "fail" in verdicts else ("inconclusive" if "inconclusive" in verdicts else "pass")
    return result(name, verdict, cases=cases, **restart,
                  rule="fail if the burst outlives its limit by more than 12 s, a process is left over, PMM scrapes do not "
                  "resume, or the client's vmagent pid changed (except the server-down case); inconclusive if the burst ended before the "
                  f"fault or for a reason that does not exercise the claim, accepted: { {k: sorted(v) for k, v in ACCEPTED_ENDS.items()} }; "
                  f"burst grace GRACE_S={GRACE_S} s; the run starts from a restarted pmm-agent and every case needs the exporter "
                  "process and a healthy PMM window first, else it is not run (inconclusive)")


SCENARIOS = {f.__name__: f for f in (renamed_series, late_timestamps, headroom, db_time_estimate, lock_query_cost,
                                     kill_tests, memory, memory_pmm_outage)}
LIMITS_S = {"renamed_series": 600, "late_timestamps": 400, "headroom": 1500, "db_time_estimate": 2400,
            "lock_query_cost": 600, "kill_tests": 2400, "memory": 700, "memory_pmm_outage": 1300}


def scrub(text, secrets):
    """Refuse to emit anything containing a secret."""
    for secret in secrets:
        if secret and secret in text:
            raise ValueError("evidence contains a lab password; refusing to write it")
    return text


UUID = re.compile(r"(?i)(?<![0-9a-f])[0-9a-f]{8}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{12}(?![0-9a-f])")


def mask_uuids(text):
    """PMM's agent IDs are the exporter passwords. The same UUID always gets the same mask, in every file."""
    def mask(m):
        return "id" + hashlib.sha256(m.group().replace("-", "").lower().encode()).hexdigest()[:8]
    return UUID.sub(mask, text)


def cleanup(env):
    """Undo whatever a scenario could have left running. Returns what could not be undone; never raises."""
    problems = []
    for words in (("load_stop",), ("fault", "none"), ("server", "start"), ("mysql", "start")):
        ok, text = _host_ok(env, *words, timeout=120)
        if not ok:
            problems.append(text)
    try:
        for pid_name in ("vmagent",):
            pid = env.pmm_client_process(pid_name)
            if pid is not None:
                env.kill(pid, signal.SIGCONT)
    except Exception as exc:                               # noqa: BLE001 - reported
        problems.append(f"resume vmagent: {type(exc).__name__}: {exc}")
    return problems


class VerdictLost(BaseException):
    """A verdict word could not be stored. Not an Exception: nothing may catch it and put another word in its place."""

    def __init__(self, name, word):
        super().__init__(f"{name}: the verdict '{word}' could not be stored")
        self.word = word


def _tell(known, name, word):
    """Hands the word to its store. If that fails in any way, Ctrl-C included, stderr gets the word and the attempt ends."""
    try:
        known(word)
    except BaseException as exc:                           # noqa: BLE001 - turned into the one error nothing catches
        try:
            print(f"{name}: {word} (NOT STORED: {type(exc).__name__})", file=sys.stderr, flush=True)
        except Exception as gone:                          # noqa: BLE001 - the traceback of VerdictLost carries the word too
            log.warning("stderr unusable: %s", type(gone).__name__)
        raise VerdictLost(name, word) from exc


def run_one(env, fn, known=lambda word: None, limit=None):
    """known(word) is called as soon as the verdict is final: a fail at once, since nothing later can change it.

    A known() that raises ends the attempt with VerdictLost; the word is never replaced by another one.
    """
    name = fn.__name__
    before_ok, before, before_waited = wait_healthy(env)
    started = env.wall()
    load = env.loadavg()
    try:
        unrelated = env.unrelated_containers()
    except Exception:                                      # noqa: BLE001 - context only
        unrelated = None
    failed = False
    try:
        try:
            with time_limit(limit or LIMITS_S.get(name, 900)):
                res = fn(env)
            failed = res["result"] == "fail"
        except (Exception, ScenarioTimeout) as exc:        # noqa: BLE001 - never hidden: recorded with its traceback
            res = result(name, "inconclusive", reason=f"{type(exc).__name__}: {exc}", traceback=traceback.format_exc()[-1500:])
        if failed:
            _tell(known, name, "fail")                     # outside the handler above: its errors must not become a word
    finally:
        cleanup_problems = cleanup(env)
    finished, load_end = env.wall(), env.loadavg()
    evidence = res["evidence"]
    evidence["cleanup_problems"] = cleanup_problems
    evidence["pmm_health_before"] = {**_short_health(before), "waited_s": round(before_waited, 1)}
    env.sleep(PMM_LAG_S + 5)
    try:
        after = health(env, started - 30, env.wall() - PMM_LAG_S)
    except Exception as exc:                               # noqa: BLE001
        after = {"ok": False, "error": f"{type(exc).__name__}: {exc}", "jobs": {}}
    evidence["pmm_health_after"] = _short_health(after)
    evidence["pmm_client_missed_scrapes_in_window"] = sum(
        v["missed"] or 0 for v in after.get("jobs", {}).values() if v["node"] == CLIENT_NODE)
    word = soften(res, [f"cleanup: {p}" for p in cleanup_problems])["result"]
    if not before_ok and word == "pass":
        word = "inconclusive"
        evidence["note_health_before"] = "PMM client scrapes were not healthy before this scenario"
    if not after["ok"] and name not in DISRUPTS_PMM and word == "pass":
        word = "inconclusive"
        evidence["note_health_after"] = ("PMM client scrapes were missed in the window around this scenario; "
                                         "no off-arm to attribute them")
    if word != "fail":
        _tell(known, name, word)
    return {"name": res["name"], "result": word, "evidence": evidence, "started": _iso(started),
            "finished": _iso(finished), "host_load_at_start": load, "host_load_at_end": load_end, "unrelated_containers": unrelated,
            "note": "other unrelated benchmarks share this host, so timing numbers are indicative"}


def _iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def write_doc(env, path, doc):
    text = scrub(mask_uuids(json.dumps(doc, indent=2, default=str)) + "\n", env.secrets())
    tmp = Path(path).with_suffix(".tmp")
    with open(tmp, "w") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    directory = os.open(Path(path).parent, os.O_RDONLY)
    try:
        os.fsync(directory)                                # the rename itself
    finally:
        os.close(directory)


def quick(env, fns, out_path):
    """Adds to an existing file: an entry that is run again moves to previous_runs, others stay as they are."""
    out_path = Path(out_path)
    doc = {"generated": _iso(time.time()), "pmm_server": "3.11.0", "mysql": "8.4.13", "scenarios": []}
    if out_path.exists():
        doc = json.loads(out_path.read_text())
    for fn in fns:
        entry = run_one(env, fn)
        try:
            _tell(lambda word, entry=entry: remember(env, out_path, entry), entry["name"], entry["result"])
        except VerdictLost:                                # shown on stderr; the document may still take it; quick stops
            try:
                _add(env, out_path, doc, entry)
            except Exception as exc:                       # noqa: BLE001 - VerdictLost below is the error to report
                log.warning("quick.json not written either: %s", type(exc).__name__)
            raise
        print(f"{entry['name']}: {entry['result']}", flush=True)
        _add(env, out_path, doc, entry)
    return doc


def _add(env, out_path, doc, entry):
    names = {e["name"]: i for i, e in enumerate(doc["scenarios"])}
    if entry["name"] in names:
        old = doc["scenarios"][names[entry["name"]]]
        entry["previous_runs"] = old.pop("previous_runs", []) + [old]
        doc["scenarios"][names[entry["name"]]] = entry
    else:
        doc["scenarios"].append(entry)
    doc["generated"] = _iso(time.time())
    try:
        write_doc(env, out_path, doc)
    except (ValueError, OSError) as exc:
        doc["scenarios"] = [without_evidence(e, exc) if e is entry else e for e in doc["scenarios"]]
        write_doc(env, out_path, doc)


def verdicts_path(path):
    return Path(path).with_suffix(".verdicts.json")


def remember(env, path, entry):
    """The verdict word first, small and durable, so that no later failure to write evidence can lose it."""
    words = _words(path) + [{"name": entry["name"], "result": entry["result"], "at": _iso(time.time())}]
    write_doc(env, verdicts_path(path), words)


def _words(path):
    return json.loads(verdicts_path(path).read_text()) if verdicts_path(path).exists() else []


def without_evidence(entry, exc):
    """A pass without its evidence is no pass; a fail stays a fail."""
    word = "inconclusive" if entry["result"] == "pass" else entry["result"]
    return {**{k: entry[k] for k in ("name", "previous_runs") if k in entry}, "result": word,
            "evidence": {"write_error": f"{type(exc).__name__}: {exc}"}}


# --- retest: one attempt is one uninterrupted run of everything, in its own append-only log ---

def append_event(env, path, event):
    """On disk before it returns. The leading newline keeps it readable after a line that was cut off."""
    text = scrub(mask_uuids(json.dumps(event, default=str)), env.secrets())
    with open(path, "a") as f:
        f.write(f"\n{text}\n")
        f.flush()
        os.fsync(f.fileno())


def _event(line):
    try:
        event = json.loads(line)
    except ValueError:
        return {}                                          # blank, or cut off
    return event if isinstance(event, dict) else {}


def _get(events, name, kind, field, code=None):
    """`field` of the events of one kind of one scenario; with `code`, only those that carry that code version."""
    return [e.get(field, 0) for e in events
            if e.get("event") == kind and e.get("name") == name and (code is None or e.get("code") == code)]


def _proves_pass(events, name, code=None):
    """Three runs with a pass, their evidence and nothing else, in an attempt that reached its end.

    With `code`, the starts and verdicts must be of that code version (evidence events carry none)."""
    runs = [sorted(_get(events, name, kind, "run", code if kind != "evidence" else None))
            for kind in ("start", "verdict", "evidence")]
    return (any(e.get("event") == "end" for e in events)
            and set(_get(events, name, "verdict", "result", code)) == {"pass"}
            and runs == [list(range(1, RETEST_RUNS + 1))] * 3)


def _unrecorded(events, name, code=None):
    """Runs that started and left neither a verdict nor the mark of an interruption: the outcome is unknown, maybe a fail.

    A lost verdict whose mark could not be written either looks exactly like a kill -9 or a power cut, so those count too.
    """
    seen = {kind: set(_get(events, name, kind, "run")) for kind in ("verdict", "interrupted")}
    started = set(_get(events, name, "start", "run", code))
    return sorted(started - seen["verdict"] - seen["interrupted"])


def summarise_retest(directory):
    """From ALL attempts: any fail counts, whatever came later; so does a run without a known outcome, until its log
    is moved away on purpose; a pass needs one complete attempt."""
    logs = {p.name: [_event(line) for line in p.read_text(errors="replace").splitlines()]
            for p in sorted(Path(directory).glob("retest-*.jsonl"))}
    unrecorded = [{"log": log_name, "name": name, "run": run} for log_name, events in logs.items()
                  for name in RETEST_ORDER for run in _unrecorded(events, name)]

    def worst(name):
        words = {w for events in logs.values() for w in _get(events, name, "verdict", "result")}
        if "fail" in words:
            return "fail"
        if any(u["name"] == name for u in unrecorded):
            return "unrecorded"
        if any(_proves_pass(events, name) for events in logs.values()):
            return "pass"
        return "inconclusive" if "inconclusive" in words else "incomplete"
    return {"worst": {name: worst(name) for name in RETEST_ORDER}, "by_code": _by_code(logs),
            "attempts": len(logs), "unrecorded": unrecorded}


def _by_code(logs):
    """{code version: {scenario: worst}}, by the same rules as `worst` but only over what that code version ran.

    A scenario that a code version never started has no entry, so a restricted attempt is not 'incomplete' elsewhere."""
    codes = {}
    for events in logs.values():
        for e in events:
            if e.get("event") == "start" and e.get("code") is not None and e.get("name") in RETEST_ORDER:
                codes.setdefault(e["code"], set()).add(e["name"])

    def worst_of(code, name):
        words = {w for events in logs.values() for w in _get(events, name, "verdict", "result", code)}
        if "fail" in words:
            return "fail"
        if any(_unrecorded(events, name, code) for events in logs.values()):
            return "unrecorded"
        if any(_proves_pass(events, name, code) for events in logs.values()):
            return "pass"
        return "inconclusive" if "inconclusive" in words else "incomplete"
    return {code: {name: worst_of(code, name) for name in RETEST_ORDER if name in names} for code, names in codes.items()}


def _summary(env, directory):
    try:
        write_doc(env, Path(directory) / "retest.json", summarise_retest(directory))
    except (OSError, ValueError) as exc:                   # only derived; the logs hold the facts
        log.warning("retest.json not written: %s", type(exc).__name__)


def _code(env):
    """The code version, or None when it stays unknown: that is not the same as changed."""
    for _ in range(3):
        try:
            return env.code_version()
        except Exception as exc:                           # noqa: BLE001 - asked again, then None
            log.warning("code version unknown: %s", type(exc).__name__)
            env.sleep(2)
    return None


def _chosen(names):
    """RETEST_ORDER restricted to `names` (all when empty); exits on a name that is not in it."""
    unknown = [n for n in names or [] if n not in RETEST_ORDER]
    if unknown:
        sys.exit(f"unknown scenarios for retest: {unknown}; known: {RETEST_ORDER}")
    return [n for n in RETEST_ORDER if not names or n in names]


def retest(env, directory, names=None):
    order = _chosen(names)
    code = _code(env) or sys.exit("the code version is unknown, nothing was run")
    path = Path(directory) / f"retest-{datetime.now(timezone.utc):%Y%m%dT%H%M%S.%fZ}.jsonl"

    def note(kind, **more):
        append_event(env, path, {"event": kind, "at": _iso(time.time()), **more})

    def check(changed, **key):
        now = _code(env)
        if now != code:
            note(changed if now else "stopped", code_after=now or "unknown", **key)
            sys.exit(f"{key['name']} run {key['run']}: the code version is now {now or 'unknown'}")

    def mark(exc, **key):
        """Why a run has no verdict, if that can still be written. 'interrupted' means no word existed yet: run_one tells a
        fail at once and turns every error of telling into VerdictLost. Only that mark lets a later attempt pass."""
        lost = {"lost": exc.word, "error": type(exc.__cause__).__name__} if isinstance(exc, VerdictLost) else {}
        try:
            note("verdict_lost" if lost else "interrupted", **{"error": type(exc).__name__, **lost}, **key)
        except Exception as again:                         # noqa: BLE001 - then the start without a verdict speaks
            log.warning("no mark written: %s", type(again).__name__)
    old_term = signal.signal(signal.SIGTERM, lambda *_: sys.exit("terminated"))   # docker stop, shutdown: like Ctrl-C
    try:
        for name, run in itertools.product(order, range(1, RETEST_RUNS + 1)):
            key = {"name": name, "run": run}

            def known(word, key=key):
                note("verdict", result=word, code=code, **key)
                _summary(env, directory)
            check("stopped", **key)
            note("start", code=code, host_load=env.loadavg(), **key)
            try:
                entry = run_one(env, SCENARIOS[name], known)
            except BaseException as exc:                   # noqa: BLE001 - marked, never handled
                mark(exc, **key)
                raise
            try:
                note("evidence", entry=entry, **key)
            except ValueError as exc:                      # a secret in it: never on disk, and no pass without evidence
                note("evidence_lost", error=type(exc).__name__, **key)
            check("voided", **key)
            print(f"{name} run {run}: {entry['result']}", flush=True)
        note("end")
    finally:
        signal.signal(signal.SIGTERM, old_term)
        _summary(env, directory)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m spike.scenarios")
    sub = parser.add_subparsers(dest="cmd", required=True)
    q = sub.add_parser("quick")
    q.add_argument("names", nargs="*")
    r = sub.add_parser("retest")
    r.add_argument("names", nargs="*")
    o = sub.add_parser("overhead")
    o.add_argument("conditions", nargs="*")
    o.add_argument("--pairs", type=int, default=10)
    o.add_argument("--minutes", type=float, default=10)
    cal = sub.add_parser("calibrate")
    cal.add_argument("--closed-loop-tps", type=float, required=True)
    c = sub.add_parser("controller")
    c.add_argument("--data-dir", required=True)
    c.add_argument("--port", type=int, required=True)
    c.add_argument("--seconds", type=int, required=True)
    c.add_argument("--state", required=True)
    f = sub.add_parser("fault")
    f.add_argument("kind", choices=["lock", "conn", "plan"])
    f.add_argument("count", type=int)
    args = parser.parse_args(argv)
    if args.cmd == "controller":
        return controller(args)
    if args.cmd == "fault":
        return fault_sessions(args.kind, args.count)
    if args.cmd == "calibrate":
        print(overhead.calibrate(Env(), closed_loop_tps=args.closed_loop_tps), flush=True)
        return 0
    if args.cmd == "overhead":
        return overhead.run(Env(), args.conditions, args.pairs, args.minutes)
    if args.cmd == "retest":
        _chosen(args.names)
        retest(Env(), RETEST_DIR, args.names)
        return 0
    env = Env()
    unknown = [n for n in args.names if n not in SCENARIOS]
    if unknown:
        sys.exit(f"unknown scenarios: {unknown}; known: {list(SCENARIOS)}")
    fns = [SCENARIOS[n] for n in (args.names or list(SCENARIOS))]
    quick(env, fns, QUICK_JSON)
    return 0


if __name__ == "__main__":
    sys.exit(main() or 0)
