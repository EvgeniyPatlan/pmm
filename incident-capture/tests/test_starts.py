import pytest

from spike import starts


def vm(value):
    return [{"metric": {"policy": "x"}, "value": [1.0, str(value)]}] if value is not None else []


def fake(rules, assist):
    seen = []

    def q(expr, at=None):
        seen.append((expr, at))
        return vm(rules if 'policy="rules"' in expr else assist)
    return q, seen


def test_queries_both_counters_over_the_window():
    q, seen = fake(100, 104)
    out = starts.compare(1000, 1000 + 86400, q)
    assert [e for e, _ in seen] == ['increase(atc_policy_starts_total{policy="rules"}[86400s])',
                                    'increase(atc_policy_starts_total{policy="assist"}[86400s])']
    assert all(at == 1000 + 86400 for _, at in seen)
    assert out == {"rules": 100.0, "assist": 104.0, "limit": 105.0, "ok": True}


def test_limit_is_five_percent_over_rules():
    assert starts.compare(0, 60, fake(100, 105.0)[0])["ok"]
    assert not starts.compare(0, 60, fake(100, 105.5)[0])["ok"]


def test_series_are_summed():
    out = starts.compare(0, 60, lambda e, at=None: [{"value": [1, "3"]}, {"value": [1, "4.5"]}])
    assert out["rules"] == 7.5 and out["assist"] == 7.5


@pytest.mark.parametrize("missing", ["assist", "rules"])
def test_a_missing_series_is_an_error_not_zero(missing, capsys, monkeypatch):
    def q(expr, at=None):
        return [] if f'policy="{missing}"' in expr else vm(5)
    with pytest.raises(ValueError, match=missing):
        starts.compare(0, 60, q)
    monkeypatch.setattr(starts.pmmq, "query", q)
    assert starts.main(["0", "60"]) == 2
    out = capsys.readouterr()
    assert missing in out.err and "yes" not in out.out


def test_bad_window_and_bad_value_are_refused():
    with pytest.raises(ValueError):
        starts.compare(100, 100, fake(1, 1)[0])
    with pytest.raises(ValueError):
        starts.compare(0, 60, lambda e, at=None: [{"value": [1, "NaN"]}])


def test_times_accept_unix_seconds_and_iso():
    assert starts.parse_time("1700000000") == 1700000000.0
    assert starts.parse_time("2026-12-16T00:00:00Z") == 1797379200.0
    assert starts.parse_time("2026-12-16T00:00:00") == 1797379200.0   # no zone means UTC


def test_main_prints_both_and_the_verdict(capsys, monkeypatch):
    monkeypatch.setattr(starts.pmmq, "query", fake(10, 10)[0])
    assert starts.main(["0", "3600"]) == 0
    out = capsys.readouterr().out
    assert "rules" in out and "assist" in out and "assist <= 1.05 * rules: yes" in out
    monkeypatch.setattr(starts.pmmq, "query", fake(10, 12)[0])
    assert starts.main(["0", "3600"]) == 1
    assert "assist <= 1.05 * rules: no" in capsys.readouterr().out
