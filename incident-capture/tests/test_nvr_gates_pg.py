"""PostgreSQL gated rules (port of agent/agents/atc/engine/postgresql/rules.go): the rules_test.go cases."""
import gzip
import json
import os
from pathlib import Path

import numpy as np
import pytest

from nvr.engines import POSTGRESQL
from nvr.features import PG_SIGNALS, AuxPg
from nvr.gates_pg import HARD_CONNECTIONS, HARD_DISK, HARD_LONG_TRANSACTION, PLAN_HOLD_S, SHIPPED_RULES, \
    GatedRulesPolicyPg, floor

T0 = 1_800_000_000.0
N = len(PG_SIGNALS)
IX = {name: i for i, name in enumerate(PG_SIGNALS)}
CONFIRM = SHIPPED_RULES["confirm"]
GOLDEN = "golden-pg-gates.json.gz"
GOLDEN_DIRS = (Path("/work/golden-pg"), Path(__file__).resolve().parents[2] / "agent/agents/atc/engine/postgresql/testdata")
RESULTS = Path(os.environ.get("NVR_RESULTS", "/work/results/nvr"))


def calm(**ratios):
    """Policy input x: 11 ratios (1 unless named), 2 shares and the idle capture state."""
    x = np.ones(N + 4)
    for name, r in ratios.items():
        x[IX[name]] = np.float32(r)
    return x


def none_values():
    return [None] * N


def second(k, values=None, activity=None, max_connections=100, reserved=3, disk_busy=None):
    """Aux of second k; `activity` (gauges plus client_backends) stands for Go's sampler.Activity, None for nil."""
    vals = none_values()
    for name, v in (values or {}).items():
        vals[IX[name]] = v
    cb = None
    if activity is not None:
        a = {"active": 0, "connections": 0, "lock_waiters": 0, "idle_in_xact": 0, "client_backends": 0, **activity}
        cb = a.pop("client_backends")
        for name, v in a.items():
            vals[IX[name]] = v
    return AuxPg(tuple(vals), cb, max_connections, reserved, disk_busy, T0 + k)


def run(policy, seq):
    return [(bool(policy.decide(x, a)), policy.last_hard) for x, a in seq]


def test_floor_caps():
    vals = none_values()
    vals[IX["active"]] = 1.0
    vals[IX["lock_waiters"]] = 20.0
    ratios = [1.0] * N
    ratios[IX["active"]], ratios[IX["lock_waiters"]], ratios[IX["xact_per_s"]] = 18.0, 9.0, 50.0
    out = floor(ratios, tuple(vals))
    assert out[IX["active"]] == pytest.approx(2.0 / 3.0)
    assert out[IX["lock_waiters"]] == pytest.approx(3.0)
    assert out[IX["xact_per_s"]] == 50.0, "no floor on rates"
    assert ratios[IX["active"]] == 18.0, "the input is not changed"

    seq = [(calm(active=18, lock_waiters=3), second(k, values={"active": 1.0})) for k in range(5)]
    assert run(GatedRulesPolicyPg(), seq) == [(False, "")] * 5, "1 active from a normal of 0.1"
    seq = [(calm(active=18, lock_waiters=3), second(k)) for k in range(2)]
    assert run(GatedRulesPolicyPg(), seq)[1] == (True, ""), "without a value no floor applies"


def plan_second(k, tuples):
    return calm(tup_returned_per_s=9, active=3), second(k, values={"tup_returned_per_s": tuples, "xact_per_s": 100.0})


def test_plan_sign_needs_1000_tuples_per_xact():
    got = run(GatedRulesPolicyPg(), [plan_second(k, 200000.0) for k in range(PLAN_HOLD_S)])
    assert [f for f, _ in got] == [False] * (PLAN_HOLD_S - 1) + [True]
    got = run(GatedRulesPolicyPg(), [plan_second(k, 90000.0) for k in range(20)])
    assert not any(f for f, _ in got), "900 tuples per transaction"


def test_connections_hard_at_80_percent_of_usable():
    p = GatedRulesPolicyPg()
    assert run(p, [(calm(), second(0, activity={"connections": 10, "client_backends": 77}))]) == [(False, "")]
    assert run(p, [(calm(), second(1, activity={"connections": 10, "client_backends": 78}))]) == \
        [(True, HARD_CONNECTIONS)], "78 of usable 97"
    unknown = second(2, activity={"client_backends": 99}, max_connections=None, reserved=None)
    assert run(p, [(calm(), unknown)]) == [(False, "")], "settings unknown"


def test_long_transaction_after_confirm_10():
    long = {"idle_in_xact": 1, "oldest_xact_age_s": 301.0}
    got = run(GatedRulesPolicyPg(), [(calm(), second(k, activity=long)) for k in range(CONFIRM)])
    assert got == [(False, "")] * (CONFIRM - 1) + [(True, HARD_LONG_TRANSACTION)]

    seq = [(calm(), second(k, activity={**long, "idle_in_xact": 0 if k % 8 == 7 else 1})) for k in range(30)]
    assert {h for _, h in run(GatedRulesPolicyPg(), seq)} == {""}, "no idle in transaction every 8 s"

    young = {"idle_in_xact": 1, "oldest_xact_age_s": 299.0}
    assert {h for _, h in run(GatedRulesPolicyPg(), [(calm(), second(k, activity=young)) for k in range(20)])} == {""}

    seq = [(calm(), second(k, activity=long)) for k in range(5)] + [(calm(), second(5))] + \
          [(calm(), second(k, activity=long)) for k in range(6, 16)]
    assert [h for _, h in run(GatedRulesPolicyPg(), seq)].index(HARD_LONG_TRANSACTION) == 15, \
        "a second without activity restarts the run"


def disk_second(k, active, x=None):
    return x if x is not None else calm(query_mean_ms=5), \
        second(k, activity={"active": active, "connections": 10, "client_backends": 10}, disk_busy=0.95)


def test_disk_hard_needs_rising_and_above_normal():
    got = run(GatedRulesPolicyPg(), [disk_second(k, 2 + k) for k in range(CONFIRM)])
    assert [h for _, h in got] == [""] * (CONFIRM - 1) + [HARD_DISK]
    assert got[-1][0]

    got = run(GatedRulesPolicyPg(), [disk_second(k, 2 + k, x=calm()) for k in range(30)])
    assert {h for _, h in got} == {""}, "no database sign"
    got = run(GatedRulesPolicyPg(), [disk_second(k, 2) for k in range(30)])
    assert {h for _, h in got} == {""}, "active sessions not rising"


def test_disk_run_untouched_by_a_second_without_activity():
    seq = [disk_second(k, 2 + k) for k in range(5)] + [(calm(query_mean_ms=5), second(5, disk_busy=0.95))] + \
          [disk_second(k, 2 + k) for k in range(6, 12)]
    got = [h for _, h in run(GatedRulesPolicyPg(), seq)]
    assert got.index(HARD_DISK) == 10, "Go returns before diskHard when Activity is nil"


def test_hard_limit_order():
    a = {"active": 5, "connections": 90, "client_backends": 90, "idle_in_xact": 1, "oldest_xact_age_s": 400.0}
    got = run(GatedRulesPolicyPg(), [(calm(), second(k, activity=a)) for k in range(CONFIRM + 1)])
    assert {h for _, h in got} == {HARD_CONNECTIONS}, "connections before the long transaction"


def test_assist_params_and_reset():
    p = GatedRulesPolicyPg({"scale": 0.5, "hold": 3})
    assert p.params == {"scale": 0.5, "hold": 3, "confirm": 10}
    seq = [(calm(active=2.5, lock_waiters=1.5), second(k)) for k in range(3)]
    assert [f for f, _ in run(p, seq)] == [False, False, True]
    assert not any(f for f, _ in run(GatedRulesPolicyPg(), seq)), "below the shipped limits"
    run(p, [plan_second(k, 200000.0) for k in range(PLAN_HOLD_S - 1)])
    p.reset()
    assert p.last_hard == "" and p.plan == 0


def test_engine_gates_is_the_pg_policy():
    p = POSTGRESQL.gates({"scale": 2.0})
    assert isinstance(p, GatedRulesPolicyPg) and p.params["scale"] == 2.0


def test_replication_row_raises():
    row = {"t": T0, "svc": "pg1", "ok": True, "g": {"active": 1, "connections": 2, "lock_waiters": 0,
                                                  "idle_in_xact": 0, "oldest_xact_age_s": None, "client_backends": 3},
           "r": {}, "query_mean_ms": None, "max_connections": 100, "reserved": 3, "disk_busy": None,
           "replication": {"in_recovery": True, "streaming": False, "lag_s": 75.0}}
    vals = [POSTGRESQL.value(row, name) for name in PG_SIGNALS]
    with pytest.raises(ValueError, match="replication"):
        GatedRulesPolicyPg().decide(calm(), POSTGRESQL.aux(row, vals))


def test_needs_aux_with_time():
    with pytest.raises(ValueError):
        GatedRulesPolicyPg().decide(calm(), None)


def _golden_path(name=GOLDEN):
    for d in GOLDEN_DIRS:
        if (d / name).exists():
            return d / name
    pytest.skip(f"{name} not found (nvr.sh unit mounts it at /work/golden-pg)")


def test_golden_pg_gates_reproduces():
    from nvr.golden import export_gates_pg, read_rows
    path = _golden_path()
    raw = gzip.decompress(path.read_bytes())
    want = json.loads(raw)
    src = want["source"]
    rec = RESULTS / src["set"] / src["run"] / src["recording"]
    if not rec.exists():
        pytest.skip(f"PostgreSQL trial recording {rec} not mounted (set NVR_RESULTS to the lab results/nvr)")
    doc = export_gates_pg(read_rows(rec, src["seconds"]), want["params"]["assist"])
    doc["source"] = src
    assert json.dumps(doc).encode() == raw, "regenerate with python -m nvr.golden --engine postgresql"
    hards = {r["hard"] for r in want["rows"]}
    assert {HARD_CONNECTIONS, HARD_LONG_TRANSACTION, HARD_DISK} <= hards
    assert any(r["gated_rules"] and r["hard"] == "" for r in want["rows"]), "a ratio or plan firing too"


def test_golden_pg2_reproduces():
    from nvr.golden import export_pg1, read_rows
    raw = gzip.decompress(_golden_path("golden-pg2.json.gz").read_bytes())
    want = json.loads(raw)
    src = want["source"]
    assert (src["set"], src["run"], src["recording"]) == ("pg-dev", "20261223T080341Z", "rec-pg2.jsonl"), \
        "golden-pg2 comes from rec-pg2 of the first pg-dev run"
    rec = RESULTS / src["set"] / src["run"] / src["recording"]
    if not rec.exists():
        pytest.skip(f"PostgreSQL dev recording {rec} not mounted (set NVR_RESULTS to the lab results/nvr)")
    doc = export_pg1(read_rows(rec, src["seconds"]), want["params"])
    doc["source"] = src
    assert json.dumps(doc).encode() == raw, "regenerate with python -m nvr.golden --engine postgresql --classifier"
    # At the PG-2 assist cut (0.995) no row of this window is decided by the classifier alone; the scores still vary.
    scores = [r["classifier_score"] for r in want["rows"]]
    assert max(scores) - min(scores) > 0.5, "the classifier scores are not constant"


def test_golden_pg2_params_are_the_embedded_model():
    model = json.loads(_model_path().read_text())
    want = json.loads(gzip.decompress(_golden_path("golden-pg2.json.gz").read_bytes()))["params"]
    assert want["classifier"] == {"w": model["w"], "b": model["b"]}
    assert want["assist"] == {**model["assist"], "confirm": CONFIRM}


def _model_path():
    for d in GOLDEN_DIRS:
        for p in (d / "classifier_postgresql_pg2.json", d.parent / "classifier_postgresql_pg2.json"):
            if p.exists():
                return p
    pytest.skip("classifier_postgresql_pg2.json not found (nvr.sh unit mounts it at /work/golden-pg)")
