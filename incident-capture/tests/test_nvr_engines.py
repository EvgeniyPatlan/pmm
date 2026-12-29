"""The engine record: MySQL stays what the constants say, and the round-3 goldens reproduce byte for byte."""
import gzip
import json
import os
from pathlib import Path

import numpy as np
import pytest

from nvr import data, engines, features
from nvr.engines import MYSQL
from nvr.features import Normals
from nvr.golden import export, export_gates

REPO_GOLDEN = Path(__file__).resolve().parents[2] / "agent/agents/atc/engine/mysql/testdata"
GOLDEN_DIRS = (Path("/work/golden-mysql"), REPO_GOLDEN)
RESULTS = Path(os.environ.get("NVR_RESULTS", "/work/results/nvr"))


def _recording(n=700):
    rng = np.random.default_rng(7)
    return [{"t": 1000.0 + k, "svc": "db1", "ok": k != 30,
             "g": {"Threads_running": 2.0 + rng.integers(0, 3), "Threads_connected": 17.0,
                   "Innodb_row_lock_current_waits": float(k % 7 == 0)},
             "r": {"Questions": 500.0 + rng.normal(0, 10), "Innodb_rows_read": 1000.0, "Select_scan": 3.0},
             "p99_ms": 20.0 + rng.normal(0, 1)} for k in range(n)]


def test_mysql_engine_matches_constants():
    assert MYSQL.signals == features.SIGNALS
    assert MYSQL.svc_prefix == "db"
    assert MYSQL.harmful == ("lock", "conn", "cpu", "query")
    assert MYSQL.harmless == ("spike",)
    assert engines.get("mysql") is MYSQL
    with pytest.raises(ValueError):
        engines.get("nope")


def test_features_default_is_mysql():
    rows = _recording()
    a = features.features(rows, Normals())
    b = features.features(rows, Normals(), MYSQL)
    for x, y in zip(a[:3], b[:3]):
        assert np.array_equal(x, y)
    assert a[3] == b[3]


def test_features_refuses_mismatched_normals():
    with pytest.raises(ValueError):
        features.features(_recording(5), Normals(n_signals=3), MYSQL)


def _fake_run(tmp_path, meta, prefix):
    run = tmp_path / "dev" / "r1"
    run.mkdir(parents=True)
    (run / "meta.json").write_text(json.dumps(meta))
    (run / f"rec-{prefix}1.jsonl").write_text("\n".join(json.dumps(r) for r in _recording(20)))
    (run / f"truth-{prefix}1.log").write_text("")
    return run


def test_load_run_reads_engine_from_meta(tmp_path, monkeypatch):
    pg = engines.Engine(**{**MYSQL.__dict__, "name": "postgresql", "svc_prefix": "pg"})
    monkeypatch.setitem(engines._ENGINES, "postgresql", pg)
    out = data.load_run(_fake_run(tmp_path / "a", {"engine": "postgresql"}, "pg"))
    assert [s.svc for s in out] == ["pg1"]
    out = data.load_run(_fake_run(tmp_path / "b", {}, "db"))
    assert [s.svc for s in out] == ["db1"]


def _golden(name):
    for d in GOLDEN_DIRS:
        if (d / name).exists():
            return d / name
    pytest.skip(f"{name} not found (lab.sh unit mounts it at /work/golden-mysql)")


def _round3_rows(doc):
    src = doc["source"]
    rec = RESULTS / "dev" / src["run"] / src["recording"]
    if not rec.exists():
        pytest.skip(f"round-3 recording {rec} not mounted (set NVR_RESULTS to the lab results/nvr)")
    return [json.loads(line) for line in rec.read_text().splitlines() if line.strip()][: src["seconds"]]



def _same_bytes(got: bytes, want: bytes) -> None:
    """Byte-equal except the gzip header's mtime (bytes 4-7), which the generating run stamped."""
    assert got[:4] + got[8:] == want[:4] + want[8:]
    assert gzip.decompress(got) == gzip.decompress(want)


def test_golden_reproduces_round3():
    path = _golden("golden-round3.json.gz")
    want = json.loads(gzip.decompress(path.read_bytes()))
    rows = _round3_rows(want)
    doc = export(rows, want["params"])
    doc["source"] = want["source"]
    _same_bytes(gzip.compress(json.dumps(doc).encode()), path.read_bytes())

    gpath = _golden("golden-gates.json.gz")
    gwant = json.loads(gzip.decompress(gpath.read_bytes()))
    a = gwant["params"]["assist"]
    gdoc = export_gates(rows, {"classifier": gwant["params"]["classifier"],
                               "rules_classifier": {k: a[k] for k in ("scale", "hold", "cut")}})
    gdoc["source"] = gwant["source"]
    _same_bytes(gzip.compress(json.dumps(gdoc).encode()), gpath.read_bytes())
