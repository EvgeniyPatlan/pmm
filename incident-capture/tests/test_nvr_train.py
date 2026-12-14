import json

import numpy as np
import pytest

from nvr import data, freeze, train, tune
from nvr.features import N_BASE, SIGNALS
from nvr.truth import Incident

RUN = SIGNALS.index("Threads_running")


def toy_service(svc="db1", n=7200, seed=0, lead=25):
    """A ratio rises `lead` seconds before each label, for 40 s; labels every ~10 min."""
    rng = np.random.default_rng(seed)
    t = np.arange(n, dtype=float) + 1_000_000
    X = np.ones((n, N_BASE), dtype=np.float32)
    X[:, len(SIGNALS):] = 0.0
    X[:, :len(SIGNALS)] += rng.normal(0, 0.05, size=(n, len(SIGNALS))).astype(np.float32)
    labels = []
    for s in range(700, n - 200, 600):
        X[s - lead:s + 40, RUN] = 6.0
        labels.append(Incident(svc, int(t[s]), int(t[s + 30])))
    # harmless rises with no label
    for s in range(1000, n - 200, 1200):
        X[s:s + 4, RUN] = 3.0
    return data.ServiceData(svc=svc, run="toy", t=t, X=X, missing=np.zeros(n, dtype=bool), labels=labels, kinds={})


def test_test_set_refused_without_matching_freeze(tmp_path, monkeypatch):
    monkeypatch.setattr(data, "RESULTS", tmp_path)
    (tmp_path / "test").mkdir()
    with pytest.raises(data.Refused):
        data.load_set("test")
    art = tmp_path / "frozen" / "a.json"
    art.parent.mkdir()
    art.write_text("{}")
    freeze.write_freeze(tmp_path, [art], verdict="v", extra={})
    data.load_set("test")  # matching hashes: allowed (empty set is fine)
    art.write_text('{"changed": 1}')
    with pytest.raises(data.Refused):
        data.load_set("test")


def _frozen(tmp_path, monkeypatch):
    code = tmp_path / "code"
    code.mkdir()
    (code / "m.py").write_text("x = 1\n")
    monkeypatch.setattr(data, "RESULTS", tmp_path / "res")
    monkeypatch.setattr(data, "CODE_DIR", code)
    art = tmp_path / "res" / "frozen" / "a.json"
    art.parent.mkdir(parents=True)
    art.write_text("{}")
    freeze.write_freeze(data.RESULTS, [art], verdict="v", extra={})
    return code


def test_freeze_check_refuses_changed_code(tmp_path, monkeypatch):
    code = _frozen(tmp_path, monkeypatch)
    data.check_freeze()
    (code / "m.py").write_text("x = 2\n")
    with pytest.raises(data.Refused):
        data.check_freeze()


def test_loading_a_test_run_directly_needs_the_freeze(tmp_path, monkeypatch):
    _frozen(tmp_path, monkeypatch)
    run = data.RESULTS / "test2" / "r1"
    run.mkdir(parents=True)
    assert data.load_run(run) == []
    (data.RESULTS / "freeze.json").unlink()
    with pytest.raises(data.Refused):
        data.load_run(run)
    with pytest.raises(data.Refused):
        data.load_set("test2")


def test_dev_set_needs_no_freeze(tmp_path, monkeypatch):
    monkeypatch.setattr(data, "RESULTS", tmp_path)
    (tmp_path / "dev").mkdir()
    assert data.load_set("dev") == []


def test_classifier_learns_separable_toy():
    svc = toy_service()
    w, b = train.classifier([svc], steps=400)
    from nvr.policies import ClassifierPolicy
    hi = np.concatenate([svc.X[700], [0, 0]])
    lo = np.concatenate([svc.X[300], [0, 0]])
    pol = ClassifierPolicy(w, b, 0.5)
    assert pol.score(hi) > 0.7 and pol.score(lo) < 0.3


def test_dqn_learns_to_burst_on_toy_signal():
    svc = toy_service()
    nets = train.dqn([svc], seeds=1, passes=3)
    from nvr.policies import DQNPolicy
    from nvr.replay import replay
    res = replay(DQNPolicy(nets, 0.0), svc.t, svc.X, svc.missing, svc.labels, svc.svc)
    assert res.incidents > 5
    assert res.misses <= res.incidents // 3


def test_match_keeps_budget_within_10_percent():
    dev = [toy_service("db1", seed=1), toy_service("db2", seed=2)]
    from nvr.policies import RulesPolicy
    budget = tune.capture_seconds_per_hour(RulesPolicy(), dev)
    choice = tune.match_knob(lambda k: RulesPolicy({"scale": k}), np.linspace(0.3, 2.0, 18), dev, budget)
    if choice["matched"]:
        assert abs(choice["cost_s_per_h"] - budget) <= 0.1 * max(budget, 1.0)
    assert "knob" in choice and len(choice["trials"]) == 18


def test_freeze_records_verdict_and_hashes(tmp_path):
    art = tmp_path / "frozen" / "x.npz"
    art.parent.mkdir()
    art.write_bytes(b"abc")
    path = freeze.write_freeze(tmp_path, [art], verdict="PRIMARY", extra={"budget": 1.0})
    doc = json.loads(path.read_text())
    assert doc["verdict"] == "PRIMARY" and doc["extra"]["budget"] == 1.0
    assert list(doc["hashes"].values())[0] == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"


def test_match_refines_between_grid_points_when_the_curve_jumps(monkeypatch):
    # dev 2026-12-03: the network's false s/h went 2425 -> 294 between bias 0.1 and 0.2, budget 772
    from nvr.replay import Result

    def fake_evaluate(policy, services):
        k = policy
        r = Result(hours=1.0, incidents=10, misses=0, leads=[5])
        r.capture_s = 2500.0 if k < 0.15 else (300.0 if k >= 0.17 else 2500.0 - (k - 0.15) / 0.02 * 2200.0)
        return r
    monkeypatch.setattr(tune, "evaluate", fake_evaluate)
    choice = tune.match_knob(lambda k: k, [0.0, 0.1, 0.2, 0.3], services=[], budget=772.0)
    assert choice["matched"]
    assert 0.15 < choice["knob"] < 0.17
    assert abs(choice["cost_s_per_h"] - 772.0) <= 77.2


def _fake(table):
    from nvr.replay import Result

    def fake_evaluate(policy, services):
        cost, misses, lead = table[policy]
        return Result(hours=1.0, incidents=10, misses=misses, leads=[lead], capture_s=cost)
    return fake_evaluate


def test_match_prefers_fewest_misses_then_earliest_lead(monkeypatch):
    monkeypatch.setattr(tune, "evaluate", _fake({1: (1000.0, 3, 50), 2: (1020.0, 2, 10), 3: (990.0, 2, 20),
                                                  4: (3000.0, 0, 60)}))
    choice = tune.match_knob(lambda k: k, [1, 2, 3, 4], services=[], budget=1000.0)
    assert choice["matched"] and choice["knob"] == 3


def test_match_joint_tunes_the_inner_knob_for_each_outer_setting(monkeypatch):
    table = {("a", 0): (5000.0, 0, 60), ("a", 1): (1000.0, 4, 30), ("b", 0): (1000.0, 1, 20), ("b", 1): (200.0, 9, 0)}
    monkeypatch.setattr(tune, "evaluate", _fake(table))
    choice = tune.match_joint(lambda o, i: (o, i), ["a", "b"], [0, 1], services=[], budget=1000.0)
    assert choice["matched"] and choice["knob"] == ["b", 0] and len(choice["trials"]) == 4


def _one_incident(start=100, end=130, excluded=False, n=300):
    t = np.arange(n, dtype=float) + 1000
    X = np.ones((n, N_BASE), dtype=np.float32)
    inc = Incident("db1", 1000 + start, 1000 + end, excluded)
    return data.ServiceData(svc="db1", run="r", t=t, X=X, missing=np.zeros(n, dtype=bool), labels=[inc], kinds={})


def test_reward_pays_once_when_an_incident_is_first_served_with_earliness():
    rw = train.Rewards(_one_incident(), cost=0.0)
    got = [rw.step(k, open_at=1070.0, started=(k == 70)) for k in range(70, 200)]
    assert got[0] == pytest.approx(1.5 + train.R_SWITCH)  # lead 30 s -> 1 + 30/60, paid once, at the start
    assert all(r == 0 for r in got[1:])


def test_lead_reward_is_capped_and_late_captures_still_beat_a_miss():
    early = train.Rewards(_one_incident(), cost=0.0)
    assert sum(early.step(k, open_at=900.0, started=False) for k in range(40, 60)) == pytest.approx(2.0)
    late = train.Rewards(_one_incident(), cost=0.0)
    assert sum(late.step(k, open_at=1130.0, started=False) for k in range(130, 140)) == pytest.approx(0.5)


def test_unserved_incident_costs_one_at_its_end_and_capture_seconds_cost():
    rw = train.Rewards(_one_incident(), cost=0.01)
    got = [rw.step(k, open_at=None, started=False) for k in range(300)]
    assert sum(got) == pytest.approx(-1.0) and got[130] == pytest.approx(-1.0)
    rw = train.Rewards(_one_incident(), cost=0.01)
    assert rw.step(5, open_at=1005.0, started=False) == pytest.approx(-0.01)


def test_excluded_incident_gives_no_reward():
    rw = train.Rewards(_one_incident(excluded=True), cost=0.0)
    assert sum(rw.step(k, open_at=None, started=False) for k in range(300)) == 0.0


def test_teacher_wants_a_capture_before_and_during_labels():
    teach = train.teacher(_one_incident())
    assert not teach[69] and teach[70] and teach[130] and not teach[131]



def test_challengers_stay_at_or_below_the_tuned_rules_cost_and_bursts(monkeypatch):
    from nvr.replay import Result

    def fake_evaluate(policy, services):
        cost, misses, burst = policy
        return Result(hours=1.0, incidents=10, misses=misses, leads=[5], capture_s=cost, burst_s=burst)
    monkeypatch.setattr(tune, "evaluate", fake_evaluate)
    knobs = [(1080.0, 0, 100.0), (990.0, 2, 120.0), (960.0, 3, 90.0), (800.0, 1, 90.0)]
    choice = tune.match_knob(lambda k: k, knobs, services=[], budget=1000.0, lo=0.9, hi=1.0, burst_cap=100.0)
    assert choice["matched"] and choice["knob"] == [960.0, 3, 90.0]
    assert choice["burst_s_per_h"] == 90.0


def test_match_knob_uses_the_given_trial():
    def trial(make, k, services):
        return {"knob": k, "cost_s_per_h": 100.0 * k, "burst_s_per_h": 0.0, "median_lead": -k, "misses": 0,
                "incidents": 1}
    choice = tune.match_knob(lambda k: k, [0.5, 0.95, 1.0, 2.0], services=[], budget=100.0, lo=0.9, hi=1.0,
                             trial=trial)
    assert choice["matched"] and choice["knob"] == 0.95


def test_reward_counts_the_second_a_capture_closes_and_settles_open_incidents():
    rw = train.Rewards(_one_incident(start=100, end=130), cost=0.0)
    assert rw.step(40, open_at=None, started=False, closed_from=1010.0) == pytest.approx(2.0)
    rw = train.Rewards(_one_incident(start=280, end=310, n=300), cost=0.0)
    assert sum(rw.step(k, open_at=None, started=False) for k in range(299)) == 0.0
    assert rw.close() == pytest.approx(-1.0)
