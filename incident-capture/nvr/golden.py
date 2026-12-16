"""Golden vectors for the Go port of normals, features, rules and the classifier (stage 2 plan, Task 5).

`python -m nvr.golden <rec-*.jsonl> <params.json> <out.json.gz> [--seconds N]` replays the first N seconds of one
service's recording through the round-3 code and writes, per row: the raw values, the policy input x (features
plus the idle capture-machine state, as round 3 asked), and what each policy decided. No new logic.
"""
import argparse
import gzip
import json
from pathlib import Path

import numpy as np

from nvr.detect import IDLE_STATE
from nvr.features import SIGNALS, Normals, _value, features
from nvr.policies import ClassifierPolicy, EitherPolicy, RulesPolicy


def _policies(params: dict):
    c = params["classifier"]
    rules = RulesPolicy(params["rules"])
    clf = ClassifierPolicy(np.array(c["w"]), c["b"], c["cut"])
    rc_rules = {k: v for k, v in params["rules_classifier"].items() if k != "cut"}
    rc = EitherPolicy(RulesPolicy(rc_rules), ClassifierPolicy(np.array(c["w"]), c["b"], params["rules_classifier"]["cut"]))
    return rules, clf, rc


def export(rows: list[dict], params: dict) -> dict:
    t, X, missing, aux = features(rows, Normals())
    rules, clf, rc = _policies(params)
    out = []
    for k, row in enumerate(rows):
        x = np.concatenate([X[k], IDLE_STATE])
        out.append({"t": float(t[k]), "missing": bool(missing[k]),
                    "values": [_value(row, name) for name in SIGNALS],
                    "ratios": [float(v) for v in x[: len(SIGNALS)]],
                    "x": [float(v) for v in x],
                    "rules": bool(rules.decide(x, aux[k])),
                    "classifier_score": float(clf.score(x)),
                    "rules_classifier": bool(rc.decide(x, aux[k]))})
    return {"signals": list(SIGNALS), "params": params, "rows": out}


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="python -m nvr.golden")
    p.add_argument("recording")
    p.add_argument("params")
    p.add_argument("out")
    p.add_argument("--seconds", type=int, default=3600)
    a = p.parse_args(argv)
    rows = [json.loads(line) for line in Path(a.recording).read_text().splitlines() if line.strip()][: a.seconds]
    params = json.loads(Path(a.params).read_text())
    doc = export(rows, {k: params[k] for k in ("rules", "rules_classifier", "classifier")})
    doc["source"] = {"recording": Path(a.recording).name, "run": Path(a.recording).parent.name, "seconds": len(rows)}
    Path(a.out).write_bytes(gzip.compress(json.dumps(doc).encode()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
