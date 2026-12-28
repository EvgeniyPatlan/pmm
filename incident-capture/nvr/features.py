"""Policy inputs from recorder rows (design 13.2, ruling R4: per-service MySQL signals only).

13 columns per second: 11 signals as (value + eps) / (normal + eps), then the share of the last 60 s and
300 s in which any signal was above 2x normal. The two state columns (current burst state, seconds since it
changed) depend on the policy and are added during replay. Normals are plain trailing 10-min medians, recomputed
every 10 s (a fault lasts at most 90 s, so the median ignores it; excluding values above 4x dragged the normal
of spread-out signals such as p99_ms to the bottom of their range); frozen normals stop updating once the
10-min warm-up is over. Missing rows read as normal (1.0) and are flagged.
"""
from collections import deque
from dataclasses import dataclass
from typing import TYPE_CHECKING

import numpy as np

if TYPE_CHECKING:
    from nvr.engines import Engine

SIGNALS = ("Threads_running", "Threads_connected", "Innodb_row_lock_current_waits", "Innodb_row_lock_waits",
           "Innodb_row_lock_time", "Questions", "Innodb_buffer_pool_reads", "Innodb_rows_read", "Select_scan",
           "Aborted_connects", "p99_ms")
GAUGE = {"Threads_running", "Threads_connected", "Innodb_row_lock_current_waits"}
EPS = {name: 1.0 for name in SIGNALS}
N_BASE = len(SIGNALS) + 2
EPS_DEFAULT = 1.0               # every engine's signals use the same eps
WINDOW_S = 600
WARMUP_S = 600
SHARE_ABOVE = 2.0
RECOMPUTE_S = 10
DEFAULT_MAX_CONNECTIONS = 151   # the server default; old recordings never stored it (ruling R4)


@dataclass(frozen=True)
class Aux:
    """What the gated rules read besides the 13 feature columns, for one second."""
    values: tuple[float | None, ...]   # raw SIGNALS values; all None for a missing row
    max_connections: int
    disk_busy: float | None            # busiest disk's busy share; None when not recorded
    t: float | None = None             # the row's time: the gated rules' windows are in seconds, rows are not


def _aux(row: dict, values: list[float | None]) -> Aux:
    mc = row.get("max_connections")
    return Aux(tuple(values), int(mc) if mc else DEFAULT_MAX_CONNECTIONS, row.get("disk_busy"), row["t"])


PG_SIGNALS = ("active", "connections", "lock_waiters", "idle_in_xact", "oldest_xact_age_s", "xact_per_s",
              "blks_read_per_s", "tup_returned_per_s", "temp_files_per_s", "deadlocks_conflicts_per_s",
              "query_mean_ms")   # the order of agent/agents/atc/engine/postgresql/signals.go
PG_GAUGE = {"active", "connections", "lock_waiters", "idle_in_xact", "oldest_xact_age_s"}


@dataclass(frozen=True)
class AuxPg:
    """What the PostgreSQL gated rules read besides the feature columns, for one second."""
    values: tuple[float | None, ...]   # raw PG_SIGNALS values; all None for a missing row
    client_backends: int | None
    max_connections: int | None
    reserved: int | None
    disk_busy: float | None
    t: float | None = None
    replication: dict | None = None    # a standby's state; the recorder reads none (ruling P3)


def _pg_aux(row: dict, values: list[float | None]) -> AuxPg:
    if not row.get("ok"):
        return AuxPg(tuple(None for _ in values), None, None, None, None, row.get("t"))
    g = row.get("g") or {}

    def _int(v):
        return int(v) if v is not None else None
    return AuxPg(tuple(values), _int(g.get("client_backends")), _int(row.get("max_connections")),
                 _int(row.get("reserved")), row.get("disk_busy"), row.get("t"), row.get("replication"))


def _pg_value(row: dict, name: str) -> float | None:
    if not row.get("ok"):
        return None
    if name == "query_mean_ms":
        return row.get("query_mean_ms")
    if name in PG_GAUGE:
        return (row.get("g") or {}).get(name)
    return (row.get("r") or {}).get(name.removesuffix("_per_s"))


def _value(row: dict, name: str) -> float | None:
    if not row.get("ok"):
        return None
    if name == "p99_ms":
        return row.get("p99_ms")
    src = row.get("g") if name in GAUGE else row.get("r")
    return (src or {}).get(name)


class Normals:
    def __init__(self, window_s: int = WINDOW_S, warmup_s: int = WARMUP_S, frozen: bool = False,
                 n_signals: int = len(SIGNALS)):
        self.n_signals = n_signals
        self.window_s = window_s
        self.warmup_s = warmup_s
        self.frozen = frozen
        self._hist = [deque() for _ in range(n_signals)]
        self._normal = [None] * n_signals
        self._at = None
        self._first = None

    def ratios(self, t: float, values: list[float | None]) -> np.ndarray:
        if self._first is None:
            self._first = t
        if self._at is None or t - self._at >= RECOMPUTE_S:
            self._recompute(t)
        warming = t - self._first < self.warmup_s
        learning = warming or not self.frozen
        out = np.ones(self.n_signals)
        for i, v in enumerate(values):
            if v is None:
                continue
            n = self._normal[i]
            if n is not None:
                out[i] = (v + EPS_DEFAULT) / (n + EPS_DEFAULT)
            if learning:
                self._hist[i].append((t, v))
                if n is None:
                    self._normal[i] = v
        return out

    def _recompute(self, t: float) -> None:
        self._at = t
        for i, h in enumerate(self._hist):
            if not (self.frozen and self._first is not None and t - self._first >= self.warmup_s):
                while h and h[0][0] < t - self.window_s:
                    h.popleft()
            if h:
                self._normal[i] = float(np.median([v for _, v in h]))


def features(rows: list[dict], normals: Normals, engine: "Engine | None" = None
             ) -> tuple[np.ndarray, np.ndarray, np.ndarray, list]:
    """Feature matrix of one service's rows; `engine` (default MySQL) names the signals and builds the Aux."""
    if engine is None:
        from nvr.engines import MYSQL   # engines imports this module, so the import is late
        engine = MYSQL
    ns = len(engine.signals)
    if normals.n_signals != ns:
        raise ValueError(f"Normals for {normals.n_signals} signals, engine {engine.name} has {ns}")
    n = len(rows)
    t = np.zeros(n)
    X = np.ones((n, ns + 2), dtype=np.float32)
    missing = np.zeros(n, dtype=bool)
    aux: list = []
    flags60: deque[bool] = deque(maxlen=60)
    flags300: deque[bool] = deque(maxlen=300)
    for k, row in enumerate(rows):
        t[k] = row["t"]
        values = [engine.value(row, name) for name in engine.signals]
        missing[k] = not row.get("ok")
        aux.append(engine.aux(row, values))
        r = normals.ratios(row["t"], values)
        X[k, :ns] = r
        flag = bool(np.any(r > SHARE_ABOVE))
        flags60.append(flag)
        flags300.append(flag)
        X[k, ns] = sum(flags60) / 60.0
        X[k, ns + 1] = sum(flags300) / 300.0
    return t, X, missing, aux
