import math

import pytest

from nvr import engines, truth
from nvr.features import AuxPg

# Real lines: pgbench 17.12 -S -R 200 -P 1 -T 40 in atc-pg, `docker logs --timestamps` format (2026-12-22).
REAL = """\
2026-12-22T16:29:04.866074895Z progress: 1.0 s, 166.9 tps, lat 0.339 ms stddev 0.151, 0 failed, lag 0.064 ms
2026-12-22T16:29:05.865202494Z progress: 2.0 s, 195.1 tps, lat 0.315 ms stddev 0.171, 0 failed, lag 0.079 ms
2026-12-22T16:29:40.866089139Z progress: 37.0 s, 209.0 tps, lat 0.578 ms stddev 0.556, 0 failed, lag 0.143 ms
2026-12-22T16:29:41.866096264Z progress: 38.0 s, 209.0 tps, lat 0.622 ms stddev 0.779, 0 failed, lag 0.119 ms
2026-12-22T16:29:42.866517125Z progress: 39.0 s, 186.0 tps, lat 0.578 ms stddev 0.656, 0 failed, lag 0.131 ms
"""


def _write(tmp_path, lines):
    p = tmp_path / "pg.log"
    p.write_text("\n".join(lines) + "\n")
    return p


def _ts(n):   # a stamp whose second matches the counter, base epoch 1000
    return f"1970-01-01T00:{(1000 + n) // 60:02d}:{(1000 + n) % 60:02d}.100Z"


def _line(n, body):
    return f"{_ts(n)} progress: {n}.0 s, {body}"


def test_pg_truth_real_lines(tmp_path):
    out = truth.parse_pgbench(_write(tmp_path, REAL.splitlines()))
    assert [r[1:] for r in out[:2]] == [(None, None)] * 2          # ramp
    assert out[-3][1] == pytest.approx(0.578 - 0.143) and out[-3][2] == 0.0   # lat - lag
    assert [t for t, *_ in out[-3:]] == [out[-3][0] + i for i in range(3)]


def test_pg_truth_formats(tmp_path):
    body = "812.0 tps, lat 2.461 ms stddev 1.020"
    lines = [_line(31, body + ", 0 failed"),
             _line(32, body + ", 2 failed, lag 0.112 ms"),
             _line(33, body + ", 0 failed, 3 skipped"),
             _line(34, body),                                   # older format
             _line(35, "812.0 tps, lat 2.4")]                    # cut mid-number
    out = truth.parse_pgbench(_write(tmp_path, lines))
    assert [(t - 1000, p, e) for t, p, e in out] == [(31, 2.461, 0.0), (32, 2.461 - 0.112, 2.0), (33, 2.461, 0.0),
                                                      (34, 2.461, 0.0)]


REAL_BACKLOG = [
    "2026-12-23T10:03:42.493068920Z progress: 3598.0 s, 929.0 tps, lat 141383.192 ms stddev 2215.093, 0 failed, lag 141365.936 ms",
    "2026-12-23T10:03:43.473103027Z progress: 3599.0 s, 359.0 tps, lat 25.141 ms stddev 41.374, 0 failed, lag 12.591 ms",
]


def test_pg_truth_latency_excludes_lag(tmp_path):
    out = truth.parse_pgbench(_write(tmp_path, REAL_BACKLOG))
    assert out[0][1] == pytest.approx(17.256, abs=1e-3) and out[1][1] == pytest.approx(12.550, abs=1e-3)


def test_pg_truth_lag_above_lat_floors(tmp_path):
    out = truth.parse_pgbench(_write(tmp_path, [_line(31, "100.0 tps, lat 1.000 ms stddev 0.1, 0 failed, lag 1.002 ms")]))
    assert out[0][1] == 0.001


def test_pg_truth_lag_with_skipped(tmp_path):
    out = truth.parse_pgbench(_write(tmp_path, [_line(31, "100.0 tps, lat 3.000 ms stddev 0.1, 0 failed, lag 1.000 ms, 4 skipped")]))
    assert out[0][1] == pytest.approx(2.0)


def test_pg_truth_stall(tmp_path):
    out = truth.parse_pgbench(_write(tmp_path, [_line(31, "0.0 tps, lat 0.000 ms stddev 0.000, 0 failed")]))
    assert out[0][1] == truth.STALL and math.isinf(out[0][1])


def test_pg_truth_ramp(tmp_path):
    lines = [_line(n, "100.0 tps, lat 1.000 ms stddev 0.100, 0 failed") for n in range(1, 32)]
    out = truth.parse_pgbench(_write(tmp_path, lines))
    assert all(r[1:] == (None, None) for r in out[:30])
    assert out[30][1:] == (1.0, 0.0)


def test_pg_truth_failed_rate(tmp_path):
    lines = [_line(31, "100.0 tps, lat 1.000 ms stddev 0.1, 0 failed"),
             _line(32, "100.0 tps, lat 1.000 ms stddev 0.1, 5 failed"),
             _line(33, "100.0 tps, lat 1.000 ms stddev 0.1, 5 failed"),   # per interval, not cumulative
             _line(2, "100.0 tps, lat 1.000 ms stddev 0.1, 1 failed")]   # counter went down: new segment
    out = truth.parse_pgbench(_write(tmp_path, lines))
    by = {t: e for t, _, e in out}
    assert by[1032] == 5.0 and by[1031] == 0.0 and by[1033] == 5.0
    assert len(out) == 4


def test_pg_truth_failed_first_line_mid_run(tmp_path):
    out = truth.parse_pgbench(_write(tmp_path, [_line(31, "100.0 tps, lat 1.000 ms stddev 0.1, 4 failed")]))
    assert out[0][2] == 4.0


def test_pg_truth_failed_after_gap(tmp_path):
    lines = [_line(31, "100.0 tps, lat 1.000 ms stddev 0.1, 0 failed"),
             _line(34, "100.0 tps, lat 1.000 ms stddev 0.1, 6 failed")]   # 32 and 33 missing
    by = {t: e for t, _, e in truth.parse_pgbench(_write(tmp_path, lines))}
    assert by[1034] == 6.0


ROW = {"t": 100.0, "svc": "pg1", "ok": True,
       "g": {"active": 3, "connections": 20, "lock_waiters": 1, "idle_in_xact": 2, "oldest_xact_age_s": 7.5,
             "client_backends": 18},
       "r": {"xact": 100.0, "blks_read": 5.0, "tup_returned": 900.0, "temp_files": None, "deadlocks_conflicts": 0.0},
       "query_mean_ms": 1.5, "max_connections": 100, "reserved": 3, "disk_busy": 0.2}


def test_pg_value_reader():
    e = engines.POSTGRESQL
    assert e.svc_prefix == "pg" and e.harmless == ("spike",) and e.parse_truth is truth.parse_pgbench
    vals = [e.value(ROW, s) for s in e.signals]
    assert vals == [3, 20, 1, 2, 7.5, 100.0, 5.0, 900.0, None, 0.0, 1.5]
    assert [e.value({"t": 1, "ok": False}, s) for s in e.signals] == [None] * 11


def test_pg_aux():
    e = engines.POSTGRESQL
    vals = [e.value(ROW, s) for s in e.signals]
    assert e.aux(ROW, vals) == AuxPg(tuple(vals), 18, 100, 3, 0.2, 100.0)
    assert e.aux({"t": 5.0, "ok": False}, [None] * 11) == AuxPg((None,) * 11, None, None, None, None, 5.0)


def test_pg_gates():
    from nvr.gates_pg import GatedRulesPolicyPg
    assert isinstance(engines.POSTGRESQL.gates(None), GatedRulesPolicyPg)
    assert engines.get("postgresql") is engines.POSTGRESQL
