import re

import pytest

from nvr.detect import Detection
from nvr.score import bootstrap_ci, claims, mcnemar_p, paired, recommendation, verdict

BANNED = re.compile(r"mysql|percona|pmm|innodb|sysbench|postgres|mongo|oracle", re.I)


def res(per_incident, calm_fire_s=100, calm_s=36000):
    r = Detection(per_incident=dict(per_incident), calm_s=calm_s, calm_fire_s=calm_fire_s)
    r.incidents = len(per_incident)
    r.misses = sum(v is None for v in per_incident.values())
    r.delays = [v for v in per_incident.values() if v is not None]
    return r


def keys(n):
    return [("db1", 1000 + 100 * i) for i in range(n)]


def test_bootstrap_is_deterministic():
    diffs = [1, 2, 3, 4, 5, -1, 0, 2, 3]
    assert bootstrap_ci(diffs) == bootstrap_ci(diffs)
    lo, hi = bootstrap_ci(diffs)
    assert lo < 2.1 < hi


def test_mcnemar_exact():
    assert mcnemar_p(0, 0) == 1.0
    assert mcnemar_p(0, 6) == pytest.approx(2 * 0.5 ** 6)
    assert mcnemar_p(3, 3) == 1.0


def test_verdict_passes_when_all_three_hold():
    k = keys(30)
    net = res({x: 2 for x in k})
    rules = res({x: 10 for x in k})
    v = verdict(net, rules, paired(net, rules))
    assert v["pass"] and not v["reasons"]


def test_verdict_fails_on_more_misses():
    k = keys(30)
    net = res({**{x: 2 for x in k[:-2]}, k[-2]: None, k[-1]: None})
    rules = res({**{x: 10 for x in k[:-1]}, k[-1]: None})
    v = verdict(net, rules, paired(net, rules))
    assert not v["pass"] and any("miss" in r for r in v["reasons"])


def test_verdict_fails_when_interval_includes_zero():
    k = keys(30)
    net = res({x: (5 if i % 2 else -5) for i, x in enumerate(k)})
    rules = res({x: 0 for x in k})
    v = verdict(net, rules, paired(net, rules))
    assert not v["pass"] and any("interval" in r for r in v["reasons"])


def test_verdict_fails_on_calm_firing_over_5_percent():
    k = keys(30)
    rules = res({x: 10 for x in k}, calm_fire_s=100)
    net = res({x: 2 for x in k}, calm_fire_s=106)
    v = verdict(net, rules, paired(net, rules))
    assert not v["pass"] and any("calm hour" in r for r in v["reasons"])
    ok = res({x: 2 for x in k}, calm_fire_s=105)
    assert verdict(ok, rules, paired(ok, rules))["pass"]


def test_verdict_fails_when_the_network_is_slower():
    k = keys(30)
    v = verdict(res({x: 10 for x in k}), res({x: 2 for x in k}), paired(res({x: 10 for x in k}), res({x: 2 for x in k})))
    assert not v["pass"] and any("interval" in r for r in v["reasons"])


def test_recommendation_follows_the_preregistered_rule():
    assert recommendation(True, True) == "rules + classifier"
    assert recommendation(False, True) == "rules + classifier"
    assert recommendation(True, False) == "rules + network"
    assert recommendation(False, False) == "rules"


def test_paired_uses_only_incidents_both_captured():
    a = res({("db1", 1): 10, ("db1", 2): None, ("db1", 3): 4})
    b = res({("db1", 1): 2, ("db1", 2): 3, ("db1", 3): None})
    p = paired(a, b)
    assert p["n_both"] == 1 and p["diffs"] == [8] and p["b"] == 1 and p["c"] == 1


def test_claims_contain_no_product_names():
    k = keys(30)
    net, rules = res({x: 2 for x in k}), res({x: 10 for x in k})
    for v in (verdict(net, rules, paired(net, rules)), verdict(rules, net, paired(rules, net))):
        lines = claims(v, paired(net, rules), n_incidents=30, fault_kinds=["lock", "conn", "cpu", "query"])
        assert lines and not any(BANNED.search(x) for x in lines)


def test_an_unmatched_challenger_fails():
    k = keys(30)
    net, rules = res({x: 2 for x in k}), res({x: 10 for x in k})
    v = verdict(net, rules, paired(net, rules), matched=False)
    assert not v["pass"] and any("not matched" in r for r in v["reasons"])
