"""C3 redesign (design spec section 17): calibrated stable rate, quiet-host gate, unstable tool-off runs void a pair."""
import json

import pytest
from test_overhead import Lab, pair

from spike import overhead as O
from spike import scenarios as S


def stats(median=100.0, p90=150.0, tps=300.0, n=500):
    return f"median={median} p90={p90} tps={tps} n={n}"


# --- stability ---

def test_stable_needs_the_rate_and_a_steady_p99():
    assert O.stable({"median": 100.0, "p90": 300.0, "tps": 98.0, "n": 500}, target_tps=100)
    assert not O.stable({"median": 100.0, "p90": 301.0, "tps": 99.0, "n": 500}, target_tps=100)     # p90 over 3x median
    assert not O.stable({"median": 100.0, "p90": 120.0, "tps": 97.9, "n": 500}, target_tps=100)    # fell behind


def test_stable_needs_enough_seconds():
    assert not O.stable({"median": 100.0, "p90": 120.0, "tps": 100.0, "n": 59}, target_tps=100)


def test_read_stats_parses_the_broker_answer():
    assert O.read_stats_text(stats(99.3, 2880.0, 326.0, 352)) == {"median": 99.3, "p90": 2880.0, "tps": 326.0, "n": 352}


def test_read_stats_refuses_garbage():
    with pytest.raises(O.OverheadError, match="no load statistics"):
        O.read_stats_text("median=1")


# --- the fake lab for calibration and v2 runs ---

class C3Lab(Lab):
    """Load answers depend on the asked rate: stable up to `knee` tps, unstable above."""

    def __init__(self, knee=500.0):
        super().__init__()
        self.knee = knee
        self.rate = None
        self.loads = [2.0, 2.0, 2.0]
        self.quiet_after = 0           # calls to loadavg before the host is quiet
        self.load_calls = 0
        self.unstable_runs = set()     # runs_started values whose answers are unstable

    def host(self, *words, timeout=60, pump=None):
        if words[0] == "load_rate":
            self.host_calls.append(words)
            self.rate = float(words[1])
            self.runs_started += 1
            self.running = True
            return f"load {words[1]} tps"
        if words[0] == "loadstats":
            self.host_calls.append(words)
            if self.rate > self.knee or self.runs_started in self.unstable_runs:
                return stats(100.0, 5000.0, self.rate * 0.9)
            return stats(25.0, 40.0, self.rate)
        if words[0] == "loadp99":
            self.host_calls.append(words)
            return f"median={self.p99} n=500"
        return super().host(*words, timeout=timeout, pump=pump)

    def loadavg(self):
        self.load_calls += 1
        return [2.0, 2.0, 2.0] if self.load_calls > self.quiet_after else [30.0, 30.0, 30.0]


@pytest.fixture
def c3(tmp_path):
    return C3Lab(), tmp_path


# --- calibration ---

def test_calibration_finds_the_highest_stable_step(c3):
    env, d = c3
    res = O.calibrate(env, closed_loop_tps=1000.0, path=d / "stable_rate.json", step_s=5)
    assert res["stable_tps"] == 500.0                                    # 50% stable, 60% not
    assert [s["target_tps"] for s in res["steps"]] == [200.0, 300.0, 400.0, 500.0, 600.0]
    assert json.loads((d / "stable_rate.json").read_text())["stable_tps"] == 500.0
    assert env.running is False                                          # the load is stopped after each step


def test_calibration_with_no_stable_step_refuses(c3):
    env, d = c3
    env.knee = 10.0
    with pytest.raises(O.OverheadError, match="no stable rate"):
        O.calibrate(env, closed_loop_tps=1000.0, path=d / "stable_rate.json", step_s=5)


def test_calibration_waits_for_a_quiet_host(c3):
    env, d = c3
    env.quiet_after = 3
    O.calibrate(env, closed_loop_tps=1000.0, path=d / "stable_rate.json", step_s=5)
    assert env.load_calls > 3


# --- quiet gate ---

def test_quiet_gate_waits_then_returns_the_load(c3):
    env, _ = c3
    env.quiet_after = 2
    assert O.wait_quiet(env) == [2.0, 2.0, 2.0]


def test_quiet_gate_gives_up_after_its_timeout(c3):
    env, _ = c3
    env.quiet_after = 10 ** 9
    with pytest.raises(O.OverheadError, match="host not quiet"):
        O.wait_quiet(env, timeout_s=120)


# --- v2 runs ---

def go2(c3, cond="30", pairs=1):
    env, d = c3
    (d / "stable_rate.json").write_text(json.dumps({"stable_tps": 500.0}))
    return O.overhead(cond, pairs, env=env, path=d / "overhead-c3v2.json", minutes=1, settle_s=2,
                      stable_path=d / "stable_rate.json")


def test_v2_asks_a_share_of_the_stable_rate(c3):
    env, _ = c3
    go2(c3, "70")
    assert [c for c in env.host_calls if c[0] == "load_rate"][0] == ("load_rate", "350")


def test_v2_records_stability_of_each_run(c3):
    env, d = c3
    go2(c3)
    run = json.loads((d / "overhead-c3v2.json").read_text())["conditions"]["30"]["runs"][0]
    assert run["target_tps"] == 150 and run["stable"] is True
    assert set(run["load_stats"]) == {"median", "p90", "tps", "n"}


def test_v2_without_a_calibration_refuses(c3):
    env, d = c3
    with pytest.raises(O.OverheadError, match="calibrate first"):
        O.overhead("30", 1, env=env, path=d / "o.json", minutes=1, settle_s=2, stable_path=d / "missing.json")


def test_v2_waits_for_quiet_before_each_run(c3):
    env, _ = c3
    env.quiet_after = 4
    go2(c3)
    assert env.load_calls > 4


# --- judging ---

def unstable(runs_, pair_no, arm):
    for r in runs_:
        if r["pair"] == pair_no and r["arm"] == arm:
            r["stable"] = False
    return runs_


def stable_runs(n):
    out = [r for i in range(n) for r in pair(i, off=100.0 + i, on=100.0 + i)]
    for r in out:
        r["stable"] = True
    return out


def test_an_unstable_off_run_voids_its_pair():
    res = O.evaluate("30", unstable(stable_runs(9), 3, "off"))
    assert res["pairs_measured"] == 8 and res["pairs_void_unstable"] == [3]


def test_an_unstable_on_run_still_counts():
    res = O.evaluate("30", unstable(stable_runs(8), 3, "on"))
    assert res["pairs_measured"] == 8 and res["pairs_void_unstable"] == []


def test_old_runs_without_a_stability_mark_are_judged_as_before():
    res = O.evaluate("30", [r for i in range(8) for r in pair(i)])
    assert res["pairs_measured"] == 8 and res["pairs_void_unstable"] == []


def test_cli_calibrate(monkeypatch):
    seen = []
    monkeypatch.setattr(O, "calibrate", lambda env, **kw: seen.append(kw) or {"stable_tps": 1.0})
    monkeypatch.setattr(S, "Env", lambda: object())
    assert S.main(["calibrate", "--closed-loop-tps", "1091"]) == 0
    assert seen[0]["closed_loop_tps"] == 1091.0


# --- runs interrupted by a host sleep ---

def test_v2_records_the_run_window_in_wall_seconds(c3):
    env, d = c3
    go2(c3)
    run = json.loads((d / "overhead-c3v2.json").read_text())["conditions"]["30"]["runs"][0]
    assert run["window_s"] == pytest.approx(60, abs=5)


def test_a_run_much_longer_than_planned_voids_its_pair():
    runs_ = stable_runs(9)
    for r in runs_:
        r["run_s"], r["window_s"] = 600, 605.0
    runs_[3]["window_s"] = 55060.0
    runs_[3]["missed"] = {"job_hr": 11012}
    res = O.evaluate("30", runs_)
    assert res["pairs_interrupted"] == [1]
    assert 1 in res["pairs_excluded"] and res["pairs_measured"] == 8
    assert res["missed_result"] == "pass"


def test_a_run_within_the_slack_still_counts():
    runs_ = stable_runs(8)
    for r in runs_:
        r["run_s"], r["window_s"] = 600, 600.0 + O.WINDOW_SLACK_S
    res = O.evaluate("30", runs_)
    assert res["pairs_interrupted"] == [] and res["pairs_measured"] == 8
