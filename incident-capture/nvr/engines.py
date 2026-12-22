"""Per-engine record: what differs between MySQL and PostgreSQL in the lab's training and replay code.

The signals and how a row yields them, the Aux the gated rules read, the service name prefix of the recordings, the
fault kinds, the shipped gated-rules policy and the truth-log parser. features, data and golden take an Engine;
MYSQL holds today's constants, so MySQL behaviour is unchanged. This module imports features, gates, truth and
schedule; none of them imports it at module level.
"""
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from nvr import features, gates, truth
from nvr.schedule import HARMFUL, HARMLESS


@dataclass(frozen=True)
class Engine:
    name: str
    signals: tuple[str, ...]
    value: Callable[[dict, str], float | None]       # one raw signal of a recorder row; None when missing
    aux: Callable[[dict, list], Any]                 # (row, raw values) -> the engine's Aux for the gated rules
    svc_prefix: str                                  # recording file prefix: "db" -> rec-db1.jsonl
    harmful: tuple[str, ...]
    harmless: tuple[str, ...]
    gates: Callable[[dict | None], Any]              # params -> the gated-rules policy
    parse_truth: Callable[[Path], list]


MYSQL = Engine(
    name="mysql",
    signals=features.SIGNALS,
    value=features._value,
    aux=features._aux,
    svc_prefix="db",
    harmful=HARMFUL,
    harmless=HARMLESS,
    gates=lambda params=None: gates.GatedRulesPolicy(params),
    parse_truth=truth.parse_truth,
)

def _pg_gates_pending(params=None):
    raise NotImplementedError("PostgreSQL gated rules arrive in Task 6")


POSTGRESQL = Engine(
    name="postgresql",
    signals=features.PG_SIGNALS,
    value=features._pg_value,
    aux=features._pg_aux,
    svc_prefix="pg",
    harmful=("lock", "conn", "plan", "temp", "cpu"),
    harmless=("spike",),
    gates=_pg_gates_pending,
    parse_truth=truth.parse_pgbench,
)

_ENGINES: dict[str, Engine] = {MYSQL.name: MYSQL, POSTGRESQL.name: POSTGRESQL}


def get(name: str) -> Engine:
    try:
        return _ENGINES[name]
    except KeyError:
        raise ValueError(f"unknown engine {name!r}; known: {', '.join(sorted(_ENGINES))}") from None
