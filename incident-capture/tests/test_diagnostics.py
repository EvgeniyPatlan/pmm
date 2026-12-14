import json

from spike import diagnostics as D

MIB = 1024 * 1024


def curve(fn, seconds=600):
    return [(float(t), fn(t) * MIB) for t in range(seconds)]


def test_plateau_is_seen():
    s = D.summarise(curve(lambda t: min(90, 40 + t)))
    assert s["plateau"] and s["peak_rss_mib"] == 90.0


def test_steady_growth_is_not_a_plateau():
    s = D.summarise(curve(lambda t: 50 + t * 0.3))
    assert not s["plateau"] and s["last_2min_growth_mib"] > 10


def test_limits_use_the_peak_not_the_plateau():
    s = D.summarise(curve(lambda t: 130 if t == 100 else 60))
    assert not s["under_128_mib"] and not s["under_64_mib"]
    s = D.summarise(curve(lambda t: 63))
    assert s["under_64_mib"] and s["under_128_mib"]
    assert s["seconds_to_128_mib"] is None


def test_a_short_run_claims_no_plateau_and_no_limit():
    s = D.summarise(curve(lambda t: 50, 100))
    assert s["plateau"] is None and s["under_64_mib"] is None


def test_summary_is_json_ready():
    json.dumps(D.summarise(curve(lambda t: 70)))


def test_db_time_split_tells_bias_from_noise():
    def pairs(errors, truths):
        return [{"pair": i, "estimate_s": 0.6 * t * (1 + e), "truth_s": 0.45 * t, "estimate_s_per_s": t * (1 + e) / 100,
                 "truth_s_per_s": t / 100, "relative_error": abs(e)} for i, (e, t) in enumerate(zip(errors, truths))]
    d = D.db_time(pairs([-.5, -.5, -.5, -.5, -.5], [1, 1, 1, 1, 1]))
    assert d["mean_signed_error"] == -0.5 and d["sd_signed_error"] == 0.0
    d = D.db_time(pairs([-.5, .5, -.5, .5, 0], [1, 2, 1, 2, 1]))
    assert d["mean_signed_error"] == 0.0 and d["truth_spread_max_over_min"] == 2.0
