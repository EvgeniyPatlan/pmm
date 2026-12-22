import gzip
import json

import numpy as np
import pytest

from nvr import data, golden, round4, round_pg1
from nvr.features import PG_SIGNALS, AuxPg
from nvr.freeze import write_freeze
from nvr.gates_pg import SHIPPED_RULES, GatedRulesPolicyPg
from nvr.policies import ClassifierPolicy, EitherPolicy
from nvr.truth import Incident

T0 = 1_000_000.0
NS = len(PG_SIGNALS)
FAULTS = ((120, 170), (260, 310))


def synth(seed=0, n=400, svc="pg1"):
    """A tiny PostgreSQL service: calm ratios near 1, loud active/lock_waiters ratios inside each fault."""
    rng = np.random.default_rng(seed)
    t = np.arange(n, dtype=float) + T0
    X = np.ones((n, NS + 2), dtype=np.float32) + rng.normal(0, 0.05, (n, NS + 2)).astype(np.float32)
    X[:, NS:] = 0.0
    vals = np.full((n, NS), 5.0)
    labels, onsets, windows = [], {}, []
    for a, b in FAULTS:
        X[a + 10:b, 0] = 8.0
        X[a + 10:b, 2] = 5.0
        vals[a + 10:b, 0] = 80.0
        vals[a + 10:b, 2] = 60.0
        labels.append(Incident(svc, int(T0 + a + 10), int(T0 + b)))
        onsets[(svc, int(T0 + a + 10))] = T0 + a
        windows.append((T0 + a, T0 + b, "lock"))
    aux = [AuxPg(tuple(vals[k]), 5, 100, 0, None, T0 + k) for k in range(n)]
    return data.ServiceData(svc, f"r{seed}", t, X, np.zeros(n, dtype=bool), labels, {}, onsets, windows, aux)


@pytest.fixture
def frozen_dir(tmp_path, monkeypatch):
    code = tmp_path / "code"
    code.mkdir()
    (code / "m.py").write_text("x = 1\n")
    monkeypatch.setattr(data, "RESULTS", tmp_path / "res")
    monkeypatch.setattr(data, "CODE_DIR", code)
    monkeypatch.setattr(round_pg1, "CUT_GRID", [0.3, 0.6, 0.9])
    monkeypatch.setattr(round_pg1, "SCALE_GRID", (1.0, 1.5))
    monkeypatch.setattr(round_pg1, "HOLD_GRID", (2, 3))
    (tmp_path / "res").mkdir()
    return tmp_path / "res"


def do_freeze():
    return round_pg1.freeze([synth(seed=1), synth(seed=2)], lab_commit="abc1234", dev_runs=["r1", "r2"])


def test_freeze_writes_model_that_passes_check(frozen_dir):
    do_freeze()
    doc = json.loads((frozen_dir / "round_pg1" / round_pg1.MODEL_NAME).read_text())
    assert doc["engine"] == "postgresql" and doc["version"] == "pg1-abc1234"
    assert len(doc["w"]) == 15 and doc["signals"] == list(PG_SIGNALS) and doc["assist_approved"] is False
    round4.check_model_file(doc, "postgresql", PG_SIGNALS)
    params = json.loads((frozen_dir / "round_pg1" / "params.json").read_text())
    assert params["baseline"] == SHIPPED_RULES
    fz = json.loads((frozen_dir / round_pg1.FREEZE_NAME).read_text())
    assert fz["verdict"] == round_pg1.PASS_RULE
    assert set(fz["hashes"]) == {"round_pg1/params.json", f"round_pg1/{round_pg1.MODEL_NAME}",
                                 "round_pg1/tuning.json"}
    assert not (frozen_dir / "freeze-round4.json").exists() and not (frozen_dir / "freeze.json").exists()


def test_freeze_refuses_twice(frozen_dir):
    do_freeze()
    with pytest.raises(SystemExit):
        do_freeze()


def test_baseline_and_assist_are_the_pg_gated_rules():
    assert isinstance(round_pg1.baseline_policy(), GatedRulesPolicyPg)
    assert round_pg1.baseline_policy().params == SHIPPED_RULES
    p = round_pg1.assist_policy(np.zeros(15), 0.0, 1.5, 3, 0.4)
    assert isinstance(p, EitherPolicy) and isinstance(p.first, GatedRulesPolicyPg)
    assert p.first.params["scale"] == 1.5 and isinstance(p.second, ClassifierPolicy) and p.second.n_ratio == NS


def test_pg_test_set_sealed_without_freeze(frozen_dir):
    (data.RESULTS / "pg-test1" / "r1").mkdir(parents=True)
    with pytest.raises(data.Refused):
        data.load_set("pg-test1")
    (frozen_dir / "freeze-round4.json").write_text("{}")   # round 4's freeze does not unseal pg-test1
    with pytest.raises(data.Refused):
        data.load_set("pg-test1")


def test_pass_rule_text_equals_round4():
    assert round_pg1.PASS_RULE == round4.PASS_RULE
    assert (round_pg1.SCALE_GRID, round_pg1.HOLD_GRID, round_pg1.MIN_FAULTS, round_pg1.BAND_LO,
            round_pg1.BAND_HI) == (round4.SCALE_GRID, round4.HOLD_GRID, 200, 0.9, 1.0)
    assert round_pg1.CUT_GRID == round4.CUT_GRID


def test_score_refuses_freeze_newer_than_test(frozen_dir):
    do_freeze()
    base = data.RESULTS / "pg-test1" / "r1"
    base.mkdir(parents=True)
    (base / "meta.json").write_text(json.dumps({"started": 1.0}))
    with pytest.raises(SystemExit):
        round_pg1.score()


class Stub:
    """Fires `lag` seconds after each fault onset, and at `calm_at` seconds (calm ones)."""

    def __init__(self, lag, calm_at=()):
        self.lag, self.calm_at = lag, set(calm_at)

    def reset(self):
        pass

    def decide(self, x, a=None):
        k = a.t - T0
        return any(f + self.lag <= k < f + self.lag + 5 for f, _ in FAULTS) or k in self.calm_at


def frozen_for_score(root):
    out = root / "round_pg1"
    out.mkdir()
    arts = []
    for name, doc in (("params.json", {"assist": {"scale": 1.0, "hold": 2, "cut": 0.5, "confirm": 10},
                                       "classifier": {"w": [0.0] * 15, "b": 0.0},
                                       "matched": {"assist": True, "shadow": True}}),
                      ("tuning.json", {})):
        (out / name).write_text(json.dumps(doc))
        arts.append(out / name)
    write_freeze(root, arts, round_pg1.PASS_RULE, {}, round_pg1.FREEZE_NAME)
    base = root / "pg-test1" / "r1"
    base.mkdir(parents=True)
    (base / "meta.json").write_text(json.dumps({"started": 9e18}))


@pytest.mark.parametrize("extra_calm,passes", [((), True), ((385,), False)])
def test_score_on_synthetic_set(frozen_dir, monkeypatch, capsys, extra_calm, passes):
    frozen_for_score(frozen_dir)
    services = [synth(seed=i, svc=f"pg{i}") for i in (1, 2, 3)]
    monkeypatch.setattr(data, "load_set", lambda name, frozen_normals=False: services)
    monkeypatch.setattr(round_pg1, "baseline_policy", lambda: Stub(8))
    monkeypatch.setattr(round_pg1, "assist_policy", lambda w, b, s, h, c: Stub(5, extra_calm))
    code = round_pg1.score(min_faults=6)
    out = capsys.readouterr().out
    res = json.loads((frozen_dir / "round_pg1" / "score.json").read_text())
    assert res["test_set"] == {"valid": True, "n": 6, "need": 6}
    assert res["criteria"]["faster"]["pass"] and res["criteria"]["misses"]["pass"]
    assert res["criteria"]["calm_cost"]["pass"] is passes and res["pass"] is passes and (code == 0) is passes
    assert f"ROUND PG-1: {'PASS' if passes else 'FAIL'}" in out


def test_placeholder_model_passes_check(tmp_path, monkeypatch):
    monkeypatch.setattr(data, "load_run", lambda d, frozen_normals=False, engine=None: [synth(1), synth(2)])
    out = tmp_path / "m.json"
    round_pg1.main(["placeholder", str(out)])
    doc = json.loads(out.read_text())
    round4.check_model_file(doc, "postgresql", PG_SIGNALS)
    assert doc["version"] == "pg1-trial" and len(doc["w"]) == 15
    assert doc["shadow"]["cut"] == 0.5 and doc["assist"] == {"cut": 0.5, "scale": 1.0, "hold": 2}


def _pg_rows(n=120):
    out = []
    for k in range(n):
        spike = 60 <= k < 100
        out.append({"t": T0 + k, "ok": True,
                    "g": {"active": 90 if spike else 3, "connections": 10, "lock_waiters": 40 if spike else 0,
                          "idle_in_xact": 0, "oldest_xact_age_s": 0, "client_backends": 10},
                    "r": {"xact": 100.0, "blks_read": 5.0, "tup_returned": 900.0, "temp_files": 0.0,
                          "deadlocks_conflicts": 0.0},
                    "query_mean_ms": 2.0, "max_connections": 100, "reserved": 3})
    return out


def test_export_pg1_separates_rules_only_from_full_assist():
    params = {"assist": {"scale": 1.0, "hold": 2, "cut": 0.5, "confirm": 10},
              "classifier": {"w": [0.0] * 14 + [5.0], "b": 0.0}}   # last weight is on state: x idle -> sigmoid(5)
    doc = golden.export_pg1(_pg_rows(), params)
    assert doc["signals"] == list(PG_SIGNALS) and len(doc["rows"]) == 120
    r = doc["rows"][0]
    assert {"ratios", "x", "classifier_score", "assist_rules_only", "assist"} <= set(r)
    assert "gated_rules" not in r and len(r["ratios"]) == NS and len(r["x"]) == NS + 4
    assert all(row["assist"] for row in doc["rows"] if row["classifier_score"] > 0.5)
    assert all(row["assist"] for row in doc["rows"] if row["assist_rules_only"])
    assert any(row["assist"] and not row["assist_rules_only"] for row in doc["rows"])


def test_main_writes_pg1_golden(tmp_path):
    rec = tmp_path / "rec-pg1.jsonl"
    rec.write_text("\n".join(json.dumps(r) for r in _pg_rows()))
    pj = tmp_path / "params.json"
    pj.write_text(json.dumps({"assist": {"scale": 1.0, "hold": 2, "cut": 0.5, "confirm": 10},
                              "classifier": {"w": [0.0] * 15, "b": -1.0}}))
    out = tmp_path / "g.json.gz"
    assert golden.main([str(rec), str(out), "--engine", "postgresql", "--classifier", str(pj)]) == 0
    doc = json.loads(gzip.decompress(out.read_bytes()))
    assert doc["source"]["recording"] == "rec-pg1.jsonl" and "assist_rules_only" in doc["rows"][0]
    with pytest.raises(SystemExit):
        golden.main([str(rec), str(pj), str(out), "--classifier", str(pj)])


def test_score_refuses_a_second_scoring(frozen_dir, monkeypatch):
    frozen_for_score(frozen_dir)
    monkeypatch.setattr(data, "load_set", lambda name, frozen_normals=False: [synth(seed=1)])
    monkeypatch.setattr(round_pg1, "baseline_policy", lambda: Stub(8))
    monkeypatch.setattr(round_pg1, "assist_policy", lambda w, b, s, h, c: Stub(5))
    round_pg1.score(min_faults=2)
    with pytest.raises(SystemExit, match="already scored"):
        round_pg1.score(min_faults=2)


def test_prep_and_classifier_follow_n_ratio():
    from nvr.policies import prep
    x = np.full(7, 100.0)
    z = prep(x, n_ratio=5)
    assert np.allclose(z[:5], np.log(100.0)) and np.all(z[5:] == 100.0)   # only the first 5 are logged
    w = np.ones(7)
    s5 = ClassifierPolicy(w, 0.0, 0.5, n_ratio=5).score(x)
    s7 = ClassifierPolicy(w, 0.0, 0.5, n_ratio=7).score(x)
    assert s5 == pytest.approx(1 / (1 + np.exp(-(5 * np.log(100.0) + 200.0))))
    assert s7 == pytest.approx(1 / (1 + np.exp(-(7 * 4.605170185988092))))
