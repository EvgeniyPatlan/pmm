"""Golden vectors for the Go port of normals, features, rules and the classifier (stage 2 plan, Task 5).

`python -m nvr.golden <rec-*.jsonl> <params.json> <out.json.gz> [--seconds N]` replays the first N seconds of one
service's recording through the round-3 code and writes, per row: the raw values, the policy input x (features
plus the idle capture-machine state, as round 3 asked), and what each policy decided. No new logic.

With `--gates` it writes the gated rules' vectors instead (engine/mysql/testdata/golden-gates.json.gz): the rows
carry the trace test's gate overlay (agent/agents/atc/trace_test.go goldenSamples) and, per row, the shipped gated
rules' decision and hard limit, and the assist decision (gated rules at the assist scale and hold, or the
classifier above the assist cut).

`python -m nvr.golden --engine postgresql <rec-pgN.jsonl> <out.json.gz>` writes the PostgreSQL gated rules' vectors
(engine/postgresql/testdata/golden-pg-gates.json.gz) from a pg-trial recording: the first PG_SECONDS rows with the
PG overlay below, the gate inputs per row, the shipped decision and hard limit, and the assist decision. There is no
PostgreSQL model yet, so the assist decision is the gated rules at PG_ASSIST alone.

With `--classifier <round_pg1/params.json>` it writes the PG-1 vectors instead (engine/postgresql/testdata/
golden-pg1.json.gz): the same rows and overlay, and per row the signals' ratios, the features (x), the classifier
score, and two decisions that must not be confused: `assist_rules_only` (the gated rules at the assist scale and
hold, no classifier) and `assist` (that OR the classifier above the assist cut: the full assist decision).
"""
import argparse
import gzip
import json
from pathlib import Path

import numpy as np

from nvr.detect import IDLE_STATE
from nvr.engines import MYSQL, POSTGRESQL, Engine
from nvr.features import Normals, features
from nvr.gates import SHIPPED_RULES
from nvr.policies import ClassifierPolicy, EitherPolicy, RulesPolicy

# The trace test's overlay, so that each hard limit occurs in the round-3 golden rows.
GATE_MAX_CONNECTIONS, GATE_DISK_BUSY = 151, 0.2
CONN_WINDOW, CONN_WINDOW_MAX = range(100, 105), 15
DISK_WINDOW, DISK_WINDOW_BUSY = range(2716, 2734), 0.95

# The PostgreSQL overlay, so that each hard limit occurs in the pg-trial rows; other rows keep their recorded inputs.
PG_SECONDS = 900
PG_CONN_WINDOW, PG_CONN = range(400, 415), {"client_backends": 80, "max_connections": 100, "reserved": 0}
PG_LONG_WINDOW, PG_LONG = range(600, 615), {"idle_in_xact": 1, "oldest_xact_age_s": 320.0}
PG_DISK_WINDOW, PG_DISK_BUSY = range(160, 178), 0.95
PG_ASSIST = {"scale": 0.5, "hold": 3, "confirm": 10}


def _policies(params: dict):
    c = params["classifier"]
    rules = RulesPolicy(params["rules"])
    clf = ClassifierPolicy(np.array(c["w"]), c["b"], c["cut"])
    rc_rules = {k: v for k, v in params["rules_classifier"].items() if k != "cut"}
    rc = EitherPolicy(RulesPolicy(rc_rules), ClassifierPolicy(np.array(c["w"]), c["b"], params["rules_classifier"]["cut"]))
    return rules, clf, rc


def export(rows: list[dict], params: dict, engine: Engine = MYSQL) -> dict:
    t, X, missing, aux = features(rows, Normals(n_signals=len(engine.signals)), engine)
    rules, clf, rc = _policies(params)
    out = []
    for k, row in enumerate(rows):
        x = np.concatenate([X[k], IDLE_STATE])
        out.append({"t": float(t[k]), "missing": bool(missing[k]),
                    "values": [engine.value(row, name) for name in engine.signals],
                    "ratios": [float(v) for v in x[: len(engine.signals)]],
                    "x": [float(v) for v in x],
                    "rules": bool(rules.decide(x, aux[k])),
                    "classifier_score": float(clf.score(x)),
                    "rules_classifier": bool(rc.decide(x, aux[k]))})
    return {"signals": list(engine.signals), "params": params, "rows": out}


def gate_overlay(rows: list[dict]) -> list[dict]:
    """Copies of rows with the gate inputs the trace test sets; missing rows carry none, as there."""
    out = []
    for k, row in enumerate(rows):
        if not row.get("ok"):
            out.append(row)
            continue
        out.append({**row, "max_connections": CONN_WINDOW_MAX if k in CONN_WINDOW else GATE_MAX_CONNECTIONS,
                    "disk_busy": DISK_WINDOW_BUSY if k in DISK_WINDOW else GATE_DISK_BUSY})
    return out


def export_gates(rows: list[dict], params: dict, engine: Engine = MYSQL) -> dict:
    rows = gate_overlay(rows)
    t, X, missing, aux = features(rows, Normals(n_signals=len(engine.signals)), engine)
    c, rc = params["classifier"], params["rules_classifier"]
    assist = {"scale": rc["scale"], "hold": rc["hold"], "confirm": SHIPPED_RULES["confirm"], "cut": rc["cut"]}
    shipped = engine.gates(SHIPPED_RULES)
    gated = engine.gates({k: v for k, v in assist.items() if k != "cut"})
    clf = ClassifierPolicy(np.array(c["w"]), c["b"], assist["cut"])
    out = []
    for k, row in enumerate(rows):
        x = np.concatenate([X[k], IDLE_STATE])
        fire = shipped.decide(x, aux[k])
        assisting = gated.decide(x, aux[k])
        out.append({"t": float(t[k]), "missing": bool(missing[k]),
                    "values": [engine.value(row, name) for name in engine.signals],
                    "x": [float(v) for v in x],
                    "gated_rules": fire, "hard": shipped.last_hard,
                    "classifier_score": float(clf.score(x)),
                    "assist": bool(assisting or clf.decide(x))})
    return {"signals": list(engine.signals),
            "params": {"rules": dict(SHIPPED_RULES), "assist": assist, "classifier": {"w": c["w"], "b": c["b"]}},
            "rows": out}


def pg_overlay(rows: list[dict]) -> list[dict]:
    """Copies of rows with the PostgreSQL gate overlay; missing rows carry none."""
    out = []
    for k, row in enumerate(rows):
        if not row.get("ok"):
            out.append(row)
            continue
        row = {**row, "g": dict(row.get("g") or {})}
        if k in PG_CONN_WINDOW:
            row["g"]["client_backends"] = PG_CONN["client_backends"]
            row["max_connections"], row["reserved"] = PG_CONN["max_connections"], PG_CONN["reserved"]
        if k in PG_LONG_WINDOW:
            row["g"].update(PG_LONG)
        if k in PG_DISK_WINDOW:
            row["disk_busy"] = PG_DISK_BUSY
        out.append(row)
    return out


def export_gates_pg(rows: list[dict], assist: dict) -> dict:
    """The PostgreSQL gated rules' vectors: shipped decision and hard limit, and the gated rules at `assist`."""
    engine = POSTGRESQL
    rows = pg_overlay(rows)
    t, X, missing, aux = features(rows, Normals(n_signals=len(engine.signals)), engine)
    shipped, gated = engine.gates(SHIPPED_RULES), engine.gates(assist)
    out = []
    for k, a in enumerate(aux):
        x = np.concatenate([X[k], IDLE_STATE])
        fire = shipped.decide(x, a)
        out.append({"t": float(t[k]), "missing": bool(missing[k]), "values": list(a.values),
                    "x": [float(v) for v in x],
                    "client_backends": a.client_backends, "max_connections": a.max_connections,
                    "reserved": a.reserved, "disk_busy": a.disk_busy,
                    "gated_rules": bool(fire), "hard": shipped.last_hard, "assist": bool(gated.decide(x, a))})
    return {"signals": list(engine.signals), "params": {"rules": dict(SHIPPED_RULES), "assist": dict(assist)},
            "rows": out}


def export_pg1(rows: list[dict], params: dict) -> dict:
    """The PostgreSQL PG-1 vectors: ratios, features, classifier score, rules-only and full assist decisions.
    `params` is round_pg1/params.json (`assist`, `classifier`)."""
    engine = POSTGRESQL
    a, c = params["assist"], params["classifier"]
    rows = pg_overlay(rows)
    t, X, missing, aux = features(rows, Normals(n_signals=len(engine.signals)), engine)
    rules = engine.gates({"scale": a["scale"], "hold": a["hold"], "confirm": a["confirm"]})
    clf = ClassifierPolicy(np.array(c["w"]), c["b"], a["cut"], n_ratio=len(engine.signals))
    out = []
    for k, ax in enumerate(aux):
        x = np.concatenate([X[k], IDLE_STATE])
        rules_only = bool(rules.decide(x, ax))
        out.append({"t": float(t[k]), "missing": bool(missing[k]), "values": list(ax.values),
                    "ratios": [float(v) for v in x[: len(engine.signals)]], "x": [float(v) for v in x],
                    "client_backends": ax.client_backends, "max_connections": ax.max_connections,
                    "reserved": ax.reserved, "disk_busy": ax.disk_busy,
                    "classifier_score": float(clf.score(x)),
                    "assist_rules_only": rules_only, "assist": bool(rules_only or clf.decide(x))})
    return {"signals": list(engine.signals),
            "params": {"assist": dict(a), "classifier": {"w": list(c["w"]), "b": c["b"]}}, "rows": out}


def read_rows(path: Path, seconds: int) -> list[dict]:
    return [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()][:seconds]


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="python -m nvr.golden")
    p.add_argument("recording")
    p.add_argument("files", nargs="+", metavar="[params] out", help="mysql: params.json out; postgresql: out")
    p.add_argument("--seconds", type=int, help="rows to read (mysql 3600, postgresql PG_SECONDS)")
    p.add_argument("--gates", action="store_true", help="write the gated rules' vectors")
    p.add_argument("--classifier", help="postgresql: round_pg1/params.json; writes the PG-1 vectors")
    p.add_argument("--engine", choices=("mysql", "postgresql"), default="mysql")
    a = p.parse_args(argv)
    if a.engine == "postgresql":
        if len(a.files) != 1:
            p.error("--engine postgresql takes the recording and the output file")
        a.out = a.files[0]
        rows = read_rows(a.recording, a.seconds or PG_SECONDS)
        if a.classifier:
            doc = export_pg1(rows, json.loads(Path(a.classifier).read_text()))
        else:
            doc = export_gates_pg(rows, PG_ASSIST)
        rec = Path(a.recording).resolve()
        doc["source"] = {"recording": rec.name, "run": rec.parent.name, "set": rec.parent.parent.name,
                         "seconds": len(rows)}
        Path(a.out).write_bytes(gzip.compress(json.dumps(doc).encode(), mtime=0))
        return 0
    if a.classifier:
        p.error("--classifier needs --engine postgresql")
    if len(a.files) != 2:
        p.error("mysql takes the recording, params.json and the output file")
    params_path, a.out = a.files
    rows = read_rows(a.recording, a.seconds or 3600)
    params = json.loads(Path(params_path).read_text())
    if a.gates:
        doc = export_gates(rows, {k: params[k] for k in ("rules_classifier", "classifier")})
    else:
        doc = export(rows, {k: params[k] for k in ("rules", "rules_classifier", "classifier")})
    doc["source"] = {"recording": Path(a.recording).name, "run": Path(a.recording).parent.name, "seconds": len(rows)}
    Path(a.out).write_bytes(gzip.compress(json.dumps(doc).encode()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
