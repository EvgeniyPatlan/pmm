import numpy as np
import pytest

from nvr.features import N_BASE, SIGNALS
from nvr.policies import ClassifierPolicy, DQNPolicy, NeverPolicy, RulesPolicy, prep
from nvr.replay import combine, replay
from nvr.truth import Incident

RUN = SIGNALS.index("Threads_running")
LOCK = SIGNALS.index("Innodb_row_lock_current_waits")
P99 = SIGNALS.index("p99_ms")


class Scripted:
    """Wants a capture exactly at the given seconds."""

    def __init__(self, at):
        self.at = set(at)
        self.k = 0
        self.seen_state = []

    def reset(self):
        self.k = 0

    def decide(self, x, a=None):
        self.seen_state.append(tuple(x[N_BASE:]))
        hit = self.k in self.at
        self.k += 1
        return hit


def flat(n, hot=()):
    X = np.ones((n, N_BASE), dtype=np.float32)
    X[:, len(SIGNALS):] = 0.0
    for a, b in hot:
        X[a:b, RUN] = 5.0
    return np.arange(n, dtype=float) + 1000, X, np.zeros(n, dtype=bool)


def test_capture_ends_after_30s_normal():
    t, X, miss = flat(400, hot=[(100, 150)])
    res = replay(Scripted([100]), t, X, miss, [], "db1")
    (c,) = res.captures
    assert c.start == 1100 and c.end == 1150 + 29  # inputs normal again from 150; 30 normal seconds end it


def test_capture_ends_after_30_minutes_at_most():
    t, X, miss = flat(4000, hot=[(0, 4000)])
    res = replay(Scripted([10]), t, X, miss, [], "db1")
    assert res.captures[0].end - res.captures[0].start == 1800


def test_third_burst_in_hour_is_blocked_but_capture_counts():
    t, X, miss = flat(3000)
    labels = [Incident("db1", 1000 + s, 1000 + s + 20) for s in (100, 400, 700)]
    res = replay(Scripted([100, 400, 700]), t, X, miss, labels, "db1")
    assert [c.blocked for c in res.captures] == [False, False, True]
    assert res.misses == 0 and res.blocked == 1
    assert res.burst_s == pytest.approx(2 * 30)  # each capture lasts 30 s (normal inputs), bursts = capture length


def test_capture_before_label_counts_up_to_60s():
    t, X, miss = flat(600)
    early = replay(Scripted([100]), t, X, miss, [Incident("db1", 1160, 1200)], "db1")
    assert early.misses == 0 and early.leads == [60]
    too_early = replay(Scripted([100]), t, X, miss, [Incident("db1", 1190, 1220)], "db1")
    assert too_early.misses == 1 and too_early.false_captures == 1  # capture 1100-1129 ends before 1130


def test_open_capture_serves_later_incidents_with_lead_capped_at_60s():
    t, X, miss = flat(900, hot=[(100, 500)])
    labels = [Incident("db1", 1300, 1320), Incident("db1", 1400, 1420)]
    res = replay(Scripted([100]), t, X, miss, labels, "db1")
    assert len(res.captures) == 1 and res.misses == 0 and res.false_captures == 0
    assert res.leads == [60, 60]


def test_capture_overlapping_only_the_early_window_serves():
    t, X, miss = flat(600)
    res = replay(Scripted([100]), t, X, miss, [Incident("db1", 1189, 1220)], "db1")  # window opens at 1129
    assert res.misses == 0 and res.leads == [60]


def test_capture_seconds_are_counted_per_capture():
    t, X, miss = flat(600, hot=[(100, 150)])
    res = replay(Scripted([100, 300]), t, X, miss, [], "db1")
    assert res.capture_s == pytest.approx(80 + 30)
    assert combine([res, res]).capture_s == pytest.approx(220)


def test_lead_is_positive_when_earlier():
    t, X, miss = flat(600)
    res = replay(Scripted([210]), t, X, miss, [Incident("db1", 1200, 1260)], "db1")
    assert res.leads == [-10]
    res = replay(Scripted([190]), t, X, miss, [Incident("db1", 1200, 1260)], "db1")
    assert res.leads == [10]


def test_excluded_incident_is_neither_hit_nor_false():
    t, X, miss = flat(600)
    res = replay(Scripted([200]), t, X, miss, [Incident("db1", 1200, 1260, excluded=True)], "db1")
    assert res.incidents == 0 and res.false_captures == 0 and res.excluded == 1


def test_policy_sees_its_own_state():
    t, X, miss = flat(300, hot=[(100, 200)])
    pol = Scripted([100])
    replay(pol, t, X, miss, [], "db1")
    assert pol.seen_state[99][0] == 0.0 and pol.seen_state[101][0] == 1.0


def test_combine_adds_services():
    t, X, miss = flat(600)
    a = replay(Scripted([190]), t, X, miss, [Incident("db1", 1200, 1260)], "db1")
    b = replay(NeverPolicy(), t, X, miss, [Incident("db2", 1200, 1260)], "db2")
    c = combine([a, b])
    assert c.incidents == 2 and c.misses == 1 and c.hours == pytest.approx(2 * 600 / 3600)
    assert c.per_incident[("db1", 1200)] == 10 and c.per_incident[("db2", 1200)] is None


def x_with(**ratios):
    x = np.ones(N_BASE + 2, dtype=np.float32)
    x[len(SIGNALS):] = 0
    for name, v in ratios.items():
        x[SIGNALS.index(name)] = v
    return x


def test_rules_need_sign_and_confirmation():
    pol = RulesPolicy()
    # one sign alone for 9 s: no trigger (needs 3 s plus a second sign, or the same sign for 10 s)
    assert not any(pol.decide(x_with(Threads_running=6.0)) for _ in range(9))
    assert pol.decide(x_with(Threads_running=6.0))  # 10th second: same sign held 10 s
    pol.reset()
    out = [pol.decide(x_with(Threads_running=6.0, p99_ms=6.0)) for _ in range(3)]
    assert out == [False, False, True]  # two signs held 3 s


def test_rules_scale_moves_thresholds():
    strict = RulesPolicy({"scale": 2.0})
    assert not any(strict.decide(x_with(Threads_running=6.0)) for _ in range(20))


def test_classifier_and_dqn_policies_decide_from_prepared_inputs():
    x = x_with(Threads_running=8.0)
    w = np.zeros(N_BASE + 2)
    w[RUN] = 5.0
    assert ClassifierPolicy(w, -1.0, 0.5).decide(x)
    assert not ClassifierPolicy(-w, -1.0, 0.5).decide(x)
    assert prep(x)[RUN] == pytest.approx(np.log(8.0))

    class Net:
        def forward(self, z):
            return np.array([[0.0, z[0, RUN]]])
    assert DQNPolicy([Net()], bias=1.0).decide(x)
    assert not DQNPolicy([Net()], bias=3.0).decide(x)


def test_either_policy_starts_a_capture_and_both_see_every_second():
    from nvr.policies import EitherPolicy
    t, X, miss = flat(600)
    a, b = Scripted([100]), Scripted([300])
    res = replay(EitherPolicy(a, b), t, X, miss, [], "db1")
    assert [c.start for c in res.captures] == [1100, 1300]
    assert len(a.seen_state) == len(b.seen_state) == 600  # rule counters must update every second
