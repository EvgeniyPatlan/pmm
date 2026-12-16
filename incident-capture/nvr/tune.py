"""Operating points on dev (design 15.2). Tuned rules are matched on total capture-seconds per service-hour
within 10% of default rules on dev. Every challenger is then matched into [0.9, 1.0] x the tuned rules' dev
capture-seconds per service-hour, with burst-seconds per service-hour no more than the tuned rules', so the
test gate (rules + 5% on both) is not failed by where tuning landed. Among matched settings the fewest misses
win, then the earliest median lead."""
import numpy as np

from nvr.replay import combine, replay

TOLERANCE = 0.10
REFINE_ROUNDS = 4
REFINE_POINTS = 11


def evaluate(policy, services):
    return combine([replay(policy, s.t, s.X, s.missing, s.labels, s.svc, s.aux) for s in services])


def capture_seconds_per_hour(policy, services) -> float:
    res = evaluate(policy, services)
    return res.capture_s / res.hours if res.hours else 0.0


def _plain(k):
    if isinstance(k, np.generic):
        return k.item()
    if isinstance(k, tuple):
        return [_plain(x) for x in k]
    return k


def _trial(make, k, services) -> dict:
    res = evaluate(make(k), services)
    h = res.hours or 1.0
    med = float(np.median(res.leads)) if res.leads else float("-inf")
    return {"knob": _plain(k), "cost_s_per_h": res.capture_s / h if res.hours else 0.0,
            "burst_s_per_h": res.burst_s / h if res.hours else 0.0, "median_lead": med, "misses": res.misses,
            "incidents": res.incidents}


class Band:
    def __init__(self, budget: float, lo: float, hi: float, burst_cap: float | None):
        self.budget, self.lo, self.hi, self.burst_cap = budget, lo, hi, burst_cap
        self.target = budget * (lo + hi) / 2

    def holds(self, t: dict) -> bool:
        b = max(self.budget, 1.0)
        in_cost = self.lo * b - 1e-9 <= t["cost_s_per_h"] <= self.hi * b + 1e-9
        return in_cost and (self.burst_cap is None or t["burst_s_per_h"] <= self.burst_cap + 1e-9)


def _bracket(trials: list[dict], target: float):
    """Adjacent scalar knobs whose costs lie on both sides of the target."""
    pts = sorted((t["knob"], t["cost_s_per_h"]) for t in trials if isinstance(t["knob"], (int, float)))
    for (k1, c1), (k2, c2) in zip(pts, pts[1:]):
        if (c1 - target) * (c2 - target) < 0:
            return k1, k2
    return None


def _pick(trials: list[dict], band: Band) -> dict:
    near = [t for t in trials if band.holds(t)]
    if near:
        return {**min(near, key=lambda x: (x["misses"], -x["median_lead"])), "matched": True}
    return {**min(trials, key=lambda x: abs(x["cost_s_per_h"] - band.target)), "matched": False}


def _band(budget, tol, lo, hi, burst_cap) -> Band:
    return Band(budget, 1 - tol if lo is None else lo, 1 + tol if hi is None else hi, burst_cap)


def match_knob(make, knobs, services, budget: float, tol: float = TOLERANCE, lo: float | None = None,
               hi: float | None = None, burst_cap: float | None = None, trial=None) -> dict:
    """Grid search; for a scalar knob whose curve jumps over the band, the bracketing step is searched finer.
    `trial` measures one setting (default: capture replay; nvr.detect.trial for design 16)."""
    trial = trial or _trial
    band = _band(budget, tol, lo, hi, burst_cap)
    trials = [trial(make, k, services) for k in knobs]
    for _ in range(REFINE_ROUNDS):
        if any(band.holds(t) for t in trials):
            break
        b = _bracket(trials, band.target)
        if b is None:
            break
        trials += [trial(make, round(float(k), 6), services) for k in np.linspace(b[0], b[1], REFINE_POINTS)[1:-1]]
    return {**_pick(trials, band), "budget": budget, "band": [band.lo, band.hi, burst_cap], "trials": trials}


def match_joint(make, outer, inner, services, budget: float, tol: float = TOLERANCE, lo: float | None = None,
                hi: float | None = None, burst_cap: float | None = None, trial=None) -> dict:
    """For each outer setting the inner scalar knob is matched (with refinement); the best matched pair wins."""
    band = _band(budget, tol, lo, hi, burst_cap)
    trials = []
    for o in outer:
        sub = match_knob(lambda i, o=o: make(o, i), inner, services, budget, tol, lo, hi, burst_cap,
                         trial)["trials"]
        trials += [{**t, "knob": [_plain(o), t["knob"]]} for t in sub]
    return {**_pick(trials, band), "budget": budget, "band": [band.lo, band.hi, burst_cap], "trials": trials}
