# Round 4: assist (shipped rules plus perceptron) on MySQL, held-out result

Verdict: FAIL. MySQL stays shadow only (design 7.8). The assist policy missed fewer faults and detected sooner, but it fired too much while the databases were calm.

## Pre-registration

- Freeze commit: 75ee18c (`chore(nvr): freeze round 4`), file `results/nvr/freeze-round4.json`, lab commit 59ac988.
- Settings frozen on dev only: firing budget 66.46 s per calm hour; assist scale 2.0, hold 2, cut 0.7, confirm 10; shadow cut 0.675.
- Baseline: the rules as shipped, gates included (rulings R1 to R7 in the E1 plan); no re-tuning.
- Pass rule, against the shipped rules on the test set: (1) misses no more; (2) the 95% bootstrap interval of the paired delay difference (assist minus rules) on faults both caught lies below 0; (3) calm firing seconds per hour no more than the rules' plus 5%; at least 200 injected faults.

## Test set

- Run `test4/20261216T182704Z`, recorded 2026-12-16 18:27 UTC to 2026-12-17 00:57 UTC (6.5 h), seed 1797445624, three services, loads at the dev max rates. File hashes: `results/nvr/test4-manifest.sha256`.
- 301 injected faults counted by the scorer (need 200): VALID. Zero injection errors.
- An earlier run (`20261216T132155Z`) was voided before scoring: its host broker was killed when the controlling session closed, 5.0 h in. It was never scored.

## Numbers

Table 1. Round 4 on test4 (scorer output, `results/nvr/round4/score.json`)

| Policy | Incidents | Misses | Median delay s | Firing s per calm hour |
|---|---|---|---|---|
| Shipped rules | 197 | 3 | 12.0 | 4.2 |
| Assist (rules plus perceptron) | 197 | 0 | 7.0 | 16.8 |

Table 2. Criteria

| Criterion | Result | Value |
|---|---|---|
| (1) Misses no more | PASS | 0 vs 3 (McNemar p = 0.25) |
| (2) Faster on faults both caught | PASS | mean -5.6 s, 95% interval [-6.0, -5.1], n = 194 |
| (3) Calm firing no more than rules plus 5% | FAIL | 16.8 vs 4.2 s per calm hour |
| Operating point matched on dev | PASS | |

## What the failure means

The settings were matched on dev, where the budget was 66.46 firing s per calm hour. On test4 the shipped rules fired only 4.2 s per calm hour, so the 5% margin was about 0.2 s. The perceptron added about 12.6 s per calm hour, well inside the dev budget but far over the test margin. Criterion 3 is relative to the rules on the same data, so this is a fail as pre-registered. Per design 7.8 the test is not re-run with changed settings; any new attempt is a new round on newly recorded data.

## What was not checked

- Design 7.8a, the share of model-started captures typed within 10 s: the lab replay does not run the typing step, so it is not measured here.
- Step 5 (24 h live shadow run) is not run, because step 4 failed.
- No live PMM capture was scored; the result is from the lab replay of the recorded metrics.
