"""Round 4 (spec 7.8): freeze and score the assist combination (shipped gated rules + the perceptron) against the
shipped rules alone. `python -m nvr.round4 freeze --lab-commit <sha>` tunes on dev and writes the pre-registration;
`python -m nvr.round4 score` judges the sealed test4 set once. The baseline is the rules as shipped and is never
tuned (ruling R1); no DQN (R2). Scoring is round 3's: nvr.detect delays, nvr.score.paired / verdict."""
import argparse
import json
import re
import sys

import numpy as np

from nvr import data, detect, train, tune
from nvr.features import SIGNALS
from nvr.freeze import CUT_GRID, DEV_DROPPED, write_freeze
from nvr.gates import SHIPPED_RULES, GatedRulesPolicy
from nvr.policies import ClassifierPolicy, EitherPolicy
from nvr.score import COST_SLACK, paired, verdict

TEST_SET = "test4"
FREEZE_NAME = "freeze-round4.json"
SCALE_GRID = (1.0, 1.25, 1.5, 2.0)
HOLD_GRID = (2, 3, 4)
BAND_LO, BAND_HI = 0.9, 1.0     # as round 3: a challenger's calm firing within [0.9, 1.0] x the budget
MIN_FAULTS = 200
ENGINE = "mysql"

PASS_RULE = (
    "Pass when rules + perceptron (assist settings), against the shipped rules alone, on the test set:\n"
    "- (1) misses no more;\n"
    "- (2) faster detection on faults both caught: the 95% bootstrap interval of the paired delay difference "
    "(assist minus rules) is entirely below 0;\n"
    "- (3) calm firing seconds per hour no more than the rules' + 5%.\n"
    "Use the same scoring code as round 3. The test set holds at least 200 injected faults.")


def baseline_policy() -> GatedRulesPolicy:
    return GatedRulesPolicy(SHIPPED_RULES)


def assist_policy(w, b: float, scale: float, hold: int, cut: float) -> EitherPolicy:
    return EitherPolicy(GatedRulesPolicy({"scale": scale, "hold": hold}), ClassifierPolicy(w, b, cut))


def check_model_file(doc: dict, engine: str, signals) -> None:
    """The checks of detect.LoadModel (agent/agents/atc/detect/model.go), same fields, same order."""
    if doc.get("engine") != engine:
        raise ValueError(f"model engine is {doc.get('engine')!r}, want {engine!r}")
    if not doc.get("version"):
        raise ValueError("model version is empty")
    if list(doc.get("signals", [])) != list(signals):
        raise ValueError("model signals differ from the engine's")
    if len(doc.get("w", [])) != len(signals) + 4:
        raise ValueError(f"model has {len(doc.get('w', []))} weights, want {len(signals) + 4}")
    if not 0 < doc.get("shadow", {}).get("cut", 0) < 1:
        raise ValueError("model shadow.cut is not in (0, 1)")
    a = doc.get("assist", {})
    if not 0 < a.get("cut", 0) < 1:
        raise ValueError("model assist.cut is not in (0, 1)")
    if not a.get("scale", 0) > 0:
        raise ValueError("model assist.scale is not positive")
    if not a.get("hold", 0) >= 1:
        raise ValueError("model assist.hold is below 1")
    if not isinstance(doc.get("assist_approved"), bool):
        raise ValueError("model assist_approved is not a boolean")


def model_file(lab_commit: str, w, b: float, shadow_cut: float, scale: float, hold: int, cut: float) -> dict:
    return {"engine": ENGINE, "version": f"round4-{lab_commit}", "lab_commit": lab_commit,
            "source": f"pmm-capture-lab {lab_commit} results/nvr/round4/params.json classifier",
            "signals": list(SIGNALS), "w": [float(x) for x in w], "b": float(b), "shadow": {"cut": shadow_cut},
            "assist": {"cut": cut, "scale": scale, "hold": hold}, "assist_approved": False}


def freeze(dev: list, lab_commit: str, dev_runs: list) -> dict:
    """Tunes on `dev` and writes round4/params.json, tuning.json, classifier_mysql_round4.json and the freeze."""
    root = data.RESULTS
    if (root / FREEZE_NAME).exists():
        raise SystemExit("round 4 is already frozen; the freeze is never rewritten")
    budget = detect.fire_per_calm_hour(detect.evaluate(baseline_policy(), dev))
    w, b = train.classifier(dev)
    band = {"budget": budget, "lo": BAND_LO, "hi": BAND_HI, "burst_cap": None, "trial": detect.trial}
    shadow = tune.match_knob(lambda c: ClassifierPolicy(w, b, c), CUT_GRID, dev, **band)
    assist = tune.match_joint(lambda o, c: assist_policy(w, b, o[0], o[1], c),
                              [(s, h) for s in SCALE_GRID for h in HOLD_GRID], CUT_GRID, dev, **band)
    (scale, hold), cut = assist["knob"]
    doc = model_file(lab_commit, w, b, shadow["knob"], scale, hold, cut)
    check_model_file(doc, ENGINE, SIGNALS)
    params = {"baseline": dict(SHIPPED_RULES), "budget_fire_s_per_calm_h": budget,
              "band": [BAND_LO, BAND_HI], "shadow_cut": shadow["knob"],
              "assist": {"scale": scale, "hold": hold, "cut": cut, "confirm": SHIPPED_RULES["confirm"]},
              "matched": {"shadow": shadow["matched"], "assist": assist["matched"]},
              "classifier": {"w": [float(x) for x in w], "b": float(b)},
              "dev_runs": sorted(dev_runs), "dev_dropped": list(DEV_DROPPED), "lab_commit": lab_commit,
              "grids": {"scale": list(SCALE_GRID), "hold": list(HOLD_GRID), "cut": list(CUT_GRID)}}
    out = root / "round4"
    out.mkdir(parents=True, exist_ok=True)
    arts = []
    for name, content in (("params.json", params), ("classifier_mysql_round4.json", doc),
                          ("tuning.json", {"shadow": shadow, "assist": assist})):
        p = out / name
        p.write_text(json.dumps(content, indent=1, default=str))
        arts.append(p)
    write_freeze(root, arts, PASS_RULE, {"budget_fire_s_per_calm_h": budget, "lab_commit": lab_commit}, FREEZE_NAME)
    return params


def judge(assist: detect.Detection, rules: detect.Detection, matched: bool = True,
          cmp: dict | None = None) -> dict:
    """Per-criterion results. The overall pass is exactly nvr.score.verdict (round 3's), criteria (1) to (3)."""
    cmp = cmp or paired(assist, rules)
    v = verdict(assist, rules, cmp, matched)
    fa, fr = detect.fire_per_calm_hour(assist), detect.fire_per_calm_hour(rules)
    out = {"misses": {"pass": assist.misses <= rules.misses, "assist": assist.misses, "rules": rules.misses},
           "faster": {"pass": bool(cmp["ci"][1] < 0), "mean": cmp["mean"], "ci": list(cmp["ci"]),
                      "n_both": cmp["n_both"]},
           "calm_cost": {"pass": fa <= COST_SLACK * fr, "assist": fa, "rules": fr},
           "matched": {"pass": matched}, "pass": bool(v["pass"]), "reasons": v["reasons"]}
    if v["pass"] != (out["misses"]["pass"] and out["faster"]["pass"] and out["calm_cost"]["pass"] and matched):
        raise RuntimeError("verdict and criteria disagree")
    return out


def validity(services: list, min_faults: int = MIN_FAULTS) -> dict:
    """The test set's size, counted from the injected fault windows (harmless spikes left out). A condition on
    the data, not a pass criterion."""
    n = sum(1 for s in services for f in s.faults if f[2] != detect.DECOY)
    return {"valid": n >= min_faults, "n": n, "need": min_faults}


def _flag(ok: bool) -> str:
    return "PASS" if ok else "FAIL"


def _report(res: dict, rules, assist, cmp: dict, valid: dict) -> list[str]:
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
              "", f"ROUND 4: {_flag(c['pass'])}",
              f"TEST SET: {'VALID' if valid['valid'] else 'INVALID'} ({valid['n']} injected faults, "
              f"need at least {valid['need']})"]
    return lines + [f"- {r}" for r in c["reasons"]]


def sealed_test_set(test_set: str) -> tuple[dict, list]:
    """The pre-registration seal, shared by every round's score: the freeze file of `test_set` must verify
    (data.check_freeze), be older than the first test recording, and the set must hold recordings. Returns the
    freeze document and the loaded set."""
    doc = data.check_freeze(data.freeze_path(test_set))
    base = data.RESULTS / test_set
    metas = [json.loads((p / "meta.json").read_text()) for p in base.iterdir() if (p / "meta.json").exists()] \
        if base.is_dir() else []
    first = min((m["started"] for m in metas if "started" in m), default=None)
    if first is not None and doc["created"] >= first:
        raise SystemExit("the freeze is not older than the first test recording")
    test = data.load_set(test_set)
    if not test:
        raise SystemExit("no test recordings")
    return doc, test


def score(min_faults: int = MIN_FAULTS) -> int:
    doc, test = sealed_test_set(TEST_SET)
    out = data.RESULTS / "round4"
    params = json.loads((out / "params.json").read_text())
    a = params["assist"]
    w = np.array(params["classifier"]["w"])
    rules = detect.evaluate(baseline_policy(), test)
    assist = detect.evaluate(assist_policy(w, params["classifier"]["b"], a["scale"], a["hold"], a["cut"]), test)
    cmp = paired(assist, rules)
    res = judge(assist, rules, params["matched"]["assist"], cmp)
    valid = validity(test, min_faults)
    print("\n".join(_report(res, rules, assist, cmp, valid)))
    (out / "score.json").write_text(json.dumps(
        {"criteria": {k: res[k] for k in ("misses", "faster", "calm_cost", "matched")},
         "test_set": valid,
         "pass": res["pass"], "reasons": res["reasons"], "verdict": doc["verdict"],
         "assist_settings": a, "test_runs": sorted({s.run for s in test}),
         "diffs": cmp["diffs"], "mcnemar_p": cmp["mcnemar_p"]}, indent=1))
    return 0 if res["pass"] else 1


def _dev() -> list:
    return [s for s in data.load_set("dev") if s.run not in DEV_DROPPED]


def _lab_commit(text: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{7,40}", text):
        raise argparse.ArgumentTypeError("a lab commit is 7 to 40 lowercase hex characters")
    return text


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="nvr.round4")
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("freeze")
    f.add_argument("--lab-commit", required=True, type=_lab_commit)
    sub.add_parser("score")
    a = ap.parse_args(argv)
    if a.cmd == "score":
        return score()
    dev = _dev()
    if not dev:
        raise SystemExit("no dev recordings")
    params = freeze(dev, a.lab_commit, sorted({s.run for s in dev}))
    print(json.dumps({"freeze": str(data.RESULTS / FREEZE_NAME), "budget": params["budget_fire_s_per_calm_h"],
                      "assist": params["assist"], "shadow_cut": params["shadow_cut"], "matched": params["matched"]}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
