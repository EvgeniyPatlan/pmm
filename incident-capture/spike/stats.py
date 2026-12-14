"""Paired statistics and scrape-gap counting for the capture spike. Standard library only."""
import math
import random
import statistics
from typing import Literal

MIN_PAIRS = 8                   # fewer pairs give a degenerate bootstrap interval; callers report inconclusive


def _finite(values, name):
    for v in values:
        if not isinstance(v, (int, float)) or not math.isfinite(v):
            raise ValueError(f"{name} contains a non-finite or non-numeric value: {v!r}")


def paired_change(off, on, seed=1, draws=10000):
    """Median per-pair relative change (on - off) / off with a 95% percentile-bootstrap interval.

    Returns (estimate, low, high). The bootstrap resamples whole pairs (with replacement) `draws`
    times, takes the median of each resample, and reads the 2.5th and 97.5th percentiles. Seeded,
    so the same inputs give the same interval. Inputs must have at least MIN_PAIRS pairs, of equal length, finite,
    and every `off` must be positive (a zero or negative baseline raises instead of giving inf).
    """
    if len(off) != len(on) or not off:
        raise ValueError(f"need equal-length non-empty inputs, got {len(off)} and {len(on)}")
    if len(off) < MIN_PAIRS:
        raise ValueError(f"need at least {MIN_PAIRS} pairs for a meaningful interval, got {len(off)}")
    _finite(off, "off")
    _finite(on, "on")
    if any(o <= 0 for o in off):
        raise ValueError("every off value must be positive")
    if draws < 1:
        raise ValueError("draws must be at least 1")
    changes = [(b - a) / a for a, b in zip(off, on)]
    n = len(changes)
    rng = random.Random(seed)
    medians = sorted(statistics.median(rng.choices(changes, k=n)) for _ in range(draws))
    low = medians[int(math.floor(0.025 * draws))]
    high = medians[min(draws - 1, int(math.ceil(0.975 * draws)) - 1)]
    return statistics.median(changes), low, high


def verdict_upper(low, high, limit) -> Literal["pass", "fail", "inconclusive"]:
    """Judge an interval against an upper limit.

    pass: the interval's upper end is strictly below the limit.
    fail: the interval's lower end is at or above the limit.
    inconclusive: anything else (the interval straddles the limit).
    """
    for name, v in (("low", low), ("high", high), ("limit", limit)):
        if v is None or math.isnan(v):
            raise ValueError(f"{name} is NaN")
    if low > high:
        raise ValueError(f"interval is inverted: low {low} > high {high}")
    if high < limit:
        return "pass"
    if low >= limit:
        return "fail"
    return "inconclusive"


def missed_scrapes(timestamps_ms, interval_s, start, end):
    """Count expected scrapes that left no sample, within the window [start, end] (seconds).

    One rule everywhere: an expected scrape is missed only if no sample lies within half an
    interval of it. The scrape grid follows the samples, so a constant phase offset is no miss.
    Samples are de-duplicated and sorted; samples slightly outside the window are kept, so they
    can satisfy a scrape at an edge. Only expected scrapes inside [start, end] are counted.
    - Between consecutive samples a, b: n = round((b - a) / interval) intervals fit, so n - 1
      scrapes are expected in between, evenly spaced. n = 1 (jitter up to half an interval) is no miss.
      Tie: a gap of exactly 1.5 intervals rounds up, so its middle scrape is a miss
      (a sample exactly half an interval away is not near).
    - Before the first and after the last sample the grid continues at whole intervals; each such
      point inside the window is a miss (a first sample at 12 s in [0, 20] with a 5 s interval
      misses 2, 7 and, after the last sample, 17).
    - With no samples at all the grid is anchored on `start`: floor((end - start) / interval) + 1.
    """
    if interval_s <= 0:
        raise ValueError("interval_s must be positive")
    if end < start:
        raise ValueError("end is before start")
    eps = 1e-9
    samples = sorted({t / 1000.0 for t in timestamps_ms})
    if not samples:
        return int(math.floor((end - start) / interval_s + eps)) + 1

    def inside(t):
        return start - eps <= t <= end + eps

    missed = 0
    first, last = samples[0], samples[-1]
    k = 1
    while first - k * interval_s >= start - eps:         # before the first sample
        missed += inside(first - k * interval_s)
        k += 1
    k = 1
    while last + k * interval_s <= end + eps:            # after the last sample
        missed += inside(last + k * interval_s)
        k += 1
    for a, b in zip(samples, samples[1:]):
        n = int(math.floor((b - a) / interval_s + 0.5))
        missed += sum(inside(a + j * (b - a) / n) for j in range(1, n))
    return missed
