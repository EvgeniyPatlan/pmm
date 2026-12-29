"""Training on dev recordings only (design 7, section 0: no simulator; reward per design 15.4).

A burst does not change what the recorder sees, so the dev recordings are the environment: the network walks
each service's seconds, its actions only change the capture state (the two state inputs), and the reward
comes from the labels, matching how replay scores (design 15.1): +1 once per incident at the second it is
first served (a capture open inside 60 s before the label start .. label end) plus lead / 60 with the lead
capped to [-60, +60] s; -1 once at the label end if it was never served; `cost` per capture-second; -0.2 per
capture started. Exploration follows a teacher (the classifier's target) half of the time.
"""
import numpy as np

from nvr.features import SIGNALS
from nvr.policies import prep
from nvr.replay import EARLY_S, CaptureMachine
from nvr.vendor.dqn import DQNAgent

R_SWITCH = -0.2
R_COST = 0.02
TARGET_AHEAD_S = 30
TEACHER_SHARE = 0.5


class Rewards:
    """Per-second reward for one service, one pass; incidents are paid or charged once."""

    def __init__(self, svc, cost: float = R_COST):
        self.t, self.cost = svc.t, cost
        self.incs = sorted((i for i in svc.labels if not i.excluded), key=lambda i: i.start)
        self.served = [False] * len(self.incs)
        self.lo = 0  # incidents before lo are settled

    def step(self, k: int, open_at, started: bool, closed_from=None) -> float:
        """`closed_from`: start of a capture that closed this very second (replay still counts the second)."""
        now = self.t[k]
        open_at = open_at if open_at is not None else closed_from
        r = R_SWITCH * started
        if open_at is not None:
            r -= self.cost
        while self.lo < len(self.incs) and self.served[self.lo]:
            self.lo += 1
        for j in range(self.lo, len(self.incs)):
            inc = self.incs[j]
            if inc.start - EARLY_S > now:
                break
            if self.served[j]:
                continue
            if open_at is not None and now <= inc.end:
                self.served[j] = True
                lead = min(EARLY_S, max(-EARLY_S, inc.start - open_at))
                r += 1.0 + lead / EARLY_S
            elif now >= inc.end:
                self.served[j] = True  # settled: never served
                r -= 1.0
        return r

    def close(self) -> float:
        """End of the recording: incidents never served are misses in replay, so they cost -1 each here."""
        left = sum(not s for s in self.served)
        self.served = [True] * len(self.served)
        return -float(left)


def teacher(svc) -> np.ndarray:
    """The classifier's target: a label is on, or starts within TARGET_AHEAD_S."""
    want = np.zeros(len(svc.t), dtype=bool)
    for inc in svc.labels:
        if inc.excluded:
            continue
        a = np.searchsorted(svc.t, inc.start - TARGET_AHEAD_S)
        b = np.searchsorted(svc.t, inc.end, side="right")
        want[a:b] = True
    return want


def dqn(services, seeds: int = 7, passes: int = 2, learn_every: int = 2, cost: float = R_COST) -> list:
    n_ratio = services[0].X.shape[1] - 2 if services else len(SIGNALS)   # the engine's signal count
    nets = []
    for seed in range(seeds):
        agent = DQNAgent(state_dim=services[0].X.shape[1] + 2, seed=seed, double=True)
        total = passes * sum(len(s.t) for s in services)
        step = 0
        rng = np.random.default_rng(seed)
        for _ in range(passes):
            for svc in [services[i] for i in rng.permutation(len(services))]:
                rw, teach = Rewards(svc, cost), teacher(svc)
                m = CaptureMachine(svc.svc, svc.t[0])
                s = prep(np.concatenate([svc.X[0], m.state(svc.t[0])]), n_ratio)
                for k in range(len(svc.t) - 1):
                    eps = max(0.05, 1.0 - step / (0.5 * total))
                    if rng.random() < eps:
                        a = int(teach[k]) if rng.random() < TEACHER_SHARE else int(rng.integers(2))
                    else:
                        a = agent.act(s, 0.0)
                    started = m.step(svc.t[k], svc.X[k, :n_ratio], a == 1)
                    closed = m.captures[-1].start if (m.open_at is None and m.captures
                                                      and m.captures[-1].end == svc.t[k]) else None
                    r = rw.step(k, m.open_at, started, closed)
                    if k == len(svc.t) - 2:
                        r += rw.close()
                    s2 = prep(np.concatenate([svc.X[k + 1], m.state(svc.t[k + 1])]), n_ratio)
                    agent.mem.add(s, a, r, s2, 0.0)
                    if step % learn_every == 0:
                        agent.learn()
                    s = s2
                    step += 1
        nets.append(agent.q)
    return nets


def classifier(services, steps: int = 500, lr: float = 0.1, l2: float = 1e-3) -> tuple[np.ndarray, float]:
    """Logistic regression: 'a label is active or starts within 30 s', balanced classes, full-batch descent."""
    Z, Y = [], []
    n_ratio = services[0].X.shape[1] - 2 if services else len(SIGNALS)
    for svc in services:
        soon = teacher(svc)
        Z.append(prep(np.concatenate([svc.X, np.zeros((len(svc.t), 2))], axis=1), n_ratio))
        Y.append(soon.astype(float))
    Z, Y = np.concatenate(Z), np.concatenate(Y)
    pos = max(Y.mean(), 1e-6)
    weight = np.where(Y > 0, 0.5 / pos, 0.5 / max(1 - pos, 1e-6))
    w, b = np.zeros(Z.shape[1]), 0.0
    for _ in range(steps):
        p = 1.0 / (1.0 + np.exp(-(Z @ w + b)))
        g = weight * (p - Y) / len(Y)
        w -= lr * (Z.T @ g + l2 * w)
        b -= lr * g.sum()
    return w, float(b)
