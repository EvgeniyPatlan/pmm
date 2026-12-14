"""freeze.main and score.main on a small synthetic dev and test set written in the real file formats."""
import json
from datetime import datetime, timezone

import numpy as np

from nvr import data, freeze, score

T0 = 1_800_000_000


def write_run(base, name, seed, seconds=1800):
    rng = np.random.default_rng(seed)
    run = base / name
    run.mkdir(parents=True)
    (run / "meta.json").write_text(json.dumps({"set": base.name, "seed": seed, "finished": True}))
    for n in (1, 2, 3):
        svc = f"db{n}"
        hot, slow = set(), set()
        inject, truth, rec = [], [], []
        for s in range(700, seconds - 100, 300):
            hot.update(range(s - 20, s + 40))
            slow.update(range(s, s + 30))
            inject.append({"t": T0 + s - 20, "svc": svc, "kind": "lock", "phase": "start", "params": {}})
            inject.append({"t": T0 + s + 40, "svc": svc, "kind": "lock", "phase": "stop", "params": {}})
        for i in range(seconds):
            t = T0 + i
            running = 8.0 if i in hot else 2.0 + rng.normal(0, 0.1)
            rec.append({"t": t, "svc": svc, "ok": True,
                        "g": {"Threads_running": running, "Threads_connected": 20.0, "Innodb_row_lock_current_waits": 0.0},
                        "r": {k: 10.0 for k in ("Questions", "Connections", "Aborted_connects", "Innodb_row_lock_waits",
                                                 "Innodb_row_lock_time", "Innodb_buffer_pool_reads", "Innodb_rows_read",
                                                 "Created_tmp_disk_tables", "Select_scan")},
                        "p99_ms": 5.0})
            p99 = 80.0 if i in slow else 10.0
            stamp = datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000000000Z")
            truth.append(f"{stamp} [ {i + 1}s ] thds: 16 tps: 30.00 qps: 600.00 (r/w/o: 1/1/1) "
                         f"lat (ms,99%): {p99:.2f} err/s: 0.00 reconn/s: 0.00")
        (run / f"rec-{svc}.jsonl").write_text("\n".join(json.dumps(x) for x in rec) + "\n")
        (run / f"inject-{svc}.jsonl").write_text("\n".join(json.dumps(x) for x in inject) + "\n")
        (run / f"truth-{svc}.log").write_text("\n".join(truth) + "\n")


def test_freeze_then_score_writes_the_results(tmp_path, monkeypatch):
    root = tmp_path / "nvr"
    write_run(root / "dev", freeze.DEV_RUNS[0], 1)
    write_run(root / "dev", freeze.DEV_RUNS[1], 5)
    for i, name in enumerate(freeze.DEV_RUNS[2:]):
        write_run(root / "dev", name, 3 + 10 * i)
    write_run(root / "dev", freeze.DEV_DROPPED[0], 4)
    write_run(root / "test3", "t1", 2)
    monkeypatch.setattr(data, "RESULTS", root)
    real_dqn = freeze.train.dqn
    monkeypatch.setattr(freeze.train, "dqn", lambda dev, seeds=7, passes=2, cost=0.02: real_dqn(dev, 1, 1, cost=cost))
    monkeypatch.setattr(freeze, "EITHER_RULES", [(1.0, 3)])
    assert freeze.main() == 0
    doc = json.loads((root / "freeze.json").read_text())
    assert doc["verdict"] == freeze.PRIMARY_VERDICT and "frozen/params.json" in doc["hashes"]
    params = json.loads((root / "frozen" / "params.json").read_text())
    assert freeze.DEV_DROPPED[0] not in params["dev_runs"] and params["cost_per_capture_s"] == freeze.COST
    assert score.main() == 0
    text = (tmp_path / "NET-VS-RULES.md").read_text()
    assert "## Primary verdict:" in text and "Tuned rules" in text and "| lock |" in text
    assert "Rules + network" in text and "Recommendation (pre-registered rule)" in text
    try:
        freeze.main()
        raise AssertionError("a second freeze must be refused")
    except SystemExit as exc:
        assert "already frozen" in str(exc)
