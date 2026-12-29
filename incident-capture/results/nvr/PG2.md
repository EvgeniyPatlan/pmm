# Round PG-2: assist (shipped PostgreSQL rules plus perceptron), held-out result

Verdict: PASS on the pre-registered rule. The assist policy is a little faster than the rules, with the same misses and the same calm firing. `assist_approved` stays false; the 24 h shadow run (Task 11) decides approval.

## Pre-registration

- Freeze commit: 9205d2f, file [`freeze-pg2.json`](freeze-pg2.json), on lab code 69a5780. The file holds hashes of `round_pg2/params.json`, `classifier_postgresql_pg2.json`, `tuning.json` and the `nvr/*.py` code; scoring is refused if any hash differs.
- `pg-test1` was recorded only after the freeze; `lab/nvr.sh` refuses to record it without `freeze-pg2.json`.
- Settings frozen on the three `pg-dev` recordings only: firing budget 7.32 s per calm hour (band 0.9 to 1.0 of that); shadow cut 0.9655; assist scale 1.0, hold 2, cut 0.995, confirm 10. Both operating points matched on dev (`round_pg2/params.json`, `tuning.json`).
- Baseline: the shipped PostgreSQL gated rules (scale 1.0, hold 2, confirm 10), never tuned.
- Pass rule, round 4's verbatim: (1) misses no more; (2) the 95% bootstrap interval of the paired delay difference (assist minus rules) on faults both caught lies below 0; (3) calm firing seconds per hour no more than the rules' plus 5%; at least 200 injected faults.

## Test set

- Run `pg-test1/20261228T202112Z`, 6.5 h, seed 1798489273, three PostgreSQL services (pg1 to pg3). File hashes: `results/nvr/pg-test1-manifest.sha256`.
- Rows per service: 23,395, 23,394 and 23,396 of about 23,400 s, no gap.
- 370 faults started, no injection errors: spike 80, conn 71, lock 62, plan 59, cpu 53, temp 45 (pg1 122, pg2 127, pg3 121).
- 4 injections were skipped because the host 1-minute load was above 24 during a compiler build (1 on pg1, 1 on pg2, 2 on pg3).
- The scorer counted 290 injected faults (need 200): VALID. The 80 spikes are harmless decoys that `round4.validity` leaves out, so 370 − 80 = 290.

## Numbers

Table 1. Round PG-2 on pg-test1 (scorer output)

| Policy | Incidents | Misses | Median delay s | Firing-s per calm hour |
|---|---|---|---|---|
| Shipped rules | 207 | 16 | 15.0 | 1.4 |
| Assist (rules + perceptron) | 207 | 16 | 13.0 | 1.4 |

Delay difference (assist minus rules, n=191): mean -1.6 s, 95% interval [-2.1, -1.2]

Table 2. Criteria

| Criterion | Result | Value |
|---|---|---|
| (1) Misses no more | PASS | 16 vs 16 |
| (2) Faster on faults both caught | PASS | interval high end -1.2 < 0 |
| (3) Calm firing no more than rules plus 5% | PASS | 1.4 vs 1.4 |
| Operating point matched on dev | PASS | |

## What the pass means and what it does not

- The gain is modest: median delay 13 s against 15 s, mean 1.6 s sooner. It is real by the pre-registered interval, but small.
- The misses are identical (16 and 16). The perceptron adds speed, not coverage.
- Calm firing is identical. This fits dev, where the perceptron alone fired 0 calm seconds per hour at cut 0.995: the assist point sits on the edge of the band, so on calm data the perceptron rarely adds a firing.
- The live demo (README, "PG-2 demo result") showed flat scores on lock and temp storms and a crossing about 9 s after a load stop. This test workload has no load stops, so criterion 3 here says nothing about that case.

## What was not checked

- Design 7.8a, the share of model-started captures typed within 10 s: the lab replay does not run the typing step, so it is not measured here.
- Ruling P4 is not covered by this replay.
- The 24 h live shadow run (Task 11) has not run. It decides whether assist is approved; `assist_approved` stays false until then.
- No live PMM capture was scored; the result is from the lab replay of the recorded metrics.
