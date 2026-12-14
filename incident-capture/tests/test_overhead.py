"""Overhead run: the judgement of paired runs, the driver around a fake lab, resume, and the load-p99 broker request."""
import json
import subprocess

import pytest
from test_scenarios import FakeEnv

from spike import overhead as O
from spike import scenarios as S


def pair(i, off=100.0, on=100.0, missed_off=0, missed_on=0, stops=("expired",), healthy=True, down_off=0, down_on=0, cleanup=()):
    def run(arm, p99, missed):
        return {"pair": i, "arm": arm, "p99_median_ms": p99, "missed": {"job_hr": missed}, "healthy_before": healthy,
                "down": {"job_hr": down_on if arm == "on" else down_off}, "cleanup_failed": list(cleanup),
                "burst_stops": list(stops) if arm == "on" else []}
    return [run("off", off, missed_off), run("on", on, missed_on)]


def runs(n, **kw):
    return [r for i in range(n) for r in pair(i, **kw)]


def jitter(n, base=100.0, pct=0.0):
    return [r for i in range(n) for r in pair(i, off=base + i, on=(base + i) * (1 + pct / 100))]


def test_no_change_over_ten_pairs_passes():
    res = O.evaluate("30", jitter(10, pct=0.1))
    assert res["result"] == "pass" and res["pairs_measured"] == 10 and res["limit"] == 0.02


def test_a_clear_rise_over_the_limit_fails():
    assert O.evaluate("70", jitter(10, pct=10.0))["result"] == "fail"


def test_straddling_the_limit_is_inconclusive():
    data = [r for i in range(10) for r in pair(i, off=100.0, on=100.0 + (3.0 if i % 2 else 0.0))]
    assert O.evaluate("30", data)["result"] == "inconclusive"


def test_lock_allows_five_percent():
    data = jitter(10, pct=3.0)
    assert O.evaluate("lock", data)["result"] == "pass"
    assert O.evaluate("30", data)["result"] == "fail"


def test_five_pairs_can_never_pass():
    res = O.evaluate("30", jitter(5, pct=0.0))
    assert res["result"] == "inconclusive" and res["pairs_measured"] == 5
    assert "at least 8" in res["reason"]


def test_an_extra_missed_scrape_fails_even_with_few_pairs():
    data = runs(2) + pair(2, missed_on=1)
    res = O.evaluate("30", data)
    assert res["result"] == "fail" and res["extra_missed_scrapes"] == 1


def test_a_miss_in_both_arms_is_no_extra_miss():
    res = O.evaluate("30", [r for i in range(10) for r in pair(i, off=100 + i, on=100 + i, missed_off=1, missed_on=1)])
    assert res["extra_missed_scrapes"] == 0 and res["result"] == "pass"


def test_a_scrape_that_ran_and_failed_only_with_the_tool_fails():
    res = O.evaluate("30", runs(2) + pair(2, down_on=2))
    assert res["result"] == "fail" and res["extra_down_scrapes"] == 2 and res["missed_result"] == "fail"


def test_down_in_both_arms_is_not_extra():
    res = O.evaluate("30", [r for i in range(10) for r in pair(i, off=100 + i, on=100 + i, down_off=1, down_on=1)])
    assert res["extra_down_scrapes"] == 0 and res["result"] == "pass"


def test_a_pair_with_a_failed_cleanup_is_left_out():
    res = O.evaluate("30", jitter(9) + pair(9, cleanup=["load_stop: boom"]))
    assert res["pairs_measured"] == 9 and res["pairs_excluded"] == [9]


def test_a_burst_that_did_not_expire_is_not_a_pass():
    data = jitter(9) + pair(9, stops=("memory guard",))
    res = O.evaluate("30", data)
    assert res["result"] == "inconclusive" and "end on time" in res["reason"]


def test_a_pair_that_began_unhealthy_is_left_out_and_listed():
    data = jitter(9) + pair(9, healthy=False)
    res = O.evaluate("30", data)
    assert res["pairs_measured"] == 9 and res["pairs_excluded"] == [9]


def test_half_a_pair_is_not_measured():
    res = O.evaluate("30", jitter(9) + [pair(9)[0]])
    assert res["pairs_measured"] == 9


def test_no_runs_is_not_run():
    assert O.evaluate("30", [])["result"] == "not run"


def test_unknown_condition_is_refused():
    with pytest.raises(ValueError):
        O.overhead("50", env=FakeEnv())


# --- the driver ---

class Lab(FakeEnv):
    def __init__(self):
        super().__init__()
        self.p99 = 25.0
        self.cpu = 0.0
        self.fail_on_run = None
        self.runs_started = 0
        self.running = False
        self.stop_error = None

    def host(self, *words, timeout=60, pump=None):
        if words[0] == "loadp99":
            self.host_calls.append(words)
            if self.fail_on_run is not None and self.runs_started == self.fail_on_run:
                raise S.HostError("host helper failed at 'loadp99'")
            return f"median={self.p99} n=500"
        if words[0] in ("load_stop", "fault") and words[-1] != "lock" and self.stop_error and self.running:
            raise S.HostError(f"host helper failed at {words[0]!r}")
        if words[0] == "load_running":
            if not self.running:
                raise S.HostError("host helper failed at 'load_running'")
            return "running"
        if words[0] == "load":
            self.runs_started += 1
            self.running = True
        if words[0] == "load_stop":
            self.running = False
        return super().host(*words, timeout=timeout, pump=pump)

    def cpu_seconds(self, pid):
        self.cpu += 0.5
        return self.cpu

    def root(self, sql):
        return super().root(sql)


@pytest.fixture
def lab(tmp_path):
    return Lab(), tmp_path / "overhead.json"


def go(lab, cond="30", pairs=1, **kw):
    env, path = lab
    return O.overhead(cond, pairs, env=env, path=path, minutes=1, settle_s=2, **kw)


def calls(env, word):
    return [c for c in env.host_calls if c[0] == word]


def test_one_pair_makes_an_off_and_an_on_run(lab):
    env, path = lab
    res = go(lab)
    doc = json.loads(path.read_text())
    runs_ = doc["conditions"]["30"]["runs"]
    assert [(r["pair"], r["arm"]) for r in runs_] == [(0, "off"), (0, "on")]
    assert res["pairs_measured"] == 1 and env.begins == 1
    assert calls(env, "load")[0] == ("load", "30") and calls(env, "load_stop")


def test_order_alternates_between_pairs(lab):
    go(lab, pairs=2)
    runs_ = json.loads(lab[1].read_text())["conditions"]["30"]["runs"]
    assert [r["arm"] for r in runs_] == ["off", "on", "on", "off"]


def test_the_on_run_has_a_locks_burst_from_minute_three_scaled(lab):
    env, _ = lab
    go(lab)
    assert env.begins == 1 and len(env.burst_windows) == 1
    start, end = env.burst_windows[0]
    assert end - start <= 300


def test_the_lock_condition_runs_the_fault_and_removes_it(lab):
    env, _ = lab
    go(lab, "lock")
    assert ("fault", "lock", str(O.LOCK_SESSIONS)) in env.host_calls and ("fault", "none") in env.host_calls
    assert calls(env, "load")[0] == ("load", str(O.LOAD_PERCENT["lock"]))


def test_each_run_is_saved_before_the_next(lab):
    env, path = lab
    env.fail_on_run = 2
    with pytest.raises(S.HostError):
        go(lab)
    runs_ = json.loads(path.read_text())["conditions"]["30"]["runs"]
    assert [r["arm"] for r in runs_] == ["off"]
    assert calls(env, "load_stop")                          # the load is stopped on the way out


def test_resume_does_not_redo_finished_runs(lab):
    env, path = lab
    env.fail_on_run = 2
    with pytest.raises(S.HostError):
        go(lab)
    env.fail_on_run = None
    before = env.runs_started
    go(lab)
    assert env.runs_started - before == 1
    assert len(json.loads(path.read_text())["conditions"]["30"]["runs"]) == 2


def test_more_pairs_extend_a_finished_result(lab):
    env, path = lab
    go(lab, pairs=2)
    started = env.runs_started
    res = go(lab, pairs=3)
    assert env.runs_started - started == 2 and res["pairs_measured"] == 3


def test_the_record_holds_the_numbers_the_brief_asks_for(lab):
    go(lab)
    on = json.loads(lab[1].read_text())["conditions"]["30"]["runs"][1]
    for key in ("p99_median_ms", "p99_samples", "missed", "own_db_s", "estimated_db_s", "tool_cpu_s", "pmm_vmagent_cpu_s",
                "burst_stops", "host_load", "started", "healthy_before"):
        assert key in on


def test_a_password_is_never_written(lab):
    env, path = lab
    env.secret_values = ["hunter2"]
    env.p99 = 25.0
    go(lab)
    assert "hunter2" not in path.read_text()


def test_missing_load_p99_is_an_error_not_a_zero(lab):
    env, _ = lab
    env.p99 = None
    with pytest.raises(O.OverheadError):
        go(lab)


def test_a_failed_cleanup_is_recorded_printed_and_stops_the_next_run(lab, capsys):
    env, path = lab
    env.stop_error = True
    with pytest.raises(O.OverheadError, match="not clean"):
        go(lab, pairs=1)
    runs_ = json.loads(path.read_text())["conditions"]["30"]["runs"]
    assert len(runs_) == 1 and runs_[0]["cleanup_failed"]
    assert "cleanup" in capsys.readouterr().err
    assert env.runs_started == 1                            # the second run never started its load


def test_the_next_run_starts_once_the_lab_is_confirmed_clean(lab):
    env, path = lab
    env.stop_error = True
    with pytest.raises(O.OverheadError):
        go(lab)
    env.stop_error = None
    go(lab)
    runs_ = json.loads(path.read_text())["conditions"]["30"]["runs"]
    assert [r["arm"] for r in runs_] == ["off", "on"] and runs_[0]["cleanup_failed"] and not runs_[1]["cleanup_failed"]


def test_a_load_that_is_still_running_is_not_clean(lab):
    env, _ = lab
    env.running = True
    env.stop_error = None
    orig = env.host

    def stubborn(*words, **kw):                             # load_stop answers but the load stays
        if words[0] == "load_stop":
            return "stopped"
        return orig(*words, **kw)
    env.host = stubborn
    with pytest.raises(O.OverheadError, match="not clean"):
        go(lab)


def test_cli_passes_pairs_and_minutes(monkeypatch):
    seen = []
    monkeypatch.setattr(O, "overhead", lambda cond, pairs=10, **kw: seen.append((cond, pairs, kw.get("minutes"))) or {"result": "x"})
    monkeypatch.setattr(S, "Env", lambda: object())
    assert S.main(["overhead", "30", "lock", "--pairs", "1", "--minutes", "1"]) == 0
    assert seen == [("30", 1, 1), ("lock", 1, 1)]


def test_cli_defaults_to_all_conditions_ten_pairs_ten_minutes(monkeypatch):
    seen = []
    monkeypatch.setattr(O, "overhead", lambda cond, pairs=10, **kw: seen.append((cond, pairs, kw.get("minutes"))) or {"result": "x"})
    monkeypatch.setattr(S, "Env", lambda: object())
    S.main(["overhead"])
    assert seen == [("30", 10, 10), ("70", 10, 10), ("lock", 10, 10)]


def test_a_straddling_interval_with_a_late_burst_names_both_reasons():
    data = [r for i in range(9) for r in pair(i, off=100.0, on=100.0 + (3.0 if i % 2 else 0.0))] + pair(9, stops=("memory guard",))
    res = O.evaluate("30", data)
    assert res["result"] == "inconclusive"
    assert "straddles" in res["reason"] and "end on time" in res["reason"] and "no pair" not in res["reason"]
