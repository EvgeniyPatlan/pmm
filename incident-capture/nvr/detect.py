"""Detection time from the fault start (design 16).

- Firing: each second, the policy is asked whether it would start a capture now, as seen from an idle capture
  machine (no capture open, long since the last change). This is the same question for every policy; a model's
  output while a capture is open does not start anything, so it is not used.
- One incident per injected fault: the fault's labels are merged (first label start, last label end) and the
  onset is the fault start. Labels with no injected fault ("unexplained", e.g. load steps) and labels near
  missing truth are left out and counted.
- Detection: the first non-missing second at or after the onset at which the policy fires, up to the merged
  label end. Delay = that second - onset, not capped. No fire is a miss. Firing in the second just before the
  onset as well counts as pre-fired (still delay 0); seconds before a known onset are calm, so that firing is
  charged as cost.
- Cost: firing-seconds per calm hour. Calm seconds are those not missing and outside every injected fault
  except harmless spikes ([start, stop + CALM_MARGIN_S]), every explained label ([start, end + CALM_MARGIN_S])
  and every unexplained label ([start - CALM_MARGIN_S, end + CALM_MARGIN_S], its real start being unknown).
"""
from dataclasses import dataclass, field

import numpy as np

CALM_MARGIN_S = 60
DECOY = "spike"
IDLE_STATE = np.array([0.0, 1.0])   # CaptureMachine.state when no capture is open and the last change is old


class NoCalm(ValueError):
    pass


@dataclass
class Detection:
    per_incident: dict = field(default_factory=dict)
    delays: list = field(default_factory=list)
    incidents: int = 0
    misses: int = 0
    prefired: int = 0
    unexplained: int = 0
    excluded: int = 0
    merged: int = 0
    calm_s: int = 0
    calm_fire_s: int = 0


def fires(policy, X: np.ndarray, aux: list | None = None) -> np.ndarray:
    policy.reset()
    if aux is not None:
        assert len(aux) == len(X), "one Aux per row"
    return np.array([bool(policy.decide(np.concatenate([x, IDLE_STATE]), None if aux is None else aux[k]))
                     for k, x in enumerate(X)], dtype=bool)


def incidents(s) -> tuple[list[tuple], int, int, int]:
    """(onset, first label start, last label end) per injected fault; and counts of unexplained, excluded and
    merged labels."""
    by_onset, unexplained, excluded = {}, 0, 0
    for inc in s.labels:
        if inc.excluded:
            excluded += 1
            continue
        t0 = s.onsets.get((inc.svc, inc.start))
        if t0 is None:
            unexplained += 1
            continue
        by_onset.setdefault(t0, []).append(inc)
    out = [(t0, min(i.start for i in g), max(i.end for i in g)) for t0, g in sorted(by_onset.items())]
    merged = sum(len(g) - 1 for g in by_onset.values())
    return out, unexplained, excluded, merged


def calm_mask(s) -> np.ndarray:
    calm = ~np.asarray(s.missing, dtype=bool)
    spans = [(a, b + CALM_MARGIN_S) for a, b, kind in s.faults if kind != DECOY]
    for inc in s.labels:
        known = (inc.svc, inc.start) in s.onsets
        spans.append((inc.start - (0 if known else CALM_MARGIN_S), inc.end + CALM_MARGIN_S))
    for a, b in spans:
        calm &= ~((s.t >= a) & (s.t <= b))
    return calm


def detect(policy, s) -> Detection:
    on = fires(policy, s.X, s.aux)
    calm = calm_mask(s)
    usable = on & ~np.asarray(s.missing, dtype=bool)
    incs, unexplained, excluded, merged = incidents(s)
    res = Detection(calm_s=int(calm.sum()), calm_fire_s=int((on & calm).sum()), unexplained=unexplained,
                    excluded=excluded, merged=merged)
    for t0, start, end in incs:
        key = (s.svc, start)
        res.incidents += 1
        k0 = int(np.searchsorted(s.t, t0))
        hit = np.nonzero(usable[k0:] & (s.t[k0:] <= end))[0]
        if len(hit) == 0:
            res.misses += 1
            res.per_incident[key] = None
            continue
        delay = int(round(s.t[k0 + hit[0]] - t0))
        res.delays.append(delay)
        res.per_incident[key] = delay
        res.prefired += bool(hit[0] == 0 and k0 > 0 and on[k0 - 1])
    return res


def combine(parts: list[Detection]) -> Detection:
    out = Detection()
    for p in parts:
        out.per_incident.update(p.per_incident)
        out.delays += p.delays
        for name in ("incidents", "misses", "prefired", "unexplained", "excluded", "merged", "calm_s",
                     "calm_fire_s"):
            setattr(out, name, getattr(out, name) + getattr(p, name))
    return out


def evaluate(policy, services) -> Detection:
    return combine([detect(policy, s) for s in services])


def fire_per_calm_hour(res: Detection) -> float:
    if not res.calm_s:
        raise NoCalm("no calm seconds: firing per calm hour is undefined")
    return 3600.0 * res.calm_fire_s / res.calm_s


def trial(make, k, services) -> dict:
    """A tuning trial in the shape nvr.tune expects: cost = firing-seconds per calm hour, and median_lead =
    minus the median delay, so the tuner's 'earliest lead' tie-break picks the shortest delay."""
    from nvr.tune import _plain
    res = evaluate(make(k), services)
    med = -float(np.median(res.delays)) if res.delays else float("-inf")
    return {"knob": _plain(k), "cost_s_per_h": fire_per_calm_hour(res), "burst_s_per_h": 0.0,
            "median_lead": med, "misses": res.misses, "incidents": res.incidents}
