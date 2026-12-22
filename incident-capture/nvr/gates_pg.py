"""The PostgreSQL rules as the agent ships them: a line-by-line port of agent/agents/atc/engine/postgresql/rules.go
(`rules.decide`, `hard`, `floor`, `planSign`, `connectionsFull`, `longTransaction`, `diskHard`), golden-checked by
engine/postgresql/golden_gates_test.go.

The ratio signs (nvr.policies.RulesPolicy with the PostgreSQL signs, the port of detect.RatioRules) see ratios capped
by floors on the normal; the plan sign and the hard limits (connections, long transaction, disk) fire on their own.
Unlike MySQL, Go does not round the floored ratios to float32. The query mean is taken as given: the recorder already
carries it, as the agent's carry does. Go's `Activity == nil` is `client_backends is None`: the hard limits then
reset the long-transaction run and leave the rising window and the disk run untouched. The replication hard limit is
left out (ruling P3: the recordings are standalone primaries); a second that carries replication data raises.
"""
from collections import deque

import numpy as np

from nvr.features import PG_SIGNALS, AuxPg
from nvr.policies import RulesPolicy

SHIPPED_RULES = {"scale": 1.0, "hold": 2, "confirm": 10}

HARD_DISK = "disk"
HARD_CONNECTIONS = "connections"
HARD_LONG_TRANSACTION = "long_transaction"

EPS = 1.0
SHARE_ABOVE = 2.0
CONNECTIONS_SHARE = 0.8
DISK_BUSY = 0.9
RISING_S = 5.0
DISK_FRESH_S = 10.0
LONG_XACT_S = 300.0
ACTIVE_FLOOR = 2.0
CONNECTIONS_FLOOR = 20.0
MEAN_FLOOR_MS = 1.0
LOCK_WAITERS_FLOOR = 6.0
PLAN_TUPLES_PER_XACT_X = 4.0
PLAN_MIN_TUPLES_PER_XACT = 1000.0
PLAN_ACTIVE_X = 2.0
PLAN_HOLD_S = 10

SIGN_LIMIT_HIGH = 4.0
SIGN_LIMIT_LOW = 2.0
RULE_SIGNS = (("active", SIGN_LIMIT_HIGH), ("lock_waiters", SIGN_LIMIT_LOW), ("query_mean_ms", SIGN_LIMIT_HIGH),
              ("connections", SIGN_LIMIT_LOW), ("temp_files_per_s", SIGN_LIMIT_HIGH))

N = len(PG_SIGNALS)
_IX = {name: i for i, name in enumerate(PG_SIGNALS)}
FLOORS = {"active": ACTIVE_FLOOR, "connections": CONNECTIONS_FLOOR, "query_mean_ms": MEAN_FLOOR_MS,
          "lock_waiters": LOCK_WAITERS_FLOOR}
DISK_SIGNS = ("active", "query_mean_ms", "lock_waiters")


def floor(ratios: list[float], vals: tuple) -> list[float]:
    """Caps each ratio at the value over its floor: (value + 1) / (floor + 1)."""
    out = list(ratios)
    for name, f in FLOORS.items():
        i = _IX[name]
        if vals[i] is not None:
            out[i] = min(out[i], (vals[i] + EPS) / (f + EPS))
    return out


def tuples_per_xact(vals: tuple) -> float | None:
    tuples, xact = vals[_IX["tup_returned_per_s"]], vals[_IX["xact_per_s"]]
    if tuples is None or xact is None:
        return None
    return tuples / max(xact, 1.0)


def plan_shift(floored: list[float], vals: tuple) -> bool:
    per_xact = tuples_per_xact(vals)
    with np.errstate(divide="ignore", invalid="ignore"):
        ratio = float(np.float64(floored[_IX["tup_returned_per_s"]]) / np.float64(floored[_IX["xact_per_s"]]))
    return per_xact is not None and per_xact >= PLAN_MIN_TUPLES_PER_XACT and ratio >= PLAN_TUPLES_PER_XACT_X


def plan_sign(floored: list[float], vals: tuple) -> bool:
    return plan_shift(floored, vals) and floored[_IX["active"]] >= PLAN_ACTIVE_X


def connections_full(a: AuxPg) -> bool:
    """Client backends at the connections share of the usable connections; False while the settings are unknown."""
    if a.client_backends is None or a.max_connections is None or a.reserved is None:
        return False
    usable = a.max_connections - a.reserved
    return usable > 0 and float(a.client_backends) >= CONNECTIONS_SHARE * float(usable)


def _gauge(a: AuxPg, name: str) -> float:
    v = a.values[_IX[name]]
    return 0.0 if v is None else float(v)


def long_transaction(a: AuxPg) -> bool:
    oldest = a.values[_IX["oldest_xact_age_s"]]
    return _gauge(a, "idle_in_xact") >= 1 and oldest is not None and oldest >= LONG_XACT_S


def db_above_normal(floored: list[float]) -> bool:
    return any(floored[_IX[name]] > SHARE_ABOVE for name in DISK_SIGNS)


class GatedRulesPolicyPg:
    """`rules` of rules.go for one service; `last_hard` names the hard limit of the last second, or ""."""

    def __init__(self, params: dict | None = None):
        self.params = {**SHIPPED_RULES, **(params or {})}
        self.reset()

    def reset(self) -> None:
        self.ratio = RulesPolicy(self.params, signs=RULE_SIGNS, signals=PG_SIGNALS)
        self.plan = 0
        self.active: deque[tuple[float, float]] = deque()
        self.disk: tuple[float, float] | None = None
        self.disk_run = 0
        self.long_run = 0
        self.last_hard = ""

    def decide(self, x: np.ndarray, a: AuxPg) -> bool:
        if a is None or a.t is None:
            raise ValueError("the gated rules need the second's AuxPg with its time")
        if a.replication is not None:
            raise ValueError("a row with replication data: the replication hard limit is not ported (ruling P3)")
        floored = floor([float(v) for v in x[:N]], a.values)
        gated = np.array(x, dtype=np.float64)
        for i in range(N):
            gated[i] = min(float(x[i]), floored[i])
        fire = self.ratio.decide(gated)
        self.plan += 1
        if not plan_sign(floored, a.values):
            self.plan = 0
        self.last_hard = self._hard(a, floored)
        return bool(fire or self.plan >= PLAN_HOLD_S or self.last_hard != "")

    def _hard(self, a: AuxPg, floored: list[float]) -> str:
        if a.client_backends is None:
            self.long_run = 0
            return ""
        self.long_run += 1
        if not long_transaction(a):
            self.long_run = 0
        disk = self._disk_hard(a, _gauge(a, "active"), floored)
        if connections_full(a):
            return HARD_CONNECTIONS
        if self.long_run >= self.params["confirm"]:
            return HARD_LONG_TRANSACTION
        if disk:
            return HARD_DISK
        return ""

    def _disk_hard(self, a: AuxPg, active: float, floored: list[float]) -> bool:
        while self.active and self.active[0][0] < a.t - RISING_S:
            self.active.popleft()
        self.active.append((a.t, active))
        if a.disk_busy is not None:
            self.disk = (a.t, a.disk_busy)
        rising = active > self.active[0][1]
        if self.disk is not None and a.t - self.disk[0] <= DISK_FRESH_S and self.disk[1] > DISK_BUSY:
            self.disk_run += 1
        else:
            self.disk_run = 0
        return self.disk_run >= self.params["confirm"] and rising and db_above_normal(floored)
