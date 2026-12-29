# Round PG-1: assist (shipped PostgreSQL rules plus perceptron), failed on dev

Verdict: FAILED ON DEV, never scored. No operating point matched the firing band on the dev recordings, so the pre-registered comparison could not be run. Round PG-2 follows (ruling S13).

## Pre-registration

- Freeze commit: 2711038 (`chore(nvr): freeze round PG-1`), file [`freeze-pg1.json`](freeze-pg1.json), created 2026-12-28 14:08 UTC, lab commit d037f0d.
- Dev set: `pg-dev`, runs 20261223T080341Z, 20261223T165307Z and 20261228T094242Z (hashes: `pg-dev-manifest.sha256`).
- Baseline: the shipped PostgreSQL gated rules (scale 1.0, hold 2, confirm 10), never tuned.
- Pass rule: round 4's, verbatim (misses no more; 95% interval of the paired delay difference below 0; calm firing no more than the rules' plus 5%; at least 200 injected faults; operating point matched on dev).
- Band: [0.9, 1.0] x the rules' dev firing budget of 7.32 s per calm hour, that is [6.59, 7.32].
- Grids: scale 1.0, 1.25, 1.5, 2.0; hold 2, 3, 4; cut 0.05 to 0.95 in steps of 0.025 (round 4's `CUT_GRID`).

## Frozen settings (`round_pg1/params.json`)

| Setting | Value | Matched on dev |
|---|---|---|
| Shadow cut | 0.95 | no |
| Assist | scale 2.0, hold 2, cut 0.95, confirm 10 | no |

## Why it failed on dev

The cut grid stopped at 0.95. At that cut the perceptron alone fired 15.7 s per calm hour in shadow, and the assist (gated rules at scale 2.0, hold 2, or the perceptron at 0.95) fired 18.9 s, against a budget of 7.32 s. Both are more than twice the top of the band. The tuner returned the closest grid point with `matched: false`, and the pass rule requires a matched operating point.

## Test set

`pg-test1` was never recorded and never scored. `python -m nvr.round_pg1 score` now refuses. `lab/nvr.sh record pg-test1` and the pg-test1 seal in `nvr/data.py` now require round PG-2's `freeze-pg2.json`, so `freeze-pg1.json` cannot open pg-test1.

## What follows

Round PG-2 (`nvr/round_pg2.py`, ruling S13) re-tunes on the same three pg-dev runs. It keeps the same baseline, pass rule, band, scale and hold grids. Its cut grid is `CUT_GRID` plus 0.96, 0.965, 0.97, 0.975, 0.98, 0.985, 0.99, 0.993, 0.995, 0.997, 0.998 and 0.999. Its pre-registration is `freeze-pg2.json`.
