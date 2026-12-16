"""Train, tune and freeze on dev (design 7, 16): `python -m nvr.freeze` writes the frozen artifacts and
results/nvr/freeze.json with their sha256, the code hashes and the pre-registered verdict, verbatim."""
import json
import time
from pathlib import Path

import numpy as np

from nvr import data, detect, train, tune
from nvr.policies import ClassifierPolicy, DQNPolicy, EitherPolicy, RulesPolicy

PRIMARY_VERDICT = (
    "Round 3 (design 16). One incident per injected fault that produced a label. Detection time from the fault "
    "start: the first second at or after it at which the policy, asked from an idle capture machine, would start "
    "a capture; not capped; no fire up to the last label end is a miss; labels with no injected fault are left "
    "out. Operating points are matched on firing-seconds per calm hour. Primary "
    "comparison: 'rules + network (statistics only)' against tuned rules, on test set test3. It passes if (1) "
    "its raw miss count is no higher than the rules'; (2) the 95% bootstrap interval of the paired delay "
    "difference (it minus rules) over incidents both detected is below zero; (3) its firing-seconds per calm "
    "hour are no more than the rules' + 5%; and it must have been matched on dev. Secondary, descriptive: rules + classifier, network alone "
    "(statistics only, fixed weights), classifier alone. Recommendation: if rules + classifier passes the same "
    "criteria, rules + classifier; else if the primary passes, rules + network; else rules.")
RULE_GRID = [(round(float(s), 2), h) for s in np.linspace(0.5, 2.5, 21) for h in (2, 3, 5)]
CUT_GRID = [round(float(c), 3) for c in np.linspace(0.05, 0.95, 37)]
BIAS_GRID = [round(float(b), 3) for b in np.linspace(-3, 3, 25)]
EITHER_RULES = [(s, 3) for s in (1.0, 1.5, 2.0, 3.0, 4.0)]
COST = 0.04   # per capture-second in the reward: round 2's held-out pick, kept (design 16)
DEV_RUNS = ("20261203T112704Z", "20261203T151623Z", "20261204T074105Z", "20261204T115100Z", "20261207T070705Z")
DEV_DROPPED = ("20261203T075253Z",)   # recorded before the stronger cpu and query faults (design 15.5)
SEEDS, PASSES = 7, 4


def write_freeze(root: Path, artifacts: list[Path], verdict: str, extra: dict, name: str = "freeze.json") -> Path:
    root = Path(root)
    doc = {"created": time.time(), "verdict": verdict, "extra": extra,
           "hashes": {str(Path(p).resolve().relative_to(root.resolve())): data.sha256(Path(p)) for p in artifacts},
           "code": data.code_hashes()}
    out = root / name
    out.write_text(json.dumps(doc, indent=1))
    return out


def _dev(frozen_normals: bool = False) -> list:
    return [x for x in data.load_set("dev", frozen_normals) if x.run not in DEV_DROPPED]


def main() -> int:
    root = data.RESULTS
    if (root / "freeze.json").exists():
        raise SystemExit("already frozen; the freeze is never rewritten")
    dev_roll, dev_frozen = _dev(), _dev(frozen_normals=True)
    if sorted({s.run for s in dev_roll}) != sorted(DEV_RUNS):
        raise SystemExit(f"dev runs {sorted({s.run for s in dev_roll})} are not the design 15.5 set {list(DEV_RUNS)}")
    cost = COST
    nets = train.dqn(dev_roll, seeds=SEEDS, passes=PASSES, cost=cost)
    w, b = train.classifier(dev_roll)
    budget = detect.fire_per_calm_hour(detect.evaluate(RulesPolicy(), dev_roll))
    dt = {"trial": detect.trial}

    def either(o, inner):
        return EitherPolicy(RulesPolicy({"scale": o[0], "hold": o[1]}), inner)
    rules = tune.match_knob(lambda k: RulesPolicy({"scale": k[0], "hold": k[1]}), RULE_GRID, dev_roll, budget,
                            **dt)
    band = {"budget": rules["cost_s_per_h"], "lo": 0.9, "hi": 1.0, "burst_cap": None, **dt}
    tuned = {
        "rules": rules,
        "classifier": tune.match_knob(lambda c: ClassifierPolicy(w, b, c), CUT_GRID, dev_roll, **band),
        "dqn_rolling": tune.match_knob(lambda x: DQNPolicy(nets, x), BIAS_GRID, dev_roll, **band),
        "dqn_frozen": tune.match_knob(lambda x: DQNPolicy(nets, x), BIAS_GRID, dev_frozen, **band),
        "rules_dqn": tune.match_joint(lambda o, x: either(o, DQNPolicy(nets, x)), EITHER_RULES, BIAS_GRID,
                                      dev_roll, **band),
        "rules_classifier": tune.match_joint(lambda o, c: either(o, ClassifierPolicy(w, b, c)), EITHER_RULES,
                                             CUT_GRID, dev_roll, **band),
    }
    out = root / "frozen"
    out.mkdir(parents=True, exist_ok=True)
    arts = []
    for i, net in enumerate(nets):
        p = out / f"dqn-{i}.npz"
        np.savez(p, **net.state())
        arts.append(p)
    rd, rc = tuned["rules_dqn"]["knob"], tuned["rules_classifier"]["knob"]
    params = {"budget_fire_s_per_calm_h": budget,
              "challenger_band": {k: v for k, v in band.items() if k != "trial"}, "cost_per_capture_s": cost,
              "rules": {"scale": tuned["rules"]["knob"][0], "hold": tuned["rules"]["knob"][1]},
              "classifier": {"w": w.tolist(), "b": b, "cut": tuned["classifier"]["knob"]},
              "dqn_rolling_bias": tuned["dqn_rolling"]["knob"], "dqn_frozen_bias": tuned["dqn_frozen"]["knob"],
              "rules_dqn": {"scale": rd[0][0], "hold": rd[0][1], "bias": rd[1]},
              "rules_classifier": {"scale": rc[0][0], "hold": rc[0][1], "cut": rc[1]},
              "matched": {k: v["matched"] for k, v in tuned.items()},
              "dev_runs": sorted({s.run for s in dev_roll}), "dev_dropped": list(DEV_DROPPED),
              "rules_trials": len(RULE_GRID), "dqn_training_runs": len(nets)}
    p = out / "params.json"
    p.write_text(json.dumps(params, indent=1))
    arts.append(p)
    t = out / "tuning.json"
    t.write_text(json.dumps(tuned, indent=1, default=str))
    arts.append(t)
    path = write_freeze(root, arts, PRIMARY_VERDICT, {"budget_fire_s_per_calm_h": budget, "cost": cost})
    print(json.dumps({"freeze": str(path), "budget": budget, "cost": cost, "matched": params["matched"]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
