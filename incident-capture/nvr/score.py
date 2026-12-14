"""Scores the frozen policies on the sealed test set and writes results/NET-VS-RULES.md (design 8, 9, 16).

Round 3: detection delay from the injected fault start (nvr.detect). Delay difference = challenger delay - rules
delay (seconds, negative = challenger faster), over incidents both detected; its 95% interval is a percentile
bootstrap of the mean (10 000 resamples, seed 0). Misses are compared by raw count, with an exact McNemar p-value
on the discordant incidents for context. Cost: firing-seconds per calm hour.
"""
import json
from math import comb

import numpy as np

from nvr import data
from nvr.policies import ClassifierPolicy, DQNPolicy, EitherPolicy, NeverPolicy, RulesPolicy
from nvr.detect import evaluate, fire_per_calm_hour
from nvr.vendor.nn import MLP

COST_SLACK = 1.05
RESAMPLES = 10_000
TEST_SET = "test3"
FLOOR = "Never fires (floor)"
RULES = "Tuned rules"
PRIMARY = "Rules + network, statistics only (primary)"
RULES_CLF = "Rules + classifier"


def bootstrap_ci(diffs, resamples: int = RESAMPLES, seed: int = 0) -> tuple[float, float]:
    d = np.asarray(diffs, dtype=float)
    if len(d) == 0:
        return (float("nan"), float("nan"))
    rng = np.random.default_rng(seed)
    means = d[rng.integers(0, len(d), size=(resamples, len(d)))].mean(axis=1)
    return (float(np.percentile(means, 2.5)), float(np.percentile(means, 97.5)))


def mcnemar_p(b: int, c: int) -> float:
    n = b + c
    if n == 0:
        return 1.0
    tail = sum(comb(n, i) for i in range(min(b, c) + 1)) / 2 ** n
    return min(1.0, 2 * tail)


def paired(p, r) -> dict:
    """p is the challenger, r the reference (tuned rules)."""
    keys = sorted(set(p.per_incident) & set(r.per_incident))
    diffs = [p.per_incident[k] - r.per_incident[k] for k in keys
             if p.per_incident[k] is not None and r.per_incident[k] is not None]
    b = sum(p.per_incident[k] is None and r.per_incident[k] is not None for k in keys)
    c = sum(p.per_incident[k] is not None and r.per_incident[k] is None for k in keys)
    lo, hi = bootstrap_ci(diffs)
    return {"n_both": len(diffs), "diffs": diffs, "mean": float(np.mean(diffs)) if diffs else float("nan"),
            "median": float(np.median(diffs)) if diffs else float("nan"), "ci": (lo, hi), "b": b, "c": c,
            "mcnemar_p": mcnemar_p(b, c)}


def verdict(p, r, cmp: dict, matched: bool = True) -> dict:
    reasons = [] if matched else ["its operating point was not matched to the rules' calm firing on dev"]
    if p.misses > r.misses:
        reasons.append(f"more misses than rules ({p.misses} vs {r.misses})")
    hi = cmp["ci"][1]
    if not (hi < 0):
        reasons.append(f"95% interval of the delay difference does not exclude zero (high end {hi:+.1f} s)")
    if fire_per_calm_hour(p) > COST_SLACK * fire_per_calm_hour(r):
        reasons.append(f"fires {fire_per_calm_hour(p):.1f} s per calm hour, over rules' "
                       f"{fire_per_calm_hour(r):.1f} + 5%")
    return {"pass": not reasons, "reasons": reasons}


def recommendation(primary_pass: bool, rules_clf_pass: bool) -> str:
    if rules_clf_pass:
        return "rules + classifier"
    return "rules + network" if primary_pass else "rules"


def claims(v: dict, cmp: dict, n_incidents: int, fault_kinds) -> list[str]:
    kinds = ", ".join(fault_kinds)
    scope = (f"In a lab, on {n_incidents} injected database incidents of these kinds: {kinds}; "
             "three database instances on one shared machine; compared offline on identical recordings.")
    if v["pass"]:
        head = (f"May claim: adding a small local network to tuned threshold rules detected injected faults "
                f"{-cmp['mean']:.1f} s sooner on average than the rules alone, over the faults both detected (95% "
                f"interval {-cmp['ci'][1]:.1f} to {-cmp['ci'][0]:.1f} s), with no more missed faults and no more "
                "firing in calm periods.")
    else:
        head = ("May not claim that a network makes rules faster on databases: in this test rules + network did "
                "not meet the pre-registered criteria (" + "; ".join(v["reasons"]) + ").")
    return [head, scope, "May not claim: results for fault kinds not tested, for production systems, or for "
            "full self-learning (not part of this test)."]


def _load_nets(frozen_dir):
    nets = []
    for p in sorted(frozen_dir.glob("dqn-*.npz")):
        with np.load(p) as z:
            nets.append(MLP.from_state({k: z[k] for k in z.files}))
    return nets


def _row(name, res, cmp=None) -> str:
    med = f"{np.median(res.delays):.1f}" if res.delays else "-"
    ci = f"{cmp['mean']:+.1f} [{cmp['ci'][0]:+.1f}, {cmp['ci'][1]:+.1f}] (n={cmp['n_both']})" if cmp else "-"
    return (f"| {name} | {res.incidents} | {res.misses} | {med} | {ci} | {fire_per_calm_hour(res):.1f} | "
            f"{res.prefired} | {res.unexplained} | {res.excluded} |")


def _policies(params: dict, nets) -> dict:
    c, rd, rc = params["classifier"], params["rules_dqn"], params["rules_classifier"]
    w = np.array(c["w"])
    return {
        FLOOR: (NeverPolicy(), False),
        RULES: (RulesPolicy(params["rules"]), False),
        PRIMARY: (EitherPolicy(RulesPolicy({"scale": rd["scale"], "hold": rd["hold"]}),
                               DQNPolicy(nets, rd["bias"])), False),
        RULES_CLF: (EitherPolicy(RulesPolicy({"scale": rc["scale"], "hold": rc["hold"]}),
                                 ClassifierPolicy(w, c["b"], rc["cut"])), False),
        "Network alone, statistics only": (DQNPolicy(nets, params["dqn_rolling_bias"]), False),
        "Network alone, fixed weights": (DQNPolicy(nets, params["dqn_frozen_bias"]), True),
        "Classifier alone": (ClassifierPolicy(w, c["b"], c["cut"]), False),
    }


def _kind_rows(results: dict, kinds: dict) -> list[str]:
    names = [n for n in results if n != FLOOR]
    lines = ["| Kind | Incidents | " + " | ".join(f"{n} misses / median delay" for n in names) + " |",
             "|---|---|" + "---|" * len(names)]
    for kind in sorted(set(kinds.values()) - {"unexplained"}):
        ks = [k for k, x in kinds.items() if x == kind]
        cells = []
        for name in names:
            vals = [results[name].per_incident.get(k) for k in ks if k in results[name].per_incident]
            delays = [x for x in vals if x is not None]
            miss = sum(x is None for x in vals)
            cells.append(f"{miss} / {np.median(delays):.0f}" if delays else f"{miss} / -")
        lines.append(f"| {kind} | {len([k for k in ks if k in results[RULES].per_incident])} | "
                     + " | ".join(cells) + " |")
    return lines


def main() -> int:
    doc = data.check_freeze()
    frozen = data.RESULTS / "frozen"
    params = json.loads((frozen / "params.json").read_text())
    nets = _load_nets(frozen)
    base = data.RESULTS / TEST_SET
    metas = [json.loads((p / "meta.json").read_text()) for p in base.iterdir() if (p / "meta.json").exists()] \
        if base.is_dir() else []
    first = min((m["started"] for m in metas if "started" in m), default=None)
    if first is not None and doc["created"] >= first:
        raise SystemExit("the freeze is not older than the first test recording")
    test_roll = data.load_set(TEST_SET)
    test_frozen = data.load_set(TEST_SET, frozen_normals=True)
    if not test_roll:
        raise SystemExit("no test recordings")
    results = {name: evaluate(pol, test_frozen if fixed else test_roll)
               for name, (pol, fixed) in _policies(params, nets).items()}
    rules = results[RULES]
    cmps = {k: paired(v, rules) for k, v in results.items() if k not in (RULES, FLOOR)}
    v = verdict(results[PRIMARY], rules, cmps[PRIMARY], params["matched"]["rules_dqn"])
    v_clf = verdict(results[RULES_CLF], rules, cmps[RULES_CLF], params["matched"]["rules_classifier"])
    kinds = {}
    for s in test_roll:
        kinds.update(s.kinds)
    kind_names = sorted({k for k in kinds.values() if k != "unexplained"})
    lines = ["# Network vs rules on injected database faults: results (round 3)", "",
             f"Pre-registered verdict (frozen before the test set was recorded): {doc['verdict']}", "",
             f"## Primary verdict: **{'PASS' if v['pass'] else 'FAIL'}**", ""]
    lines += [f"- {r}" for r in v["reasons"]] or ["- all three criteria hold"]
    lines += ["", f"Rules + classifier against the same criteria: {'pass' if v_clf['pass'] else 'fail'}"
              + ("" if v_clf["pass"] else " (" + "; ".join(v_clf["reasons"]) + ")"), "",
              f"**Recommendation (pre-registered rule): {recommendation(v['pass'], v_clf['pass'])}.**", "",
              "Delay: from the injected fault start to the first second the policy fires, not capped. A miss: no fire "
              "from the fault start to the label end. Delay difference: policy minus rules, negative = faster. "
              "Firing: whether the policy would start a capture now, asked of an idle capture machine every second. "
              "One incident per injected fault (labels under the same fault merged). Pre-fired: already firing "
              "the second before the fault started (delay 0). Unexplained: labels with no injected fault start, "
              "left out.", "",
              "## All policies (test set)", "",
              "| Policy | Incidents | Misses | Median delay s | Delay diff vs rules, mean [95% CI] | "
              "Firing-s per calm hour | Pre-fired | Unexplained | Excluded |",
              "|---|---|---|---|---|---|---|---|---|"]
    lines += [_row(name, res, cmps.get(name)) for name, res in results.items()]
    lines += ["", f"Misses vs rules, exact McNemar p (primary): {cmps[PRIMARY]['mcnemar_p']:.3f} "
              f"(primary-only misses {cmps[PRIMARY]['b']}, rules-only misses {cmps[PRIMARY]['c']})", "",
              "## By fault kind (descriptive)", ""]
    lines += _kind_rows(results, kinds)
    lines += ["", "## What the talk may and may not claim", ""]
    lines += [f"- {x}" for x in claims(v, cmps[PRIMARY], results[PRIMARY].incidents, kind_names)]
    lines += ["", "## Setup", "", f"- Frozen parameters: `results/nvr/frozen/params.json` (matched on dev: "
              f"{params['matched']}); default rules fire {params['budget_fire_s_per_calm_h']:.1f} s per calm hour on dev; "
              f"cost per capture-second in training {params['cost_per_capture_s']}.",
              f"- Test runs: {sorted({s.run for s in test_roll})}; dev runs: {params['dev_runs']} "
              f"(dropped: {params['dev_dropped']}).",
              "- Lab: three database containers (2 CPUs, 2 GB each) on one shared laptop; numbers are indicative.",
              "- Round 1 (strict hit: a capture had to start near the incident): `results/round1/NET-VS-RULES.md`; "
              "round 2 (overlap hit, lead capped at 60 s): `results/round2/NET-VS-RULES.md`."]
    out = data.RESULTS.parent / "NET-VS-RULES.md"
    out.write_text("\n".join(lines) + "\n")
    print(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
