import json

import pytest

from nvr import data, round4, round_pg1, round_pg2
from nvr.features import PG_SIGNALS
from nvr.freeze import CUT_GRID, write_freeze
from test_nvr_round_pg1 import FAULTS, T0, synth


@pytest.fixture
def frozen_dir(tmp_path, monkeypatch):
    code = tmp_path / "code"
    code.mkdir()
    (code / "m.py").write_text("x = 1\n")
    monkeypatch.setattr(data, "RESULTS", tmp_path / "res")
    monkeypatch.setattr(data, "CODE_DIR", code)
    monkeypatch.setattr(round_pg2, "PG_CUT_GRID", [0.3, 0.6, 0.9, 0.97])
    monkeypatch.setattr(round_pg1, "SCALE_GRID", (1.0, 1.5))
    monkeypatch.setattr(round_pg1, "HOLD_GRID", (2, 3))
    (tmp_path / "res").mkdir()
    return tmp_path / "res"


def do_freeze():
    return round_pg2.freeze([synth(seed=1), synth(seed=2)], lab_commit="abc1234", dev_runs=["r1", "r2"])


def test_names_version_and_source(frozen_dir):
    params = do_freeze()
    out = frozen_dir / "round_pg2"
    doc = json.loads((out / "classifier_postgresql_pg2.json").read_text())
    assert doc["version"] == "pg2-abc1234" and doc["lab_commit"] == "abc1234"
    assert doc["source"] == "pmm abc1234 results/nvr/round_pg2/params.json classifier"
    round4.check_model_file(doc, "postgresql", PG_SIGNALS)
    assert params["grids"]["cut"] == [0.3, 0.6, 0.9, 0.97]
    fz = json.loads((frozen_dir / "freeze-pg2.json").read_text())
    assert fz["verdict"] == round_pg1.PASS_RULE
    assert set(fz["hashes"]) == {"round_pg2/params.json", "round_pg2/classifier_postgresql_pg2.json",
                                 "round_pg2/tuning.json"}
    assert not (frozen_dir / "round_pg1").exists() and not (frozen_dir / "freeze-pg1.json").exists()


def test_freeze_refuses_twice(frozen_dir):
    do_freeze()
    with pytest.raises(SystemExit, match="PG-2 is already frozen"):
        do_freeze()


def test_pg2_freeze_is_independent_of_pg1(frozen_dir):
    """freeze-pg1.json exists in the real results; it must not block round PG-2."""
    (frozen_dir / "freeze-pg1.json").write_text("{}")
    do_freeze()
    with pytest.raises(SystemExit, match="PG-1 is already frozen"):
        round_pg1.freeze([synth(seed=1)], lab_commit="abc1234", dev_runs=["r1"])


def test_constants():
    assert (round_pg2.FREEZE_NAME, round_pg2.OUT_DIR, round_pg2.MODEL_NAME) == (
        "freeze-pg2.json", "round_pg2", "classifier_postgresql_pg2.json")
    assert (round_pg2.DEV_SET, round_pg2.TEST_SET) == ("pg-dev", "pg-test1")
    assert data.FREEZE_FILES["pg-test1"] == round_pg2.FREEZE_NAME
    assert round_pg2.PASS_RULE == round4.PASS_RULE
    assert (round_pg2.SCALE_GRID, round_pg2.HOLD_GRID, round_pg2.BAND_LO, round_pg2.BAND_HI) == (
        round4.SCALE_GRID, round4.HOLD_GRID, 0.9, 1.0)


def test_cut_grid_is_cut_grid_plus_fine_points():
    g = round_pg2.PG_CUT_GRID
    assert g[:len(CUT_GRID)] == CUT_GRID and len(CUT_GRID) == 37 and CUT_GRID[-1] == 0.95
    assert g[len(CUT_GRID):] == [0.96, 0.965, 0.97, 0.975, 0.98, 0.985, 0.99, 0.993, 0.995, 0.997, 0.998, 0.999]
    assert g == sorted(g) and len(set(g)) == len(g) and all(0 < c < 1 for c in g)


class Stub:
    """Fires `lag` seconds after each fault onset, and at `calm_at` seconds (calm ones)."""

    def __init__(self, lag, calm_at=()):
        self.lag, self.calm_at = lag, set(calm_at)

    def reset(self):
        pass

    def decide(self, x, a=None):
        k = a.t - T0
        return any(f + self.lag <= k < f + self.lag + 5 for f, _ in FAULTS) or k in self.calm_at


def frozen_for_score(root, test_started=9e18):
    out = root / "round_pg2"
    out.mkdir()
    arts = []
    for name, doc in (("params.json", {"assist": {"scale": 1.0, "hold": 2, "cut": 0.5, "confirm": 10},
                                       "classifier": {"w": [0.0] * 15, "b": 0.0},
                                       "matched": {"assist": True, "shadow": True}}),
                      ("tuning.json", {})):
        (out / name).write_text(json.dumps(doc))
        arts.append(out / name)
    write_freeze(root, arts, round_pg2.PASS_RULE, {}, round_pg2.FREEZE_NAME)
    base = root / "pg-test1" / "r1"
    base.mkdir(parents=True)
    (base / "meta.json").write_text(json.dumps({"started": test_started}))


def stub_policies(monkeypatch, services, extra_calm=()):
    monkeypatch.setattr(data, "load_set", lambda name, frozen_normals=False: services)
    monkeypatch.setattr(round_pg1, "baseline_policy", lambda: Stub(8))
    monkeypatch.setattr(round_pg1, "assist_policy", lambda w, b, s, h, c: Stub(5, extra_calm))


@pytest.mark.parametrize("extra_calm,passes", [((), True), ((385,), False)])
def test_score_on_synthetic_set(frozen_dir, monkeypatch, capsys, extra_calm, passes):
    frozen_for_score(frozen_dir)
    stub_policies(monkeypatch, [synth(seed=i, svc=f"pg{i}") for i in (1, 2, 3)], extra_calm)
    code = round_pg2.score(min_faults=6)
    out = capsys.readouterr().out
    res = json.loads((frozen_dir / "round_pg2" / "score.json").read_text())
    assert res["test_set"] == {"valid": True, "n": 6, "need": 6}
    assert res["criteria"]["faster"]["pass"] and res["criteria"]["misses"]["pass"]
    assert res["criteria"]["calm_cost"]["pass"] is passes and res["pass"] is passes and (code == 0) is passes
    assert f"ROUND PG-2: {'PASS' if passes else 'FAIL'}" in out
    assert not (frozen_dir / "round_pg1").exists()


def test_score_refuses_before_freeze(frozen_dir):
    base = frozen_dir / "pg-test1" / "r1"
    base.mkdir(parents=True)
    (base / "meta.json").write_text(json.dumps({"started": 9e18}))
    with pytest.raises(data.Refused, match="freeze-pg2.json"):
        round_pg2.score()


def test_score_refuses_pg1_freeze_alone(frozen_dir):
    (frozen_dir / "freeze-pg1.json").write_text(json.dumps({"hashes": {}, "code": data.code_hashes()}))
    (frozen_dir / "pg-test1" / "r1").mkdir(parents=True)
    with pytest.raises(data.Refused, match="freeze-pg2.json"):
        round_pg2.score()


def test_score_refuses_freeze_newer_than_test(frozen_dir):
    frozen_for_score(frozen_dir, test_started=1.0)
    with pytest.raises(SystemExit, match="not older"):
        round_pg2.score()


def test_score_refuses_a_second_scoring(frozen_dir, monkeypatch):
    frozen_for_score(frozen_dir)
    stub_policies(monkeypatch, [synth(seed=1)])
    round_pg2.score(min_faults=2)
    with pytest.raises(SystemExit, match="already scored"):
        round_pg2.score(min_faults=2)


def test_main_parses_subcommands(monkeypatch):
    seen = []
    monkeypatch.setattr(round_pg2, "score", lambda: seen.append("score") or 0)
    monkeypatch.setattr(round_pg2, "_dev", lambda: [synth(seed=1)])
    monkeypatch.setattr(round_pg2, "freeze", lambda dev, c, runs: seen.append(("freeze", c, runs)) or {
        "budget_fire_s_per_calm_h": 1.0, "assist": {}, "shadow_cut": 0.5, "matched": {}})
    assert round_pg2.main(["score"]) == 0
    assert round_pg2.main(["freeze", "--lab-commit", "abc1234"]) == 0
    assert seen == ["score", ("freeze", "abc1234", ["r1"])]
    with pytest.raises(SystemExit):
        round_pg2.main(["freeze", "--lab-commit", "NOTHEX"])
