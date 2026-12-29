"""Replay one policy over one service's recording and score it against the labels (design 8, 13.1, 13.5).

A capture starts when the policy says so and no capture is open. It ends, by one rule for every policy, after
30 s in which every input ratio is within 2x normal (the start second counts), or at 30 min. Each capture asks
for a burst of min(5 min, capture length); at most 2 bursts may start per rolling hour. A capture whose burst
is blocked still counts as a capture. A capture serves an incident when it overlaps the window from 60 s before
the label start to the label end, also when it opened earlier (design 15.1); lead = label start - start of the
earliest serving capture, capped at +60 s (positive is earlier). Captures serving no label, and touching no
excluded label, are false.
"""
from dataclasses import dataclass, field

import numpy as np

from nvr.features import SIGNALS

NORMAL_WITHIN = 2.0
END_AFTER_S = 30
MAX_CAPTURE_S = 1800
BURST_MAX_S = 300
BURSTS_PER_HOUR = 2
EARLY_S = 60
STATE_CAP_S = 600


@dataclass(frozen=True)
class Capture:
    svc: str
    start: float
    end: float
    blocked: bool


@dataclass
class Result:
    captures: list = field(default_factory=list)
    incidents: int = 0
    misses: int = 0
    leads: list = field(default_factory=list)
    per_incident: dict = field(default_factory=dict)
    false_captures: int = 0
    false_capture_s: float = 0.0
    capture_s: float = 0.0
    burst_s: float = 0.0
    hours: float = 0.0
    blocked: int = 0
    excluded: int = 0
    switches: int = 0


class CaptureMachine:
    """Capture and burst bookkeeping, one second at a time; shared by replay and training."""

    def __init__(self, svc: str, t0: float):
        self.svc = svc
        self.captures: list[Capture] = []
        self.burst_starts: list[float] = []
        self.open_at = None
        self.normal_run = 0
        self.changed_at = t0
        self.blocked = False

    def state(self, now: float) -> np.ndarray:
        return np.array([1.0 if self.open_at is not None else 0.0,
                         min(now - self.changed_at, STATE_CAP_S) / STATE_CAP_S])

    def step(self, now: float, ratios: np.ndarray, want: bool) -> bool:
        """Apply one decision; returns True when a capture started this second."""
        started = False
        if self.open_at is None and want:
            self.open_at, self.normal_run, self.changed_at = now, 0, now
            self.blocked = len([b for b in self.burst_starts if b > now - 3600]) >= BURSTS_PER_HOUR
            if not self.blocked:
                self.burst_starts.append(now)
            started = True
        if self.open_at is not None:
            self.normal_run = self.normal_run + 1 if np.all(ratios <= NORMAL_WITHIN) else 0
            if self.normal_run >= END_AFTER_S or now - self.open_at >= MAX_CAPTURE_S:
                self.captures.append(Capture(self.svc, self.open_at, now, self.blocked))
                self.open_at, self.changed_at = None, now
        return started

    def finish(self, last: float) -> list[Capture]:
        if self.open_at is not None:
            self.captures.append(Capture(self.svc, self.open_at, last, self.blocked))
            self.open_at = None
        return self.captures


def _captures(policy, t: np.ndarray, X: np.ndarray, svc: str, aux: list | None = None,
              n_ratio: int = len(SIGNALS)) -> list[Capture]:
    policy.reset()
    if aux is not None:
        assert len(aux) == len(X), "one Aux per row"
    m = CaptureMachine(svc, t[0] if len(t) else 0.0)
    for k in range(len(t)):
        want = policy.decide(np.concatenate([X[k], m.state(t[k])]), None if aux is None else aux[k])
        m.step(t[k], X[k, :n_ratio], want)
    return m.finish(t[-1]) if len(t) else []


def replay(policy, t: np.ndarray, X: np.ndarray, missing: np.ndarray, labels: list, svc: str,
           aux: list | None = None, n_ratio: int = len(SIGNALS)) -> Result:
    """`n_ratio`: the engine's signal count (default MySQL's)."""
    caps = _captures(policy, t, X, svc, aux, n_ratio)
    mine = [inc for inc in labels if inc.svc == svc]
    res = Result(captures=caps, hours=(t[-1] - t[0] + 1) / 3600.0 if len(t) else 0.0)
    used = set()
    for inc in mine:
        hits = [i for i, c in enumerate(caps) if c.start <= inc.end and c.end >= inc.start - EARLY_S]
        used.update(hits)
        if inc.excluded:
            res.excluded += 1
            continue
        res.incidents += 1
        if hits:
            lead = min(EARLY_S, int(round(inc.start - min(caps[i].start for i in hits))))
            res.leads.append(lead)
            res.per_incident[(svc, inc.start)] = lead
        else:
            res.misses += 1
            res.per_incident[(svc, inc.start)] = None
    for i, c in enumerate(caps):
        length = c.end - c.start + 1
        res.capture_s += length
        if not c.blocked:
            res.burst_s += min(BURST_MAX_S, length)
        res.blocked += c.blocked
        if i not in used:
            res.false_captures += 1
            res.false_capture_s += length
    res.switches = 2 * len(caps)
    return res


def combine(results: list[Result]) -> Result:
    out = Result()
    for r in results:
        out.captures += r.captures
        out.leads += r.leads
        out.per_incident.update(r.per_incident)
        for name in ("incidents", "misses", "false_captures", "false_capture_s", "capture_s", "burst_s", "hours", "blocked",
                     "excluded", "switches"):
            setattr(out, name, getattr(out, name) + getattr(r, name))
    return out
