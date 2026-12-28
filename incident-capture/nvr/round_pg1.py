"""Round PG-1: round 4's pre-registered process for PostgreSQL. `python -m nvr.round_pg1 freeze --lab-commit <sha>`
tunes on the pg-dev recordings and writes the pre-registration; `python -m nvr.round_pg1 score` judges the sealed
pg-test1 set once. The baseline is the shipped PostgreSQL gated rules and is never tuned; the assist is those gated
rules at a tuned scale and hold, or the perceptron. The judge, the validity check and the model-file check are
round 4's (imported, not copied). `python -m nvr.round_pg1 placeholder <out>` writes the stand-in model Go embeds
until the real freeze exists (ruling S2).

Round PG-1 froze with no operating point matched on dev and is never scored (ruling S13, results/nvr/PG1.md);
round PG-2 (nvr.round_pg2) reuses this module's freeze and score with its own names and cut grid."""
import argparse
import json
import sys
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from nvr import data, detect, round4, train, tune
from nvr.engines import POSTGRESQL
from nvr.freeze import CUT_GRID, write_freeze
from nvr.gates_pg import SHIPPED_RULES, GatedRulesPolicyPg
from nvr.policies import ClassifierPolicy, EitherPolicy
from nvr.round4 import BAND_HI, BAND_LO, HOLD_GRID, MIN_FAULTS, PASS_RULE, SCALE_GRID, _lab_commit
from nvr.score import paired

ENGINE = "postgresql"
SIGNALS = POSTGRESQL.signals
N_RATIO = len(SIGNALS)
TEST_SET = "pg-test1"
DEV_SET = "pg-dev"
FREEZE_NAME = "freeze-pg1.json"
MODEL_NAME = "classifier_postgresql_pg1.json"
TRIAL_RUN = ("pg-trial", "20261222T174738Z")   # the passing trial; 20261222T170711Z failed and is never used
PLACEHOLDER = {"cut": 0.5, "scale": 1.0, "hold": 2, "version": "pg1-trial"}
NOT_SCORED = ("round PG-1 failed on dev (no operating point matched, ruling S13) and is never scored; "
              "score round PG-2 instead: python -m nvr.round_pg2 score")


@dataclass(frozen=True)
class RoundNames:
    """What differs between the PostgreSQL rounds: the label, the freeze file, the output directory under
    results/nvr, the model file name, the model version prefix and the repository named in the model source."""
    label: str
    freeze_name: str
    out_dir: str
    model_name: str
    version_prefix: str
    source_repo: str


PG1 = RoundNames("PG-1", FREEZE_NAME, "round_pg1", MODEL_NAME, "pg1", "pmm-capture-lab")


def baseline_policy() -> GatedRulesPolicyPg:
    return GatedRulesPolicyPg(SHIPPED_RULES)


def classifier_policy(w, b: float, cut: float) -> ClassifierPolicy:
    return ClassifierPolicy(w, b, cut, n_ratio=N_RATIO)


def assist_policy(w, b: float, scale: float, hold: int, cut: float) -> EitherPolicy:
    return EitherPolicy(GatedRulesPolicyPg({"scale": scale, "hold": hold}), classifier_policy(w, b, cut))


def model_file(lab_commit: str, w, b: float, shadow_cut: float, scale: float, hold: int, cut: float,
               version: str | None = None, source: str | None = None) -> dict:
    return {"engine": ENGINE, "version": version or f"pg1-{lab_commit}", "lab_commit": lab_commit,
            "source": source or f"pmm-capture-lab {lab_commit} results/nvr/round_pg1/params.json classifier",
            "signals": list(SIGNALS), "w": [float(x) for x in w], "b": float(b), "shadow": {"cut": shadow_cut},
            "assist": {"cut": cut, "scale": scale, "hold": hold}, "assist_approved": False}


def freeze(dev: list, lab_commit: str, dev_runs: list, names: RoundNames = PG1, cut_grid: list | None = None) -> dict:
    """Tunes on `dev` and writes <out_dir>/params.json, tuning.json, the model file and the freeze of `names`
    (default round PG-1: round_pg1/, classifier_postgresql_pg1.json, freeze-pg1.json, CUT_GRID)."""
    root = data.RESULTS
    cut_grid = CUT_GRID if cut_grid is None else list(cut_grid)
    if (root / names.freeze_name).exists():
        raise SystemExit(f"round {names.label} is already frozen; the freeze is never rewritten")
    budget = detect.fire_per_calm_hour(detect.evaluate(baseline_policy(), dev))
    w, b = train.classifier(dev)
    band = {"budget": budget, "lo": BAND_LO, "hi": BAND_HI, "burst_cap": None, "trial": detect.trial}
    shadow = tune.match_knob(lambda c: classifier_policy(w, b, c), cut_grid, dev, **band)
    assist = tune.match_joint(lambda o, c: assist_policy(w, b, o[0], o[1], c),
                              [(s, h) for s in SCALE_GRID for h in HOLD_GRID], cut_grid, dev, **band)
    (scale, hold), cut = assist["knob"]
    doc = model_file(lab_commit, w, b, shadow["knob"], scale, hold, cut,
                     version=f"{names.version_prefix}-{lab_commit}",
                     source=f"{names.source_repo} {lab_commit} results/nvr/{names.out_dir}/params.json classifier")
    round4.check_model_file(doc, ENGINE, SIGNALS)
    params = {"baseline": dict(SHIPPED_RULES), "budget_fire_s_per_calm_h": budget,
              "band": [BAND_LO, BAND_HI], "shadow_cut": shadow["knob"],
              "assist": {"scale": scale, "hold": hold, "cut": cut, "confirm": SHIPPED_RULES["confirm"]},
              "matched": {"shadow": shadow["matched"], "assist": assist["matched"]},
              "classifier": {"w": [float(x) for x in w], "b": float(b)},
              "dev_runs": sorted(dev_runs), "lab_commit": lab_commit,
              "grids": {"scale": list(SCALE_GRID), "hold": list(HOLD_GRID), "cut": list(cut_grid)}}
    out = root / names.out_dir
    out.mkdir(parents=True, exist_ok=True)
    arts = []
    for name, content in (("params.json", params), (names.model_name, doc),
                          ("tuning.json", {"shadow": shadow, "assist": assist})):
        p = out / name
        p.write_text(json.dumps(content, indent=1, default=str))
        arts.append(p)
    write_freeze(root, arts, PASS_RULE, {"budget_fire_s_per_calm_h": budget, "lab_commit": lab_commit},
                 names.freeze_name)
    return params


def placeholder(out_path: Path, trial_dir: Path | None = None) -> dict:
    """Trains the classifier on the pg-trial run and writes a model file with fixed cuts (ruling S2)."""
    trial_dir = trial_dir or data.RESULTS.joinpath(*TRIAL_RUN)
    svcs = data.load_run(trial_dir, engine=POSTGRESQL)
    if not svcs:
        raise SystemExit(f"no recordings in {trial_dir}")
    w, b = train.classifier(svcs)
    p = PLACEHOLDER
    doc = model_file("trial", w, b, p["cut"], p["scale"], p["hold"], p["cut"], version=p["version"],
                     source=f"placeholder: train.classifier on pg-trial {trial_dir.name}, fixed cuts, not tuned")
    round4.check_model_file(doc, ENGINE, SIGNALS)
    Path(out_path).write_text(json.dumps(doc, indent=1))
    return doc


def _flag(ok: bool) -> str:
    return "PASS" if ok else "FAIL"


def _report(res: dict, rules, assist, cmp: dict, valid: dict, label: str) -> list[str]:
    lines = ["| Policy | Incidents | Misses | Median delay s | Firing-s per calm hour |", "|---|---|---|---|---|"]
    for name, r in (("Shipped rules", rules), ("Assist (rules + perceptron)", assist)):
        med = f"{np.median(r.delays):.1f}" if r.delays else "-"
        lines.append(f"| {name} | {r.incidents} | {r.misses} | {med} | {detect.fire_per_calm_hour(r):.1f} |")
    c = res
    lines += ["", f"Delay difference (assist minus rules, n={cmp['n_both']}): mean {cmp['mean']:+.1f} s, 95% "
              f"interval [{cmp['ci'][0]:+.1f}, {cmp['ci'][1]:+.1f}]", "",
              f"(1) misses no more ({c['misses']['assist']} vs {c['misses']['rules']}): {_flag(c['misses']['pass'])}",
              f"(2) faster on faults both caught (interval high end {c['faster']['ci'][1]:+.1f} < 0): "
              f"{_flag(c['faster']['pass'])}",
              f"(3) calm firing no more than rules + 5% ({c['calm_cost']['assist']:.1f} vs "
              f"{c['calm_cost']['rules']:.1f}): {_flag(c['calm_cost']['pass'])}",
              f"operating point matched on dev: {_flag(c['matched']['pass'])}",
              "", f"ROUND {label}: {_flag(c['pass'])}",
              f"TEST SET: {'VALID' if valid['valid'] else 'INVALID'} ({valid['n']} injected faults, "
              f"need at least {valid['need']})"]
    return lines + [f"- {r}" for r in c["reasons"]]


def score(min_faults: int = MIN_FAULTS) -> int:
    raise SystemExit(NOT_SCORED)


def score_round(names: RoundNames, min_faults: int = MIN_FAULTS) -> int:
    """Judges the sealed pg-test1 set once for the round `names`; pg-test1 is sealed by data.FREEZE_FILES."""
    if data.FREEZE_FILES[TEST_SET] != names.freeze_name:
        raise SystemExit(f"{TEST_SET} is sealed by {data.FREEZE_FILES[TEST_SET]}, not round {names.label}'s "
                         f"{names.freeze_name}")
    doc, test = round4.sealed_test_set(TEST_SET)
    out = data.RESULTS / names.out_dir
    if (out / "score.json").exists():
        raise SystemExit(f"round {names.label} is already scored; the held-out set is scored once")
    params = json.loads((out / "params.json").read_text())
    a = params["assist"]
    w = np.array(params["classifier"]["w"])
    rules = detect.evaluate(baseline_policy(), test)
    assist = detect.evaluate(assist_policy(w, params["classifier"]["b"], a["scale"], a["hold"], a["cut"]), test)
    cmp = paired(assist, rules)
    res = round4.judge(assist, rules, params["matched"]["assist"], cmp)
    valid = round4.validity(test, min_faults)
    print("\n".join(_report(res, rules, assist, cmp, valid, names.label)))
    (out / "score.json").write_text(json.dumps(
        {"criteria": {k: res[k] for k in ("misses", "faster", "calm_cost", "matched")},
         "test_set": valid,
         "pass": res["pass"], "reasons": res["reasons"], "verdict": doc["verdict"],
         "assist_settings": a, "test_runs": sorted({s.run for s in test}),
         "diffs": cmp["diffs"], "mcnemar_p": cmp["mcnemar_p"]}, indent=1))
    return 0 if res["pass"] else 1


def _dev() -> list:
    return data.load_set(DEV_SET)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="nvr.round_pg1")
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("freeze")
    f.add_argument("--lab-commit", required=True, type=_lab_commit)
    sub.add_parser("score")
    ph = sub.add_parser("placeholder")
    ph.add_argument("out", type=Path)
    a = ap.parse_args(argv)
    if a.cmd == "score":
        return score()
    if a.cmd == "placeholder":
        doc = placeholder(a.out)
        print(json.dumps({"model": str(a.out), "version": doc["version"]}))
        return 0
    dev = _dev()
    if not dev:
        raise SystemExit("no dev recordings")
    params = freeze(dev, a.lab_commit, sorted({s.run for s in dev}))
    print(json.dumps({"freeze": str(data.RESULTS / FREEZE_NAME), "budget": params["budget_fire_s_per_calm_h"],
                      "assist": params["assist"], "shadow_cut": params["shadow_cut"], "matched": params["matched"]}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
