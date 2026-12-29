import json

import numpy as np
import pytest

from nvr import data, round4
from nvr.detect import Detection
from nvr.features import N_BASE, SIGNALS, Aux
from nvr.score import paired, verdict as score_verdict
from nvr.gates import SHIPPED_RULES, GatedRulesPolicy
from nvr.truth import Incident

T0 = 1_000_000.0


def synth(n=400, seed=0, faults=((120, 170), (260, 310))):
    """A tiny service: calm ratios near 1, with a loud stretch at each fault (labels start 10 s after)."""
    rng = np.random.default_rng(seed)
    t = np.arange(n, dtype=float) + T0
    X = np.ones((n, N_BASE), dtype=np.float32) + rng.normal(0, 0.05, (n, N_BASE)).astype(np.float32)
    X[:, len(SIGNALS):] = 0.0
    labels, onsets, windows = [], {}, []
    for a, b in faults:
        X[a + 10:b, 0] = 8.0      # Threads_running ratio
        X[a + 10:b, 2] = 5.0      # row lock waits
        labels.append(Incident("db1", int(T0 + a + 10), int(T0 + b)))
        onsets[("db1", int(T0 + a + 10))] = T0 + a
        windows.append((T0 + a, T0 + b, "lock"))
    aux = [Aux(tuple([1.0] * len(SIGNALS)), 151, None, T0 + k) for k in range(n)]
    return data.ServiceData("db1", f"r{seed}", t, X, np.zeros(n, dtype=bool), labels, {}, onsets, windows, aux)


def det(per_incident, calm_fire_s=100, calm_s=36000):
    r = Detection(per_incident=dict(per_incident), calm_s=calm_s, calm_fire_s=calm_fire_s)
    r.incidents = len(per_incident)
    r.misses = sum(v is None for v in per_incident.values())
    r.delays = [v for v in per_incident.values() if v is not None]
    return r


def keys(n):
    return [("db1", 1000 + 100 * i) for i in range(n)]


@pytest.fixture
def frozen_dir(tmp_path, monkeypatch):
    code = tmp_path / "code"
    code.mkdir()
    (code / "m.py").write_text("x = 1\n")
    monkeypatch.setattr(data, "RESULTS", tmp_path / "res")
    monkeypatch.setattr(data, "CODE_DIR", code)
    monkeypatch.setattr(round4, "CUT_GRID", [0.3, 0.6, 0.9])
    monkeypatch.setattr(round4, "SCALE_GRID", (1.0, 1.5))
    monkeypatch.setattr(round4, "HOLD_GRID", (2, 3))
    (tmp_path / "res").mkdir()
    return tmp_path / "res"


def do_freeze(services=None):
    return round4.freeze(services or [synth(seed=1), synth(seed=2)], lab_commit="abc1234", dev_runs=["r1", "r2"])


def test_freeze_writes_model_file_layout(frozen_dir):
    do_freeze()
    doc = json.loads((frozen_dir / "round4" / "classifier_mysql_round4.json").read_text())
    assert doc["engine"] == "mysql" and doc["version"] == "round4-abc1234" and doc["lab_commit"] == "abc1234"
    assert doc["signals"] == list(SIGNALS) and len(doc["w"]) == len(SIGNALS) + 4
    assert doc["assist_approved"] is False
    assert set(doc) == {"engine", "version", "lab_commit", "source", "signals", "w", "b", "shadow", "assist",
                        "assist_approved"}
    assert set(doc["assist"]) == {"cut", "scale", "hold"}
    round4.check_model_file(doc, "mysql", SIGNALS)
    params = json.loads((frozen_dir / "round4" / "params.json").read_text())
    assert params["baseline"] == SHIPPED_RULES
    assert doc["shadow"]["cut"] == params["shadow_cut"]
    assert (doc["assist"]["scale"], doc["assist"]["hold"], doc["assist"]["cut"]) == (
        params["assist"]["scale"], params["assist"]["hold"], params["assist"]["cut"])
    assert params["assist"]["scale"] in round4.SCALE_GRID and params["assist"]["hold"] in round4.HOLD_GRID
    assert params["dev_runs"] == ["r1", "r2"] and "dqn" not in json.dumps(params).lower()


def test_freeze_embeds_the_pass_rule_and_hashes(frozen_dir):
    do_freeze()
    doc = json.loads((frozen_dir / "freeze-round4.json").read_text())
    assert doc["verdict"] == round4.PASS_RULE
    for phrase in ("misses no more", "entirely below 0", "no more than the rules' + 5%", "at least 200"):
        assert phrase in doc["verdict"]
    assert set(doc["hashes"]) == {"round4/params.json", "round4/classifier_mysql_round4.json",
                                  "round4/tuning.json"}
    assert doc["code"] == data.code_hashes()
    assert not (frozen_dir / "freeze.json").exists()
    data.check_freeze(frozen_dir / "freeze-round4.json")


@pytest.mark.parametrize("bad", [
    lambda d: d.update(engine="postgres"),
    lambda d: d.update(version=""),
    lambda d: d.update(signals=list(reversed(d["signals"]))),
    lambda d: d.update(w=d["w"][:-1]),
    lambda d: d["shadow"].update(cut=1.0),
    lambda d: d["assist"].update(cut=0.0),
    lambda d: d["assist"].update(scale=0),
    lambda d: d["assist"].update(hold=0),
])
def test_model_file_check_mirrors_the_go_loader(frozen_dir, bad):
    do_freeze()
    doc = json.loads((frozen_dir / "round4" / "classifier_mysql_round4.json").read_text())
    bad(doc)
    with pytest.raises(ValueError):
        round4.check_model_file(doc, "mysql", SIGNALS)


def test_baseline_is_shipped_rules():
    p = round4.baseline_policy()
    assert isinstance(p, GatedRulesPolicy) and p.params == SHIPPED_RULES


def test_baseline_is_never_tuned(frozen_dir):
    do_freeze()
    params = json.loads((frozen_dir / "round4" / "params.json").read_text())
    tuning = json.loads((frozen_dir / "round4" / "tuning.json").read_text())
    assert params["baseline"] == SHIPPED_RULES
    assert "baseline" not in tuning and all(isinstance(t["knob"][0], list) for t in tuning["assist"]["trials"])
    assert {tuple(t["knob"][0]) for t in tuning["assist"]["trials"]} <= {
        (s, h) for s in round4.SCALE_GRID for h in round4.HOLD_GRID}


def test_budget_is_the_shipped_rules_calm_firing_on_dev(frozen_dir):
    svcs = [synth(seed=1)]
    do_freeze(svcs)
    from nvr.detect import evaluate, fire_per_calm_hour
    params = json.loads((frozen_dir / "round4" / "params.json").read_text())
    assert params["budget_fire_s_per_calm_h"] == fire_per_calm_hour(evaluate(round4.baseline_policy(), svcs))


def test_freeze_is_never_rewritten(frozen_dir):
    do_freeze()
    with pytest.raises(SystemExit):
        do_freeze()


def test_test4_refused_before_freeze(frozen_dir):
    run = data.RESULTS / "test4" / "r1"
    run.mkdir(parents=True)
    with pytest.raises(data.Refused):
        data.load_set("test4")
    with pytest.raises(data.Refused):
        data.load_run(run)
    (frozen_dir / "freeze.json").write_text("{}")   # round 3's freeze does not unseal test4
    with pytest.raises(data.Refused):
        data.load_set("test4")
    assert data.load_set("dev") == []


def test_test4_refused_after_code_or_artifact_change(frozen_dir):
    do_freeze()
    assert data.load_set("test4") == []
    (data.CODE_DIR / "m.py").write_text("x = 2\n")
    with pytest.raises(data.Refused):
        data.load_set("test4")
    (data.CODE_DIR / "m.py").write_text("x = 1\n")
    data.load_set("test4")
    (frozen_dir / "round4" / "params.json").write_text("{}")
    with pytest.raises(data.Refused):
        data.load_set("test4")


def crit(**kw):
    """Assist vs rules over 30 faults, each criterion failing alone via the keyword."""
    k = keys(30)
    rules = det({x: 10 for x in k})
    assist = det({x: 2 for x in k})
    if kw.get("misses"):
        assist = det({**{x: 2 for x in k}, k[0]: None})
    if kw.get("slow"):
        assist = det({x: 12 for x in k})
    if kw.get("cost"):
        assist = det({x: 2 for x in k}, calm_fire_s=106)
    return assist, rules


@pytest.mark.parametrize("fail,flags", [
    (None, (True, True, True)),
    ("misses", (False, True, True)),
    ("slow", (True, False, True)),
    ("cost", (True, True, False)),
])
def test_score_verdict_criteria(fail, flags):
    assist, rules = crit(**({fail: True} if fail else {}))
    out = round4.judge(assist, rules, matched=True)
    assert (out["misses"]["pass"], out["faster"]["pass"], out["calm_cost"]["pass"]) == flags
    assert out["pass"] == all(flags) == score_verdict(assist, rules, paired(assist, rules))["pass"]


def test_score_cost_boundary_is_five_percent():
    k = keys(30)
    rules = det({x: 10 for x in k})
    assert round4.judge(det({x: 2 for x in k}, calm_fire_s=105), rules, True)["calm_cost"]["pass"]
    assert not round4.judge(det({x: 2 for x in k}, calm_fire_s=106), rules, True)["calm_cost"]["pass"]


def test_score_unmatched_fails():
    assist, rules = crit()
    assert not round4.judge(assist, rules, matched=False)["pass"]


def test_validity_counts_injected_faults_not_incidents():
    s = synth()   # two lock faults
    s.faults = s.faults + [(T0 + 1, T0 + 2, "spike")]
    assert round4.validity([s, s], min_faults=4) == {"valid": True, "n": 4, "need": 4}
    assert not round4.validity([s, s], min_faults=5)["valid"]


def test_few_faults_print_invalid_but_pass_fail_follows_the_criteria(frozen_dir, monkeypatch, capsys):
    do_freeze()
    base = data.RESULTS / "test4" / "r1"
    base.mkdir(parents=True)
    (base / "meta.json").write_text(json.dumps({"started": 9e18}))
    monkeypatch.setattr(data, "load_set", lambda name, frozen_normals=False: [synth(seed=5)])
    code = round4.score()   # default need is 200; the set has 2
    out = capsys.readouterr().out
    assert "TEST SET: INVALID (2 injected faults" in out
    verdict_line = [x for x in out.splitlines() if x.startswith("ROUND 4:")][0]
    assert verdict_line == ("ROUND 4: PASS" if code == 0 else "ROUND 4: FAIL")
    doc = json.loads((frozen_dir / "round4" / "score.json").read_text())
    assert doc["test_set"]["valid"] is False and doc["pass"] == (code == 0)
    monkeypatch.setattr(data, "load_set", lambda name, frozen_normals=False: [synth(seed=5)])
    assert round4.score(min_faults=2) == code
    assert "TEST SET: VALID" in capsys.readouterr().out


@pytest.mark.parametrize("bad", ["", "xyz", "abc12", "ABCDEF1", "a" * 41])
def test_lab_commit_must_be_hex_7_to_40(bad):
    with pytest.raises(SystemExit):
        round4.main(["freeze", "--lab-commit", bad])


def test_score_end_to_end_on_a_tiny_set(frozen_dir, monkeypatch, capsys):
    do_freeze()
    base = data.RESULTS / "test4" / "r1"
    base.mkdir(parents=True)
    (base / "meta.json").write_text(json.dumps({"started": 9e18}))
    monkeypatch.setattr(data, "load_set", lambda name, frozen_normals=False: [synth(seed=5)])
    code = round4.score(min_faults=2)
    text = capsys.readouterr().out
    for word in ("(1) misses", "(2) faster", "(3) calm"):
        assert word in text
    doc = json.loads((frozen_dir / "round4" / "score.json").read_text())
    assert set(doc["criteria"]) == {"misses", "faster", "calm_cost", "matched"} and doc["test_set"]["valid"]
    assert doc["pass"] == all(c["pass"] for c in doc["criteria"].values()) == (code == 0)
    assert f"ROUND 4: {'PASS' if code == 0 else 'FAIL'}" in text


def test_score_refuses_a_freeze_newer_than_the_test_data(frozen_dir):
    do_freeze()
    base = data.RESULTS / "test4" / "r1"
    base.mkdir(parents=True)
    (base / "meta.json").write_text(json.dumps({"started": 1.0}))
    with pytest.raises(SystemExit):
        round4.score()
