import numpy as np
import pytest

from nvr.features import DEFAULT_MAX_CONNECTIONS, N_BASE, Aux, SIGNALS, Normals, features
from nvr.truth import labels, parse_truth

T0 = 1_800_000_000


def truth_series(p99, err=None, start=T0):
    err = err or [0.0] * len(p99)
    return [(start + i, p, e) for i, (p, e) in enumerate(zip(p99, err))]


def test_parse_truth_reads_sysbench_lines(tmp_path):
    lines = []
    for i in range(1, 41):
        lines.append(f"2026-12-03T08:00:{i:02d}.500000000Z [ {i}s ] thds: 16 tps: 30.00 qps: 600.00 "
                     f"(r/w/o: 420.00/120.00/60.00) lat (ms,99%): {10 + i}.50 err/s: 1.00 reconn/s: 2.00")
    lines.append("2026-12-03T08:00:41.000000000Z some other line")
    p = tmp_path / "truth-db1.log"
    p.write_text("\n".join(lines) + "\n")
    rows = parse_truth(p)
    assert len(rows) == 40
    t, p99, err = rows[0]
    assert p99 is None and err is None  # first 30 reports of a sysbench run are ramp-up
    t, p99, err = rows[35]
    assert p99 == pytest.approx(46.5) and err == pytest.approx(3.0)
    assert rows[1][0] - rows[0][0] == 1


def _sb(stamp, n, p99=10.0):
    return (f"{stamp}Z [ {n}s ] thds: 16 tps: 30.00 qps: 600.00 (r/w/o: 420.00/120.00/60.00) "
            f"lat (ms,99%): {p99} err/s: 0.00 reconn/s: 0.00")


def test_two_reports_in_one_wall_second_keep_their_own_seconds(tmp_path):
    lines = [_sb(f"2026-12-03T08:00:{i:02d}.100000000", i) for i in range(1, 41)]
    lines[34] = _sb("2026-12-03T08:00:34.990000000", 35)  # report 35 written late, report 36 early
    lines[35] = _sb("2026-12-03T08:00:35.000000000", 36, p99=99.0)
    p = tmp_path / "truth-db1.log"
    p.write_text("\n".join(lines) + "\n")
    rows = parse_truth(p)
    assert len(rows) == 40 and [r[0] - rows[0][0] for r in rows] == list(range(40))
    assert rows[35][1] == pytest.approx(99.0)


def test_a_late_first_report_does_not_shift_its_segment(tmp_path):
    lines = [_sb(f"2026-12-03T08:00:{i:02d}.100000000", i) for i in range(1, 41)]
    lines[0] = _sb("2026-12-03T08:00:03.500000000", 1)  # first report 2.4 s late
    p = tmp_path / "truth-db1.log"
    p.write_text("\n".join(lines) + "\n")
    rows = parse_truth(p)
    assert rows[0][0] == 1796284801 and rows[-1][0] == 1796284840


def test_a_restarted_sysbench_starts_a_new_segment(tmp_path):
    first = [_sb(f"2026-12-03T08:00:{i:02d}.100000000", i) for i in range(1, 41)]
    second = [_sb(f"2026-12-03T08:01:{i + 2:02d}.700000000", i) for i in range(1, 41)]
    p = tmp_path / "truth-db1.log"
    p.write_text("\n".join(first + ["sysbench 1.1.0 (using bundled LuaJIT 2.1.0-beta3)"] + second) + "\n")
    rows = parse_truth(p)
    assert len(rows) == 80
    assert rows[40][0] - rows[39][0] == 23  # 08:00:40 -> 08:01:03
    assert rows[40][1] is None  # ramp-up again


def test_label_needs_15_seconds_above_4x():
    p99 = [10.0] * 1200 + [50.0] * 14 + [10.0] * 300 + [50.0] * 20 + [10.0] * 100
    inc = labels(truth_series(p99), "db1")
    assert len(inc) == 1
    assert inc[0].start == T0 + 1200 + 14 + 300 and inc[0].end == T0 + 1200 + 14 + 300 + 19
    assert not inc[0].excluded


def test_errors_label_an_incident():
    err = [0.0] * 1200 + [20.0] * 30 + [0.0] * 100
    inc = labels(truth_series([10.0] * 1330, err), "db1")
    assert len(inc) == 1 and inc[0].start == T0 + 1200


def test_incident_overlapping_missing_truth_is_excluded():
    rows = truth_series([10.0] * 1200 + [50.0] * 40 + [10.0] * 100)
    rows[1210] = (rows[1210][0], None, None)
    inc = labels(rows, "db1")
    assert inc and all(i.excluded for i in inc)
    gap = truth_series([10.0] * 1200 + [50.0] * 40 + [10.0] * 100)
    del gap[1220:1230]  # a truth gap of 10 s inside the incident
    assert all(i.excluded for i in labels(gap, "db1"))


def test_no_label_during_warmup():
    assert labels(truth_series([10.0] * 100 + [80.0] * 60 + [10.0] * 100), "db1") == []


def row(t, **vals):
    g = {k: vals.get(k, 1.0) for k in ("Threads_running", "Threads_connected", "Innodb_row_lock_current_waits")}
    r = {k: vals.get(k, 1.0) for k in ("Questions", "Connections", "Aborted_connects", "Innodb_row_lock_waits",
                                        "Innodb_row_lock_time", "Innodb_buffer_pool_reads", "Innodb_rows_read",
                                        "Created_tmp_disk_tables", "Select_scan")}
    return {"t": t, "svc": "db1", "ok": True, "g": g, "r": r, "p99_ms": vals.get("p99_ms", 5.0)}


def test_a_fault_as_long_as_the_longest_does_not_move_the_normal():
    rows = [row(T0 + i, Threads_running=4.0) for i in range(700)]
    rows += [row(T0 + 700 + i, Threads_running=40.0) for i in range(90)]  # faults last at most 90 s
    t, X, missing, _ = features(rows, Normals())
    col = SIGNALS.index("Threads_running")
    assert X.shape == (790, N_BASE)
    assert X[-1, col] == pytest.approx(41 / 5)  # the normal stayed at 4


def test_a_spread_out_signal_keeps_its_median_as_normal():
    # dev 2026-12-03: p99_ms spans 0.2-1000 ms; excluding >4x dragged its normal to the bottom of the range
    rng = np.random.default_rng(0)
    vals = np.exp(rng.uniform(np.log(0.2), np.log(1000.0), 4000))
    rows = [row(T0 + i, p99_ms=float(v)) for i, v in enumerate(vals)]
    _, X, _, _ = features(rows, Normals())
    col = SIGNALS.index("p99_ms")
    assert 0.35 < np.mean(X[3000:, col] > 1.0) < 0.65


def test_frozen_normals_stop_updating_after_warmup():
    rows = [row(T0 + i, Questions=100.0) for i in range(700)]
    rows += [row(T0 + 700 + i, Questions=300.0) for i in range(900)]
    col = SIGNALS.index("Questions")
    _, rolling, _, _ = features(rows, Normals())
    _, frozen, _, _ = features(rows, Normals(frozen=True))
    assert rolling[-1, col] == pytest.approx(1.0, rel=0.05)  # 3x is under 4x, so it becomes normal
    assert frozen[-1, col] == pytest.approx(3.0, rel=0.05)


def test_missing_rows_are_normal_and_flagged():
    rows = [row(T0 + i) for i in range(20)]
    rows[10] = {"t": T0 + 10, "svc": "db1", "ok": False, "g": {}, "r": {}, "p99_ms": None}
    _, X, missing, _ = features(rows, Normals())
    assert missing[10] and not missing[9]
    assert np.allclose(X[10, :len(SIGNALS)], 1.0)


def test_share_columns_count_recent_seconds_above_2x():
    rows = [row(T0 + i, Threads_running=2.0) for i in range(700)]
    rows += [row(T0 + 700 + i, Threads_running=6.0) for i in range(30)]
    _, X, _, _ = features(rows, Normals())
    share60 = X[-1, len(SIGNALS)]
    assert share60 == pytest.approx(30 / 60, abs=0.05)


def test_zero_tps_second_is_a_stall(tmp_path):
    lines = []
    for i in range(1, 41):
        tps = "0.00" if i > 35 else "30.00"
        lines.append(f"2026-12-03T08:00:{i:02d}.500000000Z [ {i}s ] thds: 16 tps: {tps} qps: 0.00 "
                     f"(r/w/o: 0.00/0.00/0.00) lat (ms,99%): 0.00 err/s: 0.00 reconn/s: 0.00")
    p = tmp_path / "truth-db1.log"
    p.write_text("\n".join(lines) + "\n")
    rows = parse_truth(p)
    assert rows[34][1] == pytest.approx(0.0) and rows[36][1] == float("inf")


def test_a_stall_labels_an_incident():
    p99 = [10.0] * 1200 + [float("inf")] * 20 + [10.0] * 100
    inc = labels(truth_series(p99), "db1")
    assert len(inc) == 1 and inc[0].start == T0 + 1200 and not inc[0].excluded


def test_a_tiny_first_value_does_not_lock_the_normal():
    # dev 2026-12-03: the first p99_ms read 0.22 ms, then ~130 ms; the normal stuck at 0.22 for hours
    rows = [row(T0, p99_ms=0.2)] + [row(T0 + i, p99_ms=130.0) for i in range(1, 1500)]
    _, X, _, _ = features(rows, Normals())
    col = SIGNALS.index("p99_ms")
    assert X[-1, col] == pytest.approx(1.0, rel=0.05)
    _, Xf, _, _ = features(rows, Normals(frozen=True))
    assert Xf[-1, col] == pytest.approx(1.0, rel=0.05)


def test_old_rows_fill_defaults():
    rows = [row(T0 + i, Threads_running=3.0) for i in range(3)]
    assert "max_connections" not in rows[0] and "disk_busy" not in rows[0]
    *_, aux = features(rows, Normals())
    assert len(aux) == 3
    assert aux[0].max_connections == DEFAULT_MAX_CONNECTIONS == 151
    assert aux[0].disk_busy is None
    assert aux[0].values[SIGNALS.index("Threads_running")] == 3.0


def test_new_rows_carry_gate_inputs():
    r = row(T0, Threads_running=3.0)
    r.update(max_connections=200, disk_busy=0.4)
    *_, aux = features([r], Normals())
    assert aux[0] == Aux(aux[0].values, 200, 0.4, T0)


def test_missing_row_aux():
    r = {"t": T0, "svc": "db1", "ok": False, "g": {}, "r": {}, "p99_ms": None}
    t, X, missing, aux = features([r], Normals())
    assert missing[0] and aux[0].values == (None,) * len(SIGNALS)
    assert aux[0].max_connections == 151 and aux[0].disk_busy is None
