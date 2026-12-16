import numpy as np
import pytest

from nvr.data import ServiceData, fault_windows
from nvr.detect import CALM_MARGIN_S, NoCalm, combine, detect, fire_per_calm_hour, trial
from nvr.features import N_BASE, SIGNALS
from nvr.truth import Incident


class Scripted:
    """Fires at the given offsets from the first second."""

    def __init__(self, at):
        self.at, self.k = set(at), 0

    def reset(self):
        self.k = 0

    def decide(self, x, a=None):
        hit = self.k in self.at
        self.k += 1
        return hit


def svc(n=1000, labels=(), onsets=None, faults=(), missing=()):
    t = np.arange(n, dtype=float) + 1000
    X = np.ones((n, N_BASE), dtype=np.float32)
    X[:, len(SIGNALS):] = 0.0
    m = np.zeros(n, dtype=bool)
    m[list(missing)] = True
    return ServiceData("db1", "r", t, X, m, list(labels), {}, dict(onsets or {}), list(faults))


def test_delay_is_measured_from_the_fault_start():
    inc = Incident("db1", 1300, 1340)
    s = svc(labels=[inc], onsets={("db1", 1300): 1280}, faults=[(1280, 1330, "lock")])
    r = detect(Scripted([295, 296]), s)
    assert r.per_incident[("db1", 1300)] == 15
    assert r.misses == 0 and r.incidents == 1


def test_firing_before_the_fault_start_does_not_count_as_a_detection():
    inc = Incident("db1", 1300, 1340)
    s = svc(labels=[inc], onsets={("db1", 1300): 1280}, faults=[(1280, 1330, "lock")])
    r = detect(Scripted([270, 279]), s)
    assert r.per_incident[("db1", 1300)] is None and r.misses == 1


def test_no_fire_until_after_the_label_end_is_a_miss():
    inc = Incident("db1", 1300, 1340)
    s = svc(labels=[inc], onsets={("db1", 1300): 1280}, faults=[(1280, 1330, "lock")])
    assert detect(Scripted([341]), s).misses == 1
    assert detect(Scripted([340]), s).misses == 0


def test_firing_already_on_at_the_fault_start_is_counted_as_prefired():
    inc = Incident("db1", 1300, 1340)
    s = svc(labels=[inc], onsets={("db1", 1300): 1280}, faults=[(1280, 1330, "lock")])
    r = detect(Scripted(range(250, 300)), s)
    assert r.per_incident[("db1", 1300)] == 0 and r.prefired == 1


def test_incidents_without_a_fault_start_and_excluded_ones_are_left_out():
    a = Incident("db1", 1300, 1340)
    b = Incident("db1", 1600, 1640, excluded=True)
    s = svc(labels=[a, b], onsets={("db1", 1600): 1590})
    r = detect(Scripted([300]), s)
    assert r.incidents == 0 and r.unexplained == 1 and r.excluded == 1


def test_calm_firing_counts_only_seconds_away_from_faults_labels_and_gaps():
    inc = Incident("db1", 1300, 1340)
    s = svc(labels=[inc], onsets={("db1", 1300): 1280}, faults=[(1280, 1330, "lock"), (1700, 1720, "spike")],
            missing=[900, 901])
    fire = [100, 101, 102, 290, 335 + CALM_MARGIN_S, 710, 900, 901]
    r = detect(Scripted(fire), s)
    # 290 (fault), 335+margin (inside the margin after the label end) and 900-901 (missing) are not calm;
    # 710 is inside a spike, which is a decoy and stays calm; seconds before a known fault start are calm
    assert r.calm_fire_s == 4
    calm = 1000 - 2 - ((1340 + CALM_MARGIN_S) - 1280 + 1)
    assert r.calm_s == calm


def test_combine_and_trial_report_firing_per_calm_hour_and_median_delay():
    inc = Incident("db1", 1300, 1340)
    s = svc(labels=[inc], onsets={("db1", 1300): 1280}, faults=[(1280, 1330, "lock")])
    r = combine([detect(Scripted([10, 295]), s), detect(Scripted([10, 285]), s)])
    assert r.incidents == 2 and sorted(r.delays) == [5, 15]
    t = trial(lambda k: Scripted([10, k]), 295, [s])
    assert t["median_lead"] == -15.0 and t["misses"] == 0
    assert abs(t["cost_s_per_h"] - 3600.0 / r.calm_s * 2) < 1e-6 * 3600
    assert t["burst_s_per_h"] == 0.0


def test_an_unexplained_label_is_not_calm_from_a_margin_before_its_start():
    s = svc(labels=[Incident("db1", 1500, 1510)])
    r = detect(Scripted([500 - CALM_MARGIN_S, 499 - CALM_MARGIN_S]), s)
    assert r.calm_fire_s == 1


def test_labels_under_one_fault_are_one_incident_up_to_the_last_label_end():
    a, b = Incident("db1", 1300, 1310), Incident("db1", 1330, 1360)
    s = svc(labels=[a, b], onsets={("db1", 1300): 1280, ("db1", 1330): 1280}, faults=[(1280, 1340, "cpu")])
    r = detect(Scripted([350]), s)
    assert r.incidents == 1 and r.merged == 1 and r.per_incident == {("db1", 1300): 70}


def test_an_onset_between_samples_is_measured_from_the_next_sample():
    inc = Incident("db1", 1300, 1340)
    s = svc(labels=[inc], onsets={("db1", 1300): 1279.6}, faults=[(1279.6, 1330, "lock")])
    assert detect(Scripted([280]), s).per_incident[("db1", 1300)] == 0
    assert detect(Scripted([279]), s).misses == 1


def test_a_fire_on_a_missing_second_is_not_a_detection():
    inc = Incident("db1", 1300, 1340)
    s = svc(labels=[inc], onsets={("db1", 1300): 1280}, faults=[(1280, 1330, "lock")], missing=[285])
    assert detect(Scripted([285, 290]), s).per_incident[("db1", 1300)] == 10


def test_no_calm_seconds_refuses_a_rate():
    s = svc(n=10, missing=range(10))
    with pytest.raises(NoCalm):
        fire_per_calm_hour(detect(Scripted([]), s))


def test_policies_are_asked_from_an_idle_capture_machine():
    seen = []

    class Probe(Scripted):
        def decide(self, x, a=None):
            seen.append(tuple(x[N_BASE:]))
            return True
    detect(Probe([]), svc(n=50))
    assert set(seen) == {(0.0, 1.0)}


def test_a_fault_left_open_at_the_end_runs_to_the_end():
    rows = [{"t": 10.0, "kind": "lock", "phase": "start"}, {"t": 20.0, "kind": "lock", "phase": "stop"},
            {"t": 30.0, "kind": "cpu", "phase": "start"}]
    assert fault_windows(rows) == [(10.0, 20.0, "lock"), (30.0, float("inf"), "cpu")]
