import math
import random

import pytest

from spike.stats import MIN_PAIRS, missed_scrapes, paired_change, verdict_upper


def test_identical_arms_give_zero_change():
    assert paired_change([10] * 10, [10] * 10) == (0, 0, 0)


def test_known_effect_is_the_median_of_pair_changes():
    off = [10, 20, 30, 40, 50, 60, 70, 80]
    on = [11, 22, 33, 44, 55, 66, 77, 88]
    est, low, high = paired_change(off, on)
    assert est == pytest.approx(0.1)
    assert low == pytest.approx(0.1) and high == pytest.approx(0.1)


def test_estimate_is_median_not_mean():
    est, _, _ = paired_change([10] * 8, [10, 10, 10, 11, 11, 11, 100, 100])
    assert est == pytest.approx(0.1)


def test_changes_are_per_pair_relative():
    # pooled means would give 0.0; per-pair relative changes give +100% and -50% (median 0.25)
    # four pairs at +100% and four at -50%: median 0.25; pooled means would give about -0.0
    est, _, _ = paired_change([1, 100] * 4, [2, 50] * 4)
    assert est == pytest.approx(0.25)


def test_interval_brackets_estimate_and_is_ordered():
    off = [100, 102, 98, 101, 99, 103, 97, 100]
    on = [101, 104, 97, 103, 100, 106, 98, 102]
    est, low, high = paired_change(off, on)
    assert low <= est <= high
    assert low < high


def test_same_seed_same_result_different_seed_differs():
    off = [100, 102, 98, 101, 99, 103, 97, 100]
    on = [101, 104, 97, 103, 100, 106, 98, 102]
    assert paired_change(off, on, seed=3) == paired_change(off, on, seed=3)
    # few draws, so the interval ends are noisy enough to show the seed
    assert paired_change(off, on, seed=3, draws=30) != paired_change(off, on, seed=4, draws=30)


def test_interval_resamples_pairs_not_arms():
    # pair changes are 0.1 and 1.0. Resampling pairs keeps every resample median in [0.1, 1.0];
    # resampling the two arms independently could pair off=10 with on=40 and reach 3.0.
    est, low, high = paired_change([10, 20] * 4, [11, 40] * 4)
    assert est == pytest.approx(0.55)
    assert low == pytest.approx(0.1) and high == pytest.approx(1.0)


def test_negative_change():
    est, low, high = paired_change([10] * 8, [9] * 8)
    assert est == pytest.approx(-0.1) and low == pytest.approx(-0.1) and high == pytest.approx(-0.1)


@pytest.mark.parametrize("off,on", [([], []), ([1, 2], [1]), ([1], [1, 2])])
def test_unequal_or_empty_inputs_raise(off, on):
    with pytest.raises(ValueError):
        paired_change(off, on)


@pytest.mark.parametrize("bad", [0, -1, 0.0])
def test_non_positive_off_raises(bad):
    with pytest.raises(ValueError):
        paired_change([10, bad] + [10] * 6, [10] * 8)


@pytest.mark.parametrize("bad", [math.nan, math.inf])
def test_non_finite_inputs_raise(bad):
    with pytest.raises(ValueError):
        paired_change([10, bad] + [10] * 6, [10] * 8)
    with pytest.raises(ValueError):
        paired_change([10] * 8, [10, bad] + [10] * 6)


def test_inputs_are_not_mutated():
    off, on = [3.0, 1.0, 2.0] * 3, [3.3, 1.1, 2.2] * 3
    keep_off, keep_on = list(off), list(on)
    paired_change(off, on)
    assert off == keep_off and on == keep_on


@pytest.mark.parametrize("n", [MIN_PAIRS, 10])
def test_interval_coverage_with_no_true_effect(n):
    rng = random.Random(12345)
    hits = 0
    trials = 200
    for i in range(trials):
        off = [rng.gauss(100, 5) for _ in range(n)]
        on = [rng.gauss(100, 5) for _ in range(n)]
        _, low, high = paired_change(off, on, seed=i, draws=1000)
        hits += low <= 0 <= high
    assert hits / trials > 0.85


def test_minimum_pairs():
    assert MIN_PAIRS == 8
    with pytest.raises(ValueError, match="8"):
        paired_change([10] * 7, [10] * 7)
    assert paired_change([10] * 8, [10] * 8) == (0, 0, 0)


def test_one_pair_cannot_pass():
    with pytest.raises(ValueError):
        paired_change([100], [101])


def test_interval_excludes_zero_for_a_clear_effect():
    rng = random.Random(7)
    off = [rng.gauss(100, 2) for _ in range(10)]
    on = [o * 1.10 + rng.gauss(0, 1) for o in off]
    _, low, _ = paired_change(off, on)
    assert low > 0.05


def test_verdicts():
    assert verdict_upper(-0.01, 0.015, 0.02) == "pass"
    assert verdict_upper(0.03, 0.05, 0.02) == "fail"
    assert verdict_upper(-0.03, 0.06, 0.02) == "inconclusive"


def test_verdict_boundaries():
    assert verdict_upper(-0.01, 0.02, 0.02) == "inconclusive"   # upper end equal to limit is not a pass
    assert verdict_upper(0.02, 0.05, 0.02) == "fail"            # lower end equal to limit is a fail
    assert verdict_upper(0.0199, 0.05, 0.02) == "inconclusive"


@pytest.mark.parametrize("args", [(math.nan, 0.1, 0.02), (0.0, math.nan, 0.02), (0.0, 0.1, math.nan)])
def test_verdict_nan_raises(args):
    with pytest.raises(ValueError):
        verdict_upper(*args)


def test_verdict_inverted_interval_raises():
    with pytest.raises(ValueError):
        verdict_upper(0.1, 0.0, 0.02)


def test_one_missing_scrape():
    assert missed_scrapes([0, 5000, 15000, 20000], 5, 0, 20) == 1


def test_jitter_is_not_a_miss():
    assert missed_scrapes([0, 5400, 9800, 15000], 5, 0, 15) == 0


def test_a_long_gap_counts_every_missing_scrape_once():
    assert missed_scrapes([0, 20000], 5, 0, 20) == 3


def test_two_separate_gaps_add_up():
    assert missed_scrapes([0, 10000, 15000, 25000, 30000], 5, 0, 30) == 2


def test_jittered_gap_still_counts_one_miss():
    assert missed_scrapes([0, 5300, 15200, 20000], 5, 0, 20) == 1


def test_empty_means_every_expected_scrape_missed():
    assert missed_scrapes([], 5, 0, 20) == 5
    assert missed_scrapes([], 5, 0, 19) == 4
    assert missed_scrapes([], 5, 3, 3) == 1


def test_unsorted_and_duplicate_timestamps():
    assert missed_scrapes([20000, 0, 15000, 5000, 5000, 15000], 5, 0, 20) == 1


def test_window_not_starting_on_a_scrape_has_no_invented_miss():
    assert missed_scrapes([5000, 10000, 15000, 20000], 5, 2, 20) == 0
    assert missed_scrapes([3000, 8000, 13000], 5, 1, 16) == 0


def test_missing_scrape_at_window_start_or_end_is_counted():
    assert missed_scrapes([5000, 10000, 15000, 20000], 5, 0, 20) == 1
    assert missed_scrapes([0, 5000, 10000, 15000], 5, 0, 20) == 1


def test_samples_outside_the_window_are_ignored():
    assert missed_scrapes([-5000, 0, 5000, 10000, 25000], 5, 0, 10) == 0
    assert missed_scrapes([-5000, 25000], 5, 0, 10) == 3


def test_does_not_mutate_input():
    ts = [20000, 0, 10000]
    missed_scrapes(ts, 5, 0, 20)
    assert ts == [20000, 0, 10000]


@pytest.mark.parametrize("args", [([], 0, 0, 10), ([], -5, 0, 10), ([], 5, 10, 0)])
def test_bad_arguments_raise(args):
    with pytest.raises(ValueError):
        missed_scrapes(*args)


@pytest.mark.parametrize("ts", [
    [0, 5000, 10000, 15000, 20003], [0, 5000, 10000, 15000, 19997],
    [3, 5000, 10000, 15000, 20000], [-3, 5000, 10000, 15000, 20000],
    [2000, 5000, 10000, 15000, 20000], [-2000, 5000, 10000, 15000, 20000],
    [0, 5000, 10000, 15000, 22000], [0, 5000, 10000, 15000, 18000],
])
def test_jitter_at_either_edge_is_not_a_miss(ts):
    assert missed_scrapes(ts, 5, 0, 20) == 0


def test_missing_first_last_and_middle_scrape_each_count_one():
    assert missed_scrapes([5000, 10000, 15000, 20000], 5, 0, 20) == 1
    assert missed_scrapes([0, 5000, 10000, 15000], 5, 0, 20) == 1
    assert missed_scrapes([0, 5000, 15000, 20000], 5, 0, 20) == 1


def test_scrape_phase_offset_is_not_a_miss():
    assert missed_scrapes([2000, 7000, 12000, 17000], 5, 0, 20) == 0


def test_first_sample_far_into_the_window_reports_misses():
    assert missed_scrapes([12000], 5, 0, 20) == 3          # 2, 7 and 17 s
    assert missed_scrapes([12000, 17000], 5, 0, 20) == 2   # 2 and 7 s


def test_a_gap_of_exactly_one_and_a_half_intervals_is_a_miss():
    assert missed_scrapes([0, 7500], 5, 0, 7.5) == 1       # tie: half an interval away is not near


def test_a_gap_just_under_one_and_a_half_intervals_is_not():
    assert missed_scrapes([0, 7499], 5, 0, 7.499) == 0


def test_misses_inside_a_gap_that_crosses_the_window_edge_count_only_inside():
    assert missed_scrapes([-5000, 25000], 5, 0, 10) == 3
