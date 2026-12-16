"""Golden vectors for the Go port: every row must equal what the round-3 policies decide on the same input."""
import gzip
import json

import numpy as np

from nvr.detect import IDLE_STATE
from nvr.features import SIGNALS, Normals, features
from nvr.golden import export, main
from nvr.policies import ClassifierPolicy, EitherPolicy, RulesPolicy

PARAMS = {"rules": {"scale": 1.0, "hold": 2},
          "rules_classifier": {"scale": 1.5, "hold": 3, "cut": 0.7},
          "classifier": {"w": [0.1] * 15, "b": -1.0, "cut": 0.7}}


def rows(n=900, spike_at=700):
    rng = np.random.default_rng(3)
    out = []
    for k in range(n):
        busy = spike_at <= k < spike_at + 40
        ok = k != 50
        out.append({"t": 1000.0 + k, "svc": "db1", "ok": ok,
                    "g": {"Threads_running": 2.0 + (30 if busy else rng.integers(0, 2)), "Threads_connected": 17.0,
                          "Innodb_row_lock_current_waits": 20.0 if busy else 0.0},
                    "r": {"Questions": None if k == 0 else 500.0 + rng.normal(0, 10), "Innodb_rows_read": 1000.0,
                          "Select_scan": 3.0},
                    "p99_ms": None if k < 5 else (900.0 if busy else 20.0 + rng.normal(0, 1))})
    return out


def test_golden_matches_policies():
    rs = rows()
    doc = export(rs, PARAMS)
    t, X, missing, aux = features(rs, Normals())
    rules = RulesPolicy(PARAMS["rules"])
    clf = ClassifierPolicy(np.array(PARAMS["classifier"]["w"]), PARAMS["classifier"]["b"], PARAMS["classifier"]["cut"])
    rc = EitherPolicy(RulesPolicy({k: PARAMS["rules_classifier"][k] for k in ("scale", "hold")}),
                      ClassifierPolicy(np.array(PARAMS["classifier"]["w"]), PARAMS["classifier"]["b"],
                                       PARAMS["rules_classifier"]["cut"]))
    assert doc["signals"] == list(SIGNALS) and len(doc["rows"]) == len(rs)
    fired = 0
    for k, row in enumerate(doc["rows"]):
        x = np.concatenate([X[k], IDLE_STATE])
        assert row["x"] == [float(v) for v in x]
        assert row["ratios"] == row["x"][: len(SIGNALS)]
        assert row["rules"] == bool(rules.decide(x, aux[k]))
        assert abs(row["classifier_score"] - clf.score(x)) < 1e-12
        assert row["rules_classifier"] == bool(rc.decide(x, aux[k]))
        assert row["missing"] == bool(missing[k])
        fired += row["rules"]
    assert fired > 0, "the fixture must exercise a firing"
    assert doc["rows"][50]["values"] == [None] * len(SIGNALS)


def test_main_writes_gzip(tmp_path):
    rec = tmp_path / "rec-db1.jsonl"
    rec.write_text("".join(json.dumps(r) + "\n" for r in rows(100)))
    params = tmp_path / "params.json"
    params.write_text(json.dumps(PARAMS))
    out = tmp_path / "g.json.gz"
    assert main([str(rec), str(params), str(out), "--seconds", "60"]) == 0
    doc = json.loads(gzip.decompress(out.read_bytes()))
    assert len(doc["rows"]) == 60 and doc["source"]["recording"] == "rec-db1.jsonl"
