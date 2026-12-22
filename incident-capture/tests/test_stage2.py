"""Stage-2 scenario logic against a fake env. Every scenario must be able to fail, and inconclusive never passes."""
import json

import pytest

from spike import stage2 as S

T0 = 1_800_000_000.0


class FakeEnv:
    def __init__(self, answers=None, procs=None):
        self.answers = answers or {}
        self.t = T0
        self.calls = []
        self.procs = procs or {}
        self.killed = []
        self.queries = []

    def wall(self):
        return self.t

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += max(s, 0.5)

    def query(self, expr, at=None):
        self.queries.append((expr, at))
        when = self.t if at is None else at                 # callables see the evaluation time, as PMM would
        for part, value in self.answers.items():
            if part in expr:
                return value(when) if callable(value) else value
        return []

    def host(self, *words, timeout=60, pump=None):
        self.calls.append(words)
        return "ok"

    def processes(self):
        return self.procs

    def kill(self, pid, sig):
        self.killed.append(pid)

    def secrets(self):
        return []


def series(value, **labels):
    return [{"metric": labels, "value": [T0, str(value)]}]


# ---- judgments ------------------------------------------------------------------------

def test_judge_capture_pass():
    r = S.judge_capture(fault_at=T0, incident={"start": T0 + 9, "type": "locks", "cause": "lock_contention"},
                        burst_seen=True, burst_series=12)
    assert r["result"] == "pass"


@pytest.mark.parametrize("incident,burst,series_n,why", [
    (None, False, 0, "no capture"),
    ({"start": T0 + 20, "type": "locks", "cause": "lock_contention"}, True, 5, "late"),
    ({"start": T0 + 5, "type": "unknown", "cause": "unknown"}, True, 5, "type"),
    ({"start": T0 + 5, "type": "locks", "cause": "lock_contention"}, False, 0, "burst"),
    ({"start": T0 + 5, "type": "locks", "cause": "lock_contention"}, True, 0, "atc_burst_"),
])
def test_judge_capture_fails(incident, burst, series_n, why):
    r = S.judge_capture(fault_at=T0, incident=incident, burst_seen=burst, burst_series=series_n)
    assert r["result"] == "fail" and why in r["evidence"]["reason"]


def test_judge_guards():
    starts = [T0, T0 + 1300]
    ends = [T0 + 120, T0 + 1500]
    assert S.judge_guards(starts, ends, storms=8, conn_blocked=True)["result"] == "pass"
    assert S.judge_guards(starts + [T0 + 2000], ends + [T0 + 2100], 8, True)["result"] == "fail"       # 3 in an hour
    assert S.judge_guards([T0, T0 + 600], [T0 + 120, T0 + 700], 8, True)["result"] == "fail"           # cooldown 480 s
    assert S.judge_guards(starts, ends, 8, conn_blocked=False)["result"] == "fail"
    assert S.judge_guards([], [], 8, True)["result"] == "inconclusive"


def test_judge_up_unchanged():
    assert S.judge_up(before=12, during=12, atc_up=0, health_ok=True, burst_seen=True)["result"] == "pass"
    assert S.judge_up(12, 13, 0, True, True)["result"] == "fail"
    assert S.judge_up(12, 12, 1, True, True)["result"] == "fail"
    assert S.judge_up(12, 12, 0, False, True)["result"] == "fail"
    assert S.judge_up(12, 12, 0, True, False)["result"] == "inconclusive"


def test_judge_kill_case():
    ok = S.judge_kill("vmagent", burst_was_on=True, burst_ended=True, leftovers=[], pmm_healthy=True)
    assert ok["result"] == "pass"
    assert S.judge_kill("vmagent", True, False, [], True)["result"] == "fail"
    assert S.judge_kill("vmagent", True, True, [123, 124], True)["result"] == "fail"
    assert S.judge_kill("vmagent", True, True, [], False)["result"] == "fail"
    assert S.judge_kill("vmagent", False, True, [], True)["result"] == "inconclusive"


def test_judge_shadow():
    rules = [(T0 + 10, 1.0)]
    assert S.judge_shadow(classifier_series=3, burst_starts=[T0 + 11], rules_fired=rules)["result"] == "pass"
    assert S.judge_shadow(3, [T0 + 100], rules)["result"] == "fail"
    assert S.judge_shadow(0, [], rules)["result"] == "fail"


def test_judge_off():
    assert S.judge_off(atc_series=0, procs=[], data_dir_exists=False)["result"] == "pass"
    assert S.judge_off(1, [], False)["result"] == "fail"
    assert S.judge_off(0, [77], False)["result"] == "fail"
    assert S.judge_off(0, [], True)["result"] == "fail"
    assert S.judge_off(0, [], None)["result"] == "inconclusive"


# ---- mode and repeats -----------------------------------------------------------------

def test_wrong_mode_is_inconclusive():
    env = FakeEnv({"atc_mode": series(1, mode="shadow")})
    assert S.lock_capture(env)["result"] == "inconclusive"
    assert S.current_mode(env) == "shadow"
    assert S.current_mode(FakeEnv()) == "off"


def test_repeat_needs_three_of_three(tmp_path):
    words = iter(["pass", "pass", "fail"])

    def fake(env):
        return S.result("fake", next(words))
    fake.__name__ = "fake"
    doc = S.repeat(FakeEnv(), fake, tmp_path / "fake.json", runs=3, run=lambda env, fn, limit=None: fn(env))
    assert doc["result"] == "fail" and len(doc["runs"]) == 3
    assert json.loads((tmp_path / "fake.json").read_text())["result"] == "fail"

    words = iter(["pass", "inconclusive", "pass"])
    assert S.repeat(FakeEnv(), fake, tmp_path / "f2.json", runs=3, run=lambda env, fn, limit=None: fn(env))["result"] == "inconclusive"
    words = iter(["pass"] * 3)
    assert S.repeat(FakeEnv(), fake, tmp_path / "f3.json", runs=3, run=lambda env, fn, limit=None: fn(env))["result"] == "pass"


# ---- one scenario end to end ------------------------------------------------------------

def test_lock_capture_end_to_end():
    fault_at = {}

    def started(t):
        if not fault_at or t < fault_at["t"] + 8:
            return []
        return series(fault_at["t"] + 8, id="lab-mysql-1")

    env = FakeEnv({
        "atc_mode": series(1, mode="rules"),
        "atc_incident_start_timestamp_seconds": started,
        "atc_incident_info": lambda t: series(1, id="lab-mysql-1", type="locks", cause="lock_contention") if fault_at else [],
        "max_over_time(atc_burst_active": series(1),
        "count(last_over_time(atc_burst_": series(14),
    })
    real_host = env.host

    def host(*words, **kw):
        if words[:2] == ("fault", "lock"):
            fault_at["t"] = env.t
        return real_host(*words, **kw)
    env.host = host
    r = S.lock_capture(env)
    assert r["result"] == "pass", r
    assert ("fault", "none") in env.calls


def test_burst_vmagents_found_by_data_dir():
    procs = {10: (["/usr/local/percona/pmm/exporters/vmagent", "-promscrape.config=/usr/local/percona/pmm/data/atc/vmagent/config.yml"], 1, 1002, "x"),
             11: (["/usr/local/percona/pmm/exporters/vmagent", "-promscrape.config=/usr/local/percona/pmm/tmp/vm.yml"], 1, 1002, "x")}
    assert S.burst_vmagents(FakeEnv(procs=procs)) == [10]


def test_unknown_scenario_is_refused():
    with pytest.raises(SystemExit):
        S.main(["nonsense"])


# ---- a fresh guard budget ---------------------------------------------------------------
# The guards allow one burst per 15 min and two per hour, kept in pmm-agent's memory. A scenario that needs a burst
# from a storm restarts pmm-agent first, or runs 2 and 3 (and kill_tests' later cases) only measure the cooldown.

def _storms_and_restarts(calls):
    return [w[0] for w in calls if w[:2] in (("fault", "lock"), ("agent", "restart"))]


def _rules_env():
    return FakeEnv({"atc_mode": series(1, mode="rules")})


@pytest.mark.parametrize("fn", [S.lock_capture, S.up_unchanged])
def test_burst_scenarios_do_not_restart_inside_their_window(fn, monkeypatch):
    """A restart inside the run makes PMM miss scrapes there, and run_one then softens a pass to inconclusive."""
    monkeypatch.setattr(S, "health", lambda env, a, b: {"ok": True})
    env = _rules_env()
    fn(env)
    assert ("agent", "restart") not in env.calls


def test_kill_tests_restarts_before_every_storm(monkeypatch):
    monkeypatch.setattr(S, "wait_healthy", lambda env, since=None: (True, {}, 0))
    env = _rules_env()
    S.kill_tests(env)
    seq = _storms_and_restarts(env.calls)
    assert seq.count("fault") == len(S.KILLS)
    for i, w in enumerate(seq):
        if w == "fault":
            assert i > 0 and seq[i - 1] == "agent", seq


@pytest.mark.parametrize("name,fresh", [("lock_capture", True), ("up_unchanged", True), ("guards_hold", True),
                                        ("shadow_logs", True), ("kill_tests", False), ("off_is_off", False)])
def test_repeat_restarts_the_agent_before_each_run_of_a_burst_scenario(name, fresh, tmp_path, monkeypatch):
    monkeypatch.setattr(S, "FRESH_SETTLE_S", 0)
    env = FakeEnv()
    order = []
    real_host = env.host
    env.host = lambda *w, **kw: (order.append(w[0]), real_host(*w, **kw))[1]
    fn = lambda env: {"name": name, "result": "pass", "evidence": {}}
    fn.__name__ = name

    def run(env, f, limit=None):
        order.append("run")
        return f(env)
    S.repeat(env, fn, tmp_path / "x.json", runs=3, run=run)
    assert order == (["agent", "run"] * 3 if fresh else ["run"] * 3)


def test_pg_storm_fills_connections():
    assert S.ENGINES["postgresql"].storm_args == ("80",)
    env = FakeEnv()
    env.engine = S.ENGINES["postgresql"]
    S._storm(env)
    assert env.calls == [("pg", "fault", "lock", "80")]
    mysql = FakeEnv()
    S._storm(mysql)
    assert mysql.calls == [("fault", "lock", "200")]


def _named_fn(name):
    fn = lambda env: {"name": name, "result": "pass", "evidence": {}}
    fn.__name__ = name
    return fn


def _repeat_recording(name, tmp_path, monkeypatch):
    monkeypatch.setattr(S, "FRESH_SETTLE_S", 0)
    env = FakeEnv()
    order = []
    real_host, real_sleep = env.host, env.sleep
    env.host = lambda *w, **kw: (order.append(w[0]), real_host(*w, **kw))[1]
    env.sleep = lambda s: (order.append(("sleep", s)), real_sleep(s))[1]

    def run(env, f, limit=None):
        order.append("run")
        return f(env)
    S.repeat(env, _named_fn(name), tmp_path / "x.json", runs=3, run=run)
    return order


def test_types_capture_waits_out_warmup_once(tmp_path, monkeypatch):
    order = _repeat_recording("types_capture", tmp_path, monkeypatch)
    assert order == ["agent", ("sleep", 0), ("sleep", S.AGENT_WARMUP_S), "run", "run", "run"]
    assert S.AGENT_WARMUP_S == 1800


def test_lock_capture_still_fresh_each_run(tmp_path, monkeypatch):
    order = _repeat_recording("lock_capture", tmp_path, monkeypatch)
    assert order == ["agent", ("sleep", 0), "run"] * 3
    assert ("sleep", S.AGENT_WARMUP_S) not in order


def test_repeat_passes_stage2_limits_long_enough_for_guards_hold(tmp_path):
    seen = {}
    fn = lambda env: {"name": "guards_hold", "result": "pass", "evidence": {}}
    fn.__name__ = "guards_hold"

    def run(env, f, limit=None):
        seen["limit"] = limit
        return f(env)
    S.repeat(FakeEnv(), fn, tmp_path / "g.json", runs=1, run=run)
    need = S.FRESH_SETTLE_S + S.STORMS * (S.STORM_S + S.STORM_GAP_S) + S.COOLDOWN_S + S.STORM_S
    assert seen["limit"] >= need + 300


def test_guards_hold_never_restarts_inside(monkeypatch):
    """repeat() gives it a fresh budget; a restart inside makes PMM miss a scrape and softens the run to inconclusive."""
    monkeypatch.setattr(S, "_edges", lambda env, a, b: ([], []))
    env = _rules_env()
    env.connect_pmm = lambda: type("C", (), {"close": lambda self: None})()
    S.guards_hold(env)
    assert ("agent", "restart") not in env.calls


def test_guards_hold_checks_the_connection_guard_before_the_storms_use_the_budget(monkeypatch):
    """Rate and Cooldown would block first after the storms and hide the connection guard."""
    monkeypatch.setattr(S, "_edges", lambda env, a, b: ([], []))
    env = _rules_env()
    order = []
    env.connect_pmm = lambda: (order.append("hold"), type("C", (), {"close": lambda self: order.append("release")})())[1]
    real_host = env.host
    env.host = lambda *w, **kw: (order.append(w[1]) if w[:1] == ("fault",) else None, real_host(*w, **kw))[1]
    S.guards_hold(env)
    first_lock = order.index("lock")
    assert order[0] == "hold" and "release" in order[:order.index("lock", first_lock + 1)], order
    assert order.count("lock") == S.STORMS + 1


def test_storm_time_is_taken_before_the_host_helper_returns(monkeypatch):
    """lab.sh starts the storm, then waits ~4 s before answering; a capture in that gap belongs to the storm."""
    monkeypatch.setattr(S, "FRESH_SETTLE_S", 0)
    env = FakeEnv()
    sent = {}
    real_host = env.host

    def host(*words, **kw):
        if words[:2] == ("fault", "lock"):
            sent["t"] = env.t
            env.t += 4
        return real_host(*words, **kw)
    env.host = host
    assert S._storm(env) == sent["t"]


# ---- off_is_off reads only samples from after its own start --------------------------------

def _off_env(fresh_atc, atcdir="absent"):
    def over_time(t):
        return series(3) if fresh_atc else []
    env = FakeEnv({"atc_mode": [], "count_over_time": over_time, 'count({__name__=~"atc_.*"})': series(54)})
    real_host = env.host

    def host(*words, **kw):
        if words == ("atcdir",):
            if isinstance(atcdir, Exception):
                raise atcdir
            return atcdir
        return real_host(*words, **kw)
    env.host = host
    return env


def test_off_is_off_ignores_series_left_in_pmms_lookback():
    """The previous mode's last samples stay visible to an instant query for ~5 min; only fresh samples count."""
    env = _off_env(fresh_atc=False)
    t0 = env.t
    r = S.off_is_off(env)
    assert r["result"] == "pass", r
    assert env.t - t0 >= S.OFF_WINDOW_S + S.PMM_LAG_S


def test_off_is_off_fails_on_fresh_atc_samples():
    assert S.off_is_off(_off_env(fresh_atc=True))["result"] == "fail"


# ---- kill_tests: a burst must end on time, not at once -----------------------------------

def _server_kill_env(burst_until):
    """Burst active (per PMM) until wall time burst_until; storms answered; mode rules."""
    def active(t):
        return series(1 if t < burst_until else 0)
    return FakeEnv({"atc_mode": series(1, mode="rules"), "max_over_time(atc_burst_active": active})


def test_kill_passes_when_the_burst_ends_within_its_length_limit(monkeypatch):
    monkeypatch.setattr(S, "wait_healthy", lambda env, since=None: (True, {}, 0))
    monkeypatch.setattr(S, "KILLS", {"server": S.KILLS["server"]})
    monkeypatch.setattr(S, "burst_vmagents", lambda env: [])
    env = _server_kill_env(burst_until=T0 + 200)             # longer than the old 60 s settle, inside 5 min
    monkeypatch.setattr(S, "burst_vmagents", lambda env: [1] if env.t < T0 + 200 else [])
    r = S.kill_tests(env)
    assert r["result"] == "pass", r


def test_kill_fails_when_the_burst_outlives_its_length_limit(monkeypatch):
    monkeypatch.setattr(S, "wait_healthy", lambda env, since=None: (True, {}, 0))
    monkeypatch.setattr(S, "KILLS", {"server": S.KILLS["server"]})
    monkeypatch.setattr(S, "burst_vmagents", lambda env: [1])
    r = S.kill_tests(_server_kill_env(burst_until=T0 + 10_000))
    assert r["result"] == "fail", r


def test_off_is_off_fails_when_the_atc_data_dir_exists():
    assert S.off_is_off(_off_env(fresh_atc=False, atcdir="exists"))["result"] == "fail"


def test_off_is_off_is_inconclusive_when_the_data_dir_cannot_be_checked():
    from spike.labenv import HostError
    assert S.off_is_off(_off_env(fresh_atc=False, atcdir=HostError("no answer")))["result"] == "inconclusive"
    assert S.off_is_off(_off_env(fresh_atc=False, atcdir="garbled"))["result"] == "inconclusive"


# ---- review fixes: no evidence is never a pass ---------------------------------------------

def test_burst_state_reads_only_landed_samples_after_since():
    env = FakeEnv({"max_over_time(atc_burst_active": series(0)})
    since = env.t - 100
    assert S._burst_state(env, since) == 0
    expr, at = env.queries[-1]
    assert at == env.t - S.PMM_LAG_S
    assert f"[{int(at - since)}s]" in expr


def test_burst_state_is_unknown_without_samples():
    env = FakeEnv()
    assert S._burst_state(env, env.t - 100) is None
    assert S._burst_state(env, env.t) is None             # nothing can have landed yet


def _kill_env(burst_until, after):
    """atc_burst_active 1 until burst_until; after it, `after` (a list of series, or [] for no samples)."""
    def active(t):
        return series(1) if t < burst_until else after
    return FakeEnv({"atc_mode": series(1, mode="rules"), "max_over_time(atc_burst_active": active})


def test_kill_is_inconclusive_when_no_burst_sample_lands_after_the_kill(monkeypatch):
    monkeypatch.setattr(S, "wait_healthy", lambda env, since=None: (True, {}, 0))
    monkeypatch.setattr(S, "KILLS", {"vmagent": lambda env: None})
    monkeypatch.setattr(S, "FRESH_SETTLE_S", 0)
    monkeypatch.setattr(S, "burst_vmagents", lambda env: [1])
    r = S.kill_tests(_kill_env(burst_until=T0 + 120, after=[]))
    assert r["result"] == "inconclusive", r


def test_kill_needs_a_burst_seen_in_landed_data_before_the_kill(monkeypatch):
    monkeypatch.setattr(S, "wait_healthy", lambda env, since=None: (True, {}, 0))
    monkeypatch.setattr(S, "KILLS", {"vmagent": lambda env: None})
    monkeypatch.setattr(S, "FRESH_SETTLE_S", 0)
    monkeypatch.setattr(S, "burst_vmagents", lambda env: [1])
    r = S.kill_tests(_kill_env(burst_until=T0, after=series(0)))      # never on
    assert r["result"] == "inconclusive", r


def test_judge_capture_without_burst_data_or_incident_info_is_inconclusive():
    inc = {"start": T0 + 1, "type": "locks", "cause": "lock_contention"}
    assert S.judge_capture(T0, inc, None, 5)["result"] == "inconclusive"
    assert S.judge_capture(T0, {"start": T0 + 1, "type": None, "cause": None}, True, 5)["result"] == "inconclusive"


def test_lock_capture_reads_the_new_incidents_own_info():
    """The previous run's lock_contention info stays in PMM's lookback; only the new id's info counts."""
    fault_at = {}

    def started(t):
        return series(fault_at["t"] + 2, id="lab-mysql-NEW") if fault_at else []
    env = FakeEnv({
        "atc_mode": series(1, mode="rules"),
        "atc_incident_start_timestamp_seconds": started,
        'atc_incident_info{id="lab-mysql-NEW"}': series(1, id="lab-mysql-NEW", type="errors", cause="error_spike"),
        "atc_incident_info": series(1, id="lab-mysql-OLD", type="locks", cause="lock_contention"),
        "max_over_time(atc_burst_active": series(1),
        "count(last_over_time(atc_burst_": series(14),
    })
    real_host = env.host

    def host(*words, **kw):
        if words[:2] == ("fault", "lock"):
            fault_at["t"] = env.t
        return real_host(*words, **kw)
    env.host = host
    r = S.lock_capture(env)
    assert r["result"] == "fail" and "errors" in r["evidence"]["reason"], r


def test_lock_capture_burst_evidence_starts_at_the_storm():
    env = FakeEnv({"atc_mode": series(1, mode="rules")})
    stamp = {}
    real_host = env.host

    def host(*words, **kw):
        if words[:2] == ("fault", "lock"):
            stamp["t"] = env.t
        return real_host(*words, **kw)
    env.host = host
    S.lock_capture(env)
    burst_q = [(e, a) for e, a in env.queries if "atc_burst" in e]
    assert burst_q
    for expr, at in burst_q:
        assert at is not None and at <= env.t - S.PMM_LAG_S + 1
        window = int(expr.split("[")[1].split("s]")[0])
        assert at - window >= stamp["t"] - 1, expr          # nothing from before this storm


def _conn_env(free, burst_after_restart, guard=1):
    """While connections are held: atc_connections=free, burst_active per burst_after_restart; else plenty free."""
    state = {"held": 0}
    env = FakeEnv({
        "atc_mode": series(1, mode="rules"),
        "atc_connections": lambda t: series(free) if state["held"] else series(9),
        "atc_guard_active": lambda t: series(guard) if state["held"] else series(0),
        "max_over_time(atc_burst_active": lambda t: series(burst_after_restart) if state["held"] else series(0),
    })

    def connect():
        state["held"] += 1

        class C:
            def close(self):
                state["held"] -= 1
        return C()
    env.connect_pmm = connect
    return env


@pytest.mark.parametrize("free,burst,guard,word", [
    (3, 0, 1, "pass"),
    (3, 1, 1, "fail"),            # a burst started with 3 free
    (6, 0, 1, "inconclusive"),    # holding connections did not get free below 4
    (3, 0, 0, "inconclusive"),    # no burst, but not the connection guard that blocked it
])
def test_guards_hold_connection_check(free, burst, guard, word, monkeypatch):
    monkeypatch.setattr(S, "_edges", lambda env, a, b: ([T0, T0 + 1300], [T0 + 120, T0 + 1500]))
    monkeypatch.setattr(S, "FRESH_SETTLE_S", 0)
    assert S.guards_hold(_conn_env(free, burst, guard))["result"] == word


def test_connection_check_reads_the_latest_free_count_not_the_highest(monkeypatch):
    """The window starts at the hold, so it can still hold the last sample from before it (run 1, 2026-12-10)."""
    monkeypatch.setattr(S, "_edges", lambda env, a, b: ([T0, T0 + 1300], [T0 + 120, T0 + 1500]))
    env = _conn_env(3, 0)
    S.guards_hold(env)
    free_queries = [q for q, _ in env.queries if "atc_connections" in q]
    assert free_queries and all("last_over_time" in q and "max_over_time" not in q for q in free_queries)


def test_judge_guards_unknown_connection_check_is_inconclusive():
    assert S.judge_guards([T0, T0 + 1300], [T0 + 120, T0 + 1500], 8, None)["result"] == "inconclusive"


def test_judge_shadow_counts_firings_not_samples():
    rules = [(T0 + 5 * i, 1.0 if i in (3, 4) else 0.0) for i in range(120)]
    r = S.judge_shadow(1, [T0 + 16], rules)
    assert r["result"] == "pass" and r["evidence"]["rules_fired"] == 2


# ---- PostgreSQL (--engine postgresql) ------------------------------------------------------

PG = "lab-pg-1"
PG_REPLICA = "lab-pg-replica-1"


def _types_steps(incident_for):
    """One step per PostgreSQL fault, 1000 s apart; incident_for(fault, cause, fault_at) gives its incidents."""
    steps = []
    for i, (fault, cause, service, due) in enumerate(S.PG_TYPES):
        at = T0 + 1000 * i
        steps.append({"fault": fault, "cause": cause, "service": service, "fault_at": at, "due_s": due,
                      "incidents": incident_for(fault, cause, at)})
    return steps


def _on_time(fault, cause, at):
    return [{"start": at + 30, "id": f"{fault}-1", "type": "x", "cause": cause}]


def test_pg_types_are_the_six_causes_in_order():
    assert [(c, s) for _f, c, s, _d in S.PG_TYPES] == [
        ("lock_contention", PG), ("connection_storm", PG), ("plan_regression", PG),
        ("long_transaction", PG), ("temp_files", PG), ("replication_lag", PG_REPLICA)]
    assert {c: d for _f, c, _s, d in S.PG_TYPES} == {
        "lock_contention": 120, "connection_storm": 120, "plan_regression": 120,
        "long_transaction": 420, "temp_files": 120, "replication_lag": 120}


def test_judge_types():
    assert S.judge_types(_types_steps(_on_time))["result"] == "pass"

    def missing_temp(fault, cause, at):
        return [] if fault == "temp" else _on_time(fault, cause, at)
    r = S.judge_types(_types_steps(missing_temp))
    assert r["result"] == "fail" and "temp" in r["evidence"]["reason"], r

    def wrong_conn(fault, cause, at):
        return [{"start": at + 5, "id": "c", "type": "unknown", "cause": "unknown"}] if fault == "conn" else _on_time(fault, cause, at)
    r = S.judge_types(_types_steps(wrong_conn))
    assert r["result"] == "fail" and "conn" in r["evidence"]["reason"] and "temp" not in r["evidence"]["reason"], r

    def late(fault, cause, at):
        return [{"start": at + 130, "id": "l", "type": "x", "cause": cause}] if fault == "replica" else _on_time(fault, cause, at)
    r = S.judge_types(_types_steps(late))
    assert r["result"] == "fail" and "replica" in r["evidence"]["reason"], r


def test_judge_types_gives_long_transaction_420_s():
    def at_400(fault, cause, at):
        return [{"start": at + 400, "id": "t", "type": "x", "cause": cause}] if fault == "idle_xact" else _on_time(fault, cause, at)
    assert S.judge_types(_types_steps(at_400))["result"] == "pass"

    def at_430(fault, cause, at):
        return [{"start": at + 430, "id": "t", "type": "x", "cause": cause}] if fault == "idle_xact" else _on_time(fault, cause, at)
    r = S.judge_types(_types_steps(at_430))
    assert r["result"] == "fail" and "idle_xact" in r["evidence"]["reason"], r


def test_judge_types_without_incident_info_is_inconclusive():
    def no_info(fault, cause, at):
        return [{"start": at + 5, "id": "n", "type": None, "cause": None}] if fault == "plan" else _on_time(fault, cause, at)
    assert S.judge_types(_types_steps(no_info))["result"] == "inconclusive"


def _pg_env(answers=None):
    env = FakeEnv({"atc_mode": series(1, mode="rules"), **(answers or {})})
    env.engine = S.ENGINES["postgresql"]
    return env


def test_engine_selects_service(monkeypatch):
    """--engine postgresql: lock_capture storms with `lab.sh pg fault lock 80` and reads lab-pg-1's series."""
    env = _pg_env()
    monkeypatch.setattr("spike.labenv.Env", lambda: env)
    ran = []

    def repeat(env_, fn, path, **kw):
        ran.append((fn.__name__, str(path)))
        return fn(env_)
    monkeypatch.setattr(S, "repeat", repeat)
    S.main(["--engine", "postgresql", "lock_capture"])
    assert [n for n, _p in ran] == ["lock_capture"]
    assert "stage2-pg" in ran[0][1]
    assert ("pg", "fault", "lock", "80") in env.calls and ("pg", "fault", "none") in env.calls
    assert not any(w[:1] == ("fault",) for w in env.calls), env.calls
    incident_q = [e for e, _a in env.queries if "atc_incident_start_timestamp_seconds" in e]
    assert incident_q and all(f'service_name="{PG}"' in e for e in incident_q), incident_q


def test_mysql_is_the_default_engine(monkeypatch):
    env = FakeEnv({"atc_mode": series(1, mode="rules")})
    monkeypatch.setattr("spike.labenv.Env", lambda: env)
    ran = []
    monkeypatch.setattr(S, "repeat", lambda env_, fn, path, **kw: (ran.append(str(path)), fn(env_))[1])
    S.main(["lock_capture"])
    assert ("fault", "lock", "200") in env.calls and ("fault", "none") in env.calls
    assert not any(w[:1] == ("pg",) for w in env.calls)
    assert ran[0].endswith("/stage2/lock_capture.json")
    assert not any("service_name" in e for e, _a in env.queries)


def test_engine_scenario_lists(monkeypatch):
    monkeypatch.setattr("spike.labenv.Env", lambda: FakeEnv())
    ran = []
    monkeypatch.setattr(S, "repeat", lambda env_, fn, path, **kw: (ran.append(fn.__name__), {"result": "pass"})[1])
    S.main(["--engine", "postgresql"])
    assert ran == ["lock_capture", "types_capture", "up_unchanged", "guards_hold", "kill_tests", "off_is_off"]
    ran.clear()
    S.main([])
    assert ran == ["lock_capture", "up_unchanged", "guards_hold", "kill_tests", "shadow_logs", "off_is_off"]


@pytest.mark.parametrize("argv,word", [
    (["--engine", "postgresql", "shadow_logs"], "shadow_logs"),
    (["types_capture"], "types_capture"),
    (["--engine", "oracle"], "oracle"),
])
def test_scenarios_of_another_engine_are_refused(argv, word, capsys):
    with pytest.raises(SystemExit) as e:
        S.main(argv)
    assert e.value.code == 2 and word in capsys.readouterr().err


def _types_env(cause_for=None, start_after=20):
    """Each fault's incident starts start_after s after the fault, on the fault's service, with cause_for(fault)."""
    faults = []
    env = _pg_env()
    by_fault = {f: (c, s) for f, c, s, _d in S.PG_TYPES}
    cause_for = cause_for or (lambda f: by_fault[f][0])

    def starts(t):
        out = []
        for i, (fault, at) in enumerate(faults):
            if t >= at + start_after:
                out += series(at + start_after, id=f"inc-{i}", service_name=by_fault[fault][1])
        return out

    real_query = env.query

    def query(expr, at=None):
        if expr.startswith("atc_incident_info{"):
            inc = expr.split('id="')[1].split('"')[0]
            fault = faults[int(inc.split("-")[1])][0]
            return series(1, id=inc, type="x", cause=cause_for(fault))
        if "atc_incident_start_timestamp_seconds" in expr:
            svc = expr.split('service_name="')[1].split('"')[0]
            return [s for s in starts(env.t) if s["metric"]["service_name"] == svc]
        return real_query(expr, at)
    env.query = query
    real_host = env.host

    def host(*words, **kw):
        if words[:2] == ("pg", "fault") and words[2] != "none":
            faults.append((words[2], env.t))
        return real_host(*words, **kw)
    env.host = host
    return env


def test_types_capture_runs_each_fault_alone_with_a_calm_gap():
    env = _types_env()
    r = S.types_capture(env)
    assert r["result"] == "pass", r
    pg = [w for w in env.calls if w[:1] == ("pg",)]
    faults = [w[2] for w in pg if w[1] == "fault" and w[2] != "none"]
    assert faults == [f for f, _c, _s, _d in S.PG_TYPES]
    fault_words = [w for w in pg if w[1] == "fault"]
    for i, w in enumerate(fault_words):
        if w[2] != "none":
            assert fault_words[i + 1] == ("pg", "fault", "none"), fault_words
    assert pg[0][:2] == ("pg", "load") and pg[-1] == ("pg", "load", "stop"), pg


def test_types_capture_has_no_calm_gap_after_the_last_fault(monkeypatch):
    env = _types_env()
    gaps = []
    real_sleep = env.sleep
    monkeypatch.setattr(env, "sleep", lambda s: (gaps.append(s) if s == S.STORM_GAP_S else None, real_sleep(s))[1])
    S.types_capture(env)
    assert len(gaps) == len(S.PG_TYPES) - 1


def test_pg_lock_capture_counts_only_lab_pg_1s_burst_series():
    env = _pg_env()
    S.lock_capture(env)
    burst = [e for e, _a in env.queries if "atc_burst_pg_" in e]
    assert burst and all(f'service_name="{PG}"' in e for e in burst), burst


def test_types_capture_names_the_fault_with_the_wrong_cause():
    env = _types_env(cause_for=lambda f: "unknown" if f == "temp" else dict(
        (x[0], x[1]) for x in S.PG_TYPES)[f])
    r = S.types_capture(env)
    assert r["result"] == "fail" and "temp" in r["evidence"]["reason"], r
    assert env.calls[-1] == ("pg", "load", "stop")


def test_types_capture_needs_rules_mode():
    env = _pg_env({"atc_mode": series(1, mode="off")})
    assert S.types_capture(env)["result"] == "inconclusive"
    assert not env.calls


def test_pg_kill_tests_kill_postgresql_not_mysql(monkeypatch):
    monkeypatch.setattr(S, "wait_healthy", lambda env, since=None: (True, {}, 0))
    monkeypatch.setattr(S, "burst_vmagents", lambda env: [])
    env = _pg_env()
    r = S.kill_tests(env)
    assert [c["name"] for c in r["evidence"]["cases"]] == ["kill_pmm_agent", "kill_vmagent", "kill_postgresql", "kill_server"]
    assert ("pg", "kill") in env.calls and ("pg", "start") in env.calls
    assert not any(w[:1] == ("mysql",) for w in env.calls)


def _pg_conn_env(free_before, free_during, burst, guard):
    """The conn fault holds sessions: while it runs atc_connections reads free_during, else free_before."""
    state = {"on": False}
    env = _pg_env({
        "atc_connections": lambda t: series(free_during if state["on"] else free_before),
        "atc_guard_active": lambda t: series(guard if state["on"] else 0),
        "max_over_time(atc_burst_active": lambda t: series(burst if state["on"] else 0),
    })
    real_host = env.host

    def host(*words, **kw):
        if words[:2] == ("pg", "fault"):
            state["on"] = words[2] == "conn"
        return real_host(*words, **kw)
    env.host = host
    return env


@pytest.mark.parametrize("free_during,burst,guard,word", [
    (2, 0, 1, True),
    (2, 1, 1, False),           # a burst started with 2 free
    (6, 0, 1, None),            # the conn fault did not get free below 4
    (2, 0, 0, None),            # no burst, but not the connection guard that blocked it
])
def test_pg_connection_guard_check_uses_the_conn_fault(free_during, burst, guard, word):
    env = _pg_conn_env(free_before=90, free_during=free_during, burst=burst, guard=guard)
    assert S._connection_guard_blocks(env) is word
    conn = [w for w in env.calls if w[:3] == ("pg", "fault", "conn")]
    assert conn == [("pg", "fault", "conn", str(90 - S.FREE_FOR_BLOCK + 1))], env.calls
    assert env.calls[-1] == ("pg", "fault", "none")


def test_pg_connection_guard_check_reads_only_the_faults_window():
    """The conn fault's sessions end after STORM_S; a burst after that is allowed and must not count."""
    env = _pg_conn_env(free_before=90, free_during=2, burst=0, guard=1)
    sent = {}
    real_host = env.host

    def host(*words, **kw):
        if words[:3] == ("pg", "fault", "conn"):
            sent["t"] = env.t
        return real_host(*words, **kw)
    env.host = host
    S._connection_guard_blocks(env)
    end = sent["t"] + S.STORM_S - 5
    for metric, width in (("atc_burst_active", S.STORM_S - 5), ("atc_guard_active", S.STORM_S - 5),
                          ("max_over_time(atc_connections", S.STORM_S - 20)):
        reads = [(e, a) for e, a in env.queries if metric in e]
        assert reads, metric
        for expr, at in reads:
            assert at == end and f"[{width}s]" in expr and f'service_name="{PG}"' in expr, (expr, at)


def test_pg_connection_guard_check_without_a_free_count_runs_no_fault():
    env = _pg_env()
    assert S._connection_guard_blocks(env) is None
    assert not any(w[:3] == ("pg", "fault", "conn") for w in env.calls)
