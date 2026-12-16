"""Policies take the per-second Aux as a second argument; the round-3 ones must ignore it."""
import gzip
import json
from pathlib import Path

import numpy as np
import pytest

from nvr.features import Aux
from nvr.policies import ClassifierPolicy, EitherPolicy, NeverPolicy, RulesPolicy

GOLDEN_DIRS = (Path("/work/golden-mysql"), Path(__file__).resolve().parents[2] / "agent/agents/atc/engine/mysql/testdata")


def golden():
    for d in GOLDEN_DIRS:
        p = d / "golden-round3.json.gz"
        if p.exists():
            return json.loads(gzip.decompress(p.read_bytes()))
    pytest.fail("golden-round3.json.gz not found (lab.sh unit mounts it at /work/golden-mysql)")


def test_round3_policies_ignore_aux():
    doc = golden()
    params, c = doc["params"], doc["params"]["classifier"]
    rules = RulesPolicy(params["rules"])
    rules_noaux = RulesPolicy(params["rules"])
    clf = ClassifierPolicy(np.array(c["w"]), c["b"], c["cut"])
    rc_rules = {k: v for k, v in params["rules_classifier"].items() if k != "cut"}
    rc = EitherPolicy(RulesPolicy(rc_rules), ClassifierPolicy(np.array(c["w"]), c["b"], params["rules_classifier"]["cut"]))
    # an Aux that would trip any gate: full connection table, saturated disk
    hostile = Aux((None,) * 11, 1, 1.0)
    fired = 0
    for row in doc["rows"]:
        x = np.array(row["x"])
        assert bool(rules.decide(x, hostile)) == row["rules"] == bool(rules_noaux.decide(x))
        assert bool(rc.decide(x, hostile)) == row["rules_classifier"]
        assert abs(clf.score(x) - row["classifier_score"]) < 1e-12
        assert clf.decide(x, hostile) == (row["classifier_score"] > c["cut"])
        fired += row["rules"]
    assert len(doc["rows"]) == 3600 and fired > 0


def test_every_policy_accepts_a_optional():
    x = np.ones(15)
    assert NeverPolicy().decide(x) is False and NeverPolicy().decide(x, None) is False


class Recorder:
    def __init__(self, result):
        self.result, self.seen = result, []

    def reset(self):
        pass

    def decide(self, x, a=None):
        self.seen.append(a)
        return self.result


def test_either_policy_passes_the_same_aux_to_both_children():
    aux = Aux((None,) * 11, 200, 0.5)
    first, second = Recorder(True), Recorder(False)
    assert EitherPolicy(first, second).decide(np.ones(15), aux) is True
    assert first.seen == [aux] and second.seen == [aux]
    assert first.seen[0] is aux and second.seen[0] is aux


def test_replay_and_fires_refuse_an_aux_of_the_wrong_length():
    from nvr.detect import fires
    from nvr.replay import replay
    X = np.ones((5, 13))
    aux = [Aux((None,) * 11, 151, None)] * 4
    with pytest.raises(AssertionError):
        fires(NeverPolicy(), X, aux)
    with pytest.raises(AssertionError):
        replay(NeverPolicy(), np.arange(5.0), X, np.zeros(5, dtype=bool), [], "db1", aux)
    assert not fires(NeverPolicy(), X, None).any()
