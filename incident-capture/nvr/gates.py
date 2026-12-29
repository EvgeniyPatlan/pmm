"""The MySQL rules as the agent ships them: a line-by-line port of agent/agents/atc/engine/mysql/rules.go
(`rules.decide`, `hard`, `floor`, `planSign`), golden-checked by engine/mysql/golden_gates_test.go.

The ratio signs (nvr.policies.RulesPolicy, the port of detect.RatioRules) see ratios capped by floors on the
normal; the plan sign and the two hard limits (connections, disk) fire on their own. Ratio columns arrive as
float32, as Go's f32. The p99 value is taken as given: the recorder already holds it between reports, as the
agent's p99 carry does. A missing second (all values None) is Go's `Status == nil`: no hard limit and no change
to the rising window or the disk run.
"""
from collections import deque

import numpy as np

from nvr.features import SIGNALS, Aux
from nvr.policies import RulesPolicy

SHIPPED_RULES = {"scale": 1.0, "hold": 2, "confirm": 10}

HARD_DISK = "disk"
HARD_CONNECTIONS = "connections"

EPS = 1.0
SHARE_ABOVE = 2.0
CONNECTIONS_SHARE = 0.8
DISK_BUSY = 0.9
RISING_S = 5.0
DISK_FRESH_S = 10.0
RUNNING_FLOOR = 2.0
CONNECTED_FLOOR = 20.0
P99_FLOOR_MS = 10.0
PLAN_ROWS_PER_QUESTION_X = 4.0
PLAN_MIN_ROWS_PER_QUESTION = 100.0
PLAN_RUNNING_X = 2.0
PLAN_HOLD_S = 10

N = len(SIGNALS)
_IX = {name: i for i, name in enumerate(SIGNALS)}
FLOORS = {"Threads_running": RUNNING_FLOOR, "Threads_connected": CONNECTED_FLOOR, "p99_ms": P99_FLOOR_MS}
DISK_SIGNS = ("Threads_running", "p99_ms", "Innodb_row_lock_current_waits")


def _f32(v: float) -> float:
    return float(np.float32(v))


def floor(ratios: list[float], vals: tuple) -> list[float]:
    """Caps each ratio at the value over its floor: (value + 1) / (floor + 1)."""
    out = list(ratios)
    for name, f in FLOORS.items():
        i = _IX[name]
        if vals[i] is not None:
            out[i] = min(out[i], (vals[i] + EPS) / (f + EPS))
    return out


def rows_per_question(vals: tuple) -> float | None:
    rows, questions = vals[_IX["Innodb_rows_read"]], vals[_IX["Questions"]]
    if rows is None or questions is None:
        return None
    return rows / max(questions, 1.0)


def plan_sign(floored: list[float], vals: tuple) -> bool:
    per_q = rows_per_question(vals)
    with np.errstate(divide="ignore", invalid="ignore"):
        ratio = float(np.float64(floored[_IX["Innodb_rows_read"]]) / np.float64(floored[_IX["Questions"]]))
    return (per_q is not None and per_q >= PLAN_MIN_ROWS_PER_QUESTION and ratio >= PLAN_ROWS_PER_QUESTION_X
            and floored[_IX["Threads_running"]] >= PLAN_RUNNING_X)


def db_above_normal(floored: list[float]) -> bool:
    return any(floored[_IX[name]] > SHARE_ABOVE for name in DISK_SIGNS)


class GatedRulesPolicy:
    """`rules` of rules.go for one service; `last_hard` names the hard limit of the last second, or ""."""

    def __init__(self, params: dict | None = None):
        self.params = {**SHIPPED_RULES, **(params or {})}
        self.reset()

    def reset(self) -> None:
        self.ratio = RulesPolicy(self.params)
        self.plan = 0
        self.running: deque[tuple[float, float]] = deque()
        self.disk: tuple[float, float] | None = None
        self.disk_run = 0
        self.last_hard = ""

    def decide(self, x: np.ndarray, a: Aux) -> bool:
        if a is None or a.t is None:
            raise ValueError("the gated rules need the second's Aux with its time")
        floored = floor([float(v) for v in x[:N]], a.values)
        gated = np.array(x, dtype=np.float64)
        for i in range(N):
            gated[i] = min(float(x[i]), _f32(floored[i]))
        fire = self.ratio.decide(gated)
        self.plan += 1
        if not plan_sign(floored, a.values):
            self.plan = 0
        self.last_hard = self._hard(a, floored)
        return bool(fire or self.plan >= PLAN_HOLD_S or self.last_hard != "")

    def _hard(self, a: Aux, floored: list[float]) -> str:
        if all(v is None for v in a.values):
            return ""
        connected = a.values[_IX["Threads_connected"]] or 0.0
        running = a.values[_IX["Threads_running"]] or 0.0
        if a.max_connections > 0 and connected > CONNECTIONS_SHARE * float(a.max_connections):
            return HARD_CONNECTIONS
        while self.running and self.running[0][0] < a.t - RISING_S:
            self.running.popleft()
        self.running.append((a.t, running))
        if a.disk_busy is not None:
            self.disk = (a.t, a.disk_busy)
        rising = running > self.running[0][1]
        if self.disk is not None and a.t - self.disk[0] <= DISK_FRESH_S and self.disk[1] > DISK_BUSY:
            self.disk_run += 1
        else:
            self.disk_run = 0
        if self.disk_run >= self.params["confirm"] and rising and db_above_normal(floored):
            return HARD_DISK
        return ""
