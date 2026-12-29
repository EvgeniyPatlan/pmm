"""Policies compared on identical inputs (design section 6). Each sees one input row per second:
13 recording columns (nvr.features) plus 2 state columns added by replay (in a capture, time since change). `a` is the second's
nvr.features.Aux (max_connections, disk busy); the round-3 policies ignore it.
"""
import numpy as np

from nvr.features import SIGNALS

N_RATIO = len(SIGNALS)


def prep(x: np.ndarray, n_ratio: int = N_RATIO) -> np.ndarray:
    """Model input: log of each of the first `n_ratio` ratios (clipped; default MySQL's 11), shares and state as
    they are."""
    z = np.array(x, dtype=np.float64)
    z[..., :n_ratio] = np.clip(np.log(np.clip(z[..., :n_ratio], 1e-3, None)), -5.0, 5.0)
    return z


class NeverPolicy:
    def reset(self) -> None:
        pass

    def decide(self, x: np.ndarray, a=None) -> bool:
        return False


# Spec 7.5 signs as ratios to the service's own normal. Disk busy and the max_connections share are not
# per-service signals in this lab (ruling R4); aborted connections stand in for the connection sign.
RULE_SIGNS = (("Threads_running", 4.0), ("Innodb_row_lock_current_waits", 2.0), ("p99_ms", 4.0),
              ("Threads_connected", 2.0), ("Aborted_connects", 4.0))
RULE_DEFAULTS = {"scale": 1.0, "hold": 3, "confirm": 10}


class RulesPolicy:
    """Fires when two signs have held `hold` seconds, or one sign has held `confirm` seconds (detect.RatioRules).
    `signs` are (signal, limit) pairs and `signals` the engine's signal order; both default to MySQL's."""

    def __init__(self, params: dict | None = None, signs: tuple = RULE_SIGNS, signals: tuple = SIGNALS):
        self.params = {**RULE_DEFAULTS, **(params or {})}
        ix = {name: i for i, name in enumerate(signals)}
        self.signs = tuple((ix[name], limit) for name, limit in signs)
        self.runs = [0] * len(self.signs)

    def reset(self) -> None:
        self.runs = [0] * len(self.signs)

    def decide(self, x: np.ndarray, a=None) -> bool:
        scale, hold, confirm = self.params["scale"], self.params["hold"], self.params["confirm"]
        for i, (col, limit) in enumerate(self.signs):
            self.runs[i] = self.runs[i] + 1 if x[col] > limit * scale else 0
        held = sum(r >= hold for r in self.runs)
        return held >= 2 or any(r >= confirm for r in self.runs)


class ClassifierPolicy:
    def __init__(self, w: np.ndarray, b: float, cut: float, n_ratio: int = N_RATIO):
        self.w, self.b, self.cut = np.asarray(w, dtype=np.float64), float(b), float(cut)
        self.n_ratio = n_ratio

    def reset(self) -> None:
        pass

    def score(self, x: np.ndarray) -> float:
        return float(1.0 / (1.0 + np.exp(-(prep(x, self.n_ratio) @ self.w + self.b))))

    def decide(self, x: np.ndarray, a=None) -> bool:
        return self.score(x) > self.cut


class DQNPolicy:
    """Bursts when the mean over the voting networks of Q(burst) - Q(wait) is above `bias`."""

    def __init__(self, nets, bias: float = 0.0, n_ratio: int = N_RATIO):
        self.nets, self.bias, self.n_ratio = list(nets), float(bias), n_ratio

    def reset(self) -> None:
        pass

    def margin(self, x: np.ndarray) -> float:
        z = prep(x, self.n_ratio)[None, :]
        q = np.mean([n.forward(z)[0] for n in self.nets], axis=0)
        return float(q[1] - q[0])

    def decide(self, x: np.ndarray, a=None) -> bool:
        return self.margin(x) > self.bias


class EitherPolicy:
    """Rules plus a model (design 15.3): capture when either fires. Both decide every second, so the rules'
    hold counters stay correct."""

    def __init__(self, first, second):
        self.first, self.second = first, second

    def reset(self) -> None:
        self.first.reset()
        self.second.reset()

    def decide(self, x: np.ndarray, a=None) -> bool:
        fired_first = self.first.decide(x, a)
        fired_second = self.second.decide(x, a)
        return fired_first or fired_second
