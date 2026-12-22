"""Gated rules (port of agent/agents/atc/engine/mysql/rules.go): one hand-built row sequence per gate."""
import numpy as np

from nvr.features import SIGNALS, Aux
from nvr.gates import SHIPPED_RULES, GatedRulesPolicy
from nvr.policies import RulesPolicy

T0 = 1_800_000_000.0
IX = {name: i for i, name in enumerate(SIGNALS)}


def second(k, ratios=None, values=None, max_connections=151, disk_busy=None, missing=False):
    """Policy input x (13 columns + idle state) and Aux for second k; unnamed ratios 1, unnamed values 0."""
    x = np.ones(len(SIGNALS) + 4)
    x[len(SIGNALS):] = [0.0, 0.0, 0.0, 1.0]
    vals = [None] * len(SIGNALS)
    if not missing:
        vals = [0.0] * len(SIGNALS)
        for name, v in (values or {}).items():
            vals[IX[name]] = v
        for name, r in (ratios or {}).items():
            x[IX[name]] = np.float32(r)
    return x, Aux(tuple(vals), max_connections, disk_busy, T0 + k)


def run(policy, seconds):
    out = []
    for x, a in seconds:
        out.append((bool(policy.decide(x, a)), policy.last_hard))
    return out


def test_shipped_rules():
    assert SHIPPED_RULES == {"scale": 1.0, "hold": 2, "confirm": 10}


def test_floor_running_1_against_normal_0_1_is_not_4x():
    seq = [second(k, ratios={"Threads_running": 10.0, "p99_ms": 10.0}, values={"Threads_running": 1.0, "p99_ms": 1.0})
           for k in range(12)]
    ungated = RulesPolicy(SHIPPED_RULES)
    assert any(ungated.decide(x, a) for x, a in seq), "without the floor the ratios fire"
    assert run(GatedRulesPolicy(SHIPPED_RULES), seq) == [(False, "")] * 12


def test_floor_lets_a_real_level_through():
    seq = [second(k, ratios={"Threads_running": 10.0, "p99_ms": 10.0}, values={"Threads_running": 40.0, "p99_ms": 900.0})
           for k in range(2)]
    assert run(GatedRulesPolicy(SHIPPED_RULES), seq) == [(False, ""), (True, "")]


def plan_second(k, rows_read=2000.0, questions=10.0, rows_x=4.0, running_x=3.0):
    return second(k, ratios={"Innodb_rows_read": rows_x, "Questions": 1.0, "Threads_running": running_x},
                  values={"Innodb_rows_read": rows_read, "Questions": questions, "Threads_running": 10.0})


def test_plan_sign_fires_at_second_10_not_9():
    got = run(GatedRulesPolicy(SHIPPED_RULES), [plan_second(k) for k in range(11)])
    assert [f for f, _ in got] == [False] * 9 + [True, True]
    assert {h for _, h in got} == {""}


def test_plan_sign_needs_each_part():
    for kw in ({"rows_read": 990.0}, {"rows_x": 3.9}, {"running_x": 1.9}):
        got = run(GatedRulesPolicy(SHIPPED_RULES), [plan_second(k, **kw) for k in range(12)])
        assert not any(f for f, _ in got), kw


def test_plan_sign_restarts_after_a_break():
    seq = [plan_second(k) for k in range(5)] + [second(5)] + [plan_second(k) for k in range(6, 16)]
    got = [f for f, _ in run(GatedRulesPolicy(SHIPPED_RULES), seq)]
    assert got.index(True) == 15


def test_connections_13_of_15_fire_at_once():
    p = GatedRulesPolicy(SHIPPED_RULES)
    assert run(p, [second(0, values={"Threads_connected": 13.0}, max_connections=15)]) == [(True, "connections")]
    assert run(p, [second(1, values={"Threads_connected": 12.0}, max_connections=15)]) == [(False, "")]


def disk_seq(n, busy_at=lambda k: 0.95):
    """Running rises by one each second; p99 at 900 ms with a ratio of 3: above 2x, below the 4x ratio sign."""
    return [second(k, ratios={"p99_ms": 3.0}, values={"Threads_running": 2.0 + k, "p99_ms": 900.0},
                   disk_busy=busy_at(k)) for k in range(n)]


def test_disk_fires_after_confirm_seconds():
    got = run(GatedRulesPolicy(SHIPPED_RULES), disk_seq(12))
    assert got[:9] == [(False, "")] * 9
    assert got[9:] == [(True, "disk")] * 3


def test_disk_needs_running_rising_and_a_database_sign():
    flat = [second(k, ratios={"p99_ms": 3.0}, values={"Threads_running": 2.0, "p99_ms": 900.0}, disk_busy=0.95)
            for k in range(12)]
    assert not any(f for f, _ in run(GatedRulesPolicy(SHIPPED_RULES), flat))
    calm_db = [second(k, values={"Threads_running": 2.0 + k}, disk_busy=0.95) for k in range(12)]
    assert not any(f for f, _ in run(GatedRulesPolicy(SHIPPED_RULES), calm_db))


def test_disk_busy_11_s_stale_does_not_fire():
    got = run(GatedRulesPolicy(SHIPPED_RULES), disk_seq(25, busy_at=lambda k: 0.95 if k == 0 else None))
    assert {h for _, h in got[11:]} == {""}
    held = run(GatedRulesPolicy(SHIPPED_RULES), disk_seq(25, busy_at=lambda k: 0.95 if k % 10 == 0 else None))
    assert held[9] == (True, "disk"), "a reading up to 10 s old still counts"


def test_disk_counts_confirm_from_params():
    got = run(GatedRulesPolicy({"confirm": 5}), disk_seq(6))
    assert [h for _, h in got] == [""] * 4 + ["disk"] * 2


def test_gap_inside_rising_and_disk_windows_neither_crashes_nor_fires():
    seq = disk_seq(12)
    seq[4] = second(4, missing=True)
    seq.insert(0, second(-1, missing=True))
    p = GatedRulesPolicy(SHIPPED_RULES)
    got = run(p, seq)
    assert got[0] == (False, "") and got[5] == (False, "")
    assert got[10] == (False, "") and got[11] == (True, "disk"), "a gap neither counts nor resets the disk run, as in Go"


def test_gap_gives_no_hard_limit_from_stale_data():
    p = GatedRulesPolicy(SHIPPED_RULES)
    seq = disk_seq(9) + [second(k, missing=True) for k in range(9, 30)]
    assert {h for _, h in run(p, seq)} == {""}
    x, a = second(30, ratios={"p99_ms": 5.0}, values={"Threads_running": 50.0, "p99_ms": 900.0})
    assert run(p, [(x, a)]) == [(False, "")], "the last disk reading is 22 s old"


def test_reset_clears_state():
    p = GatedRulesPolicy(SHIPPED_RULES)
    run(p, [plan_second(k) for k in range(9)])
    p.reset()
    assert p.last_hard == ""
    assert not run(p, [plan_second(9)])[0][0]
