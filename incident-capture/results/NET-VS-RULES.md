# Network vs rules on injected database faults: results (round 3)

Pre-registered verdict (frozen before the test set was recorded): Round 3 (design 16). One incident per injected fault that produced a label. Detection time from the fault start: the first second at or after it at which the policy, asked from an idle capture machine, would start a capture; not capped; no fire up to the last label end is a miss; labels with no injected fault are left out. Operating points are matched on firing-seconds per calm hour. Primary comparison: 'rules + network (statistics only)' against tuned rules, on test set test3. It passes if (1) its raw miss count is no higher than the rules'; (2) the 95% bootstrap interval of the paired delay difference (it minus rules) over incidents both detected is below zero; (3) its firing-seconds per calm hour are no more than the rules' + 5%; and it must have been matched on dev. Secondary, descriptive: rules + classifier, network alone (statistics only, fixed weights), classifier alone. Recommendation: if rules + classifier passes the same criteria, rules + classifier; else if the primary passes, rules + network; else rules.

## Primary verdict: **PASS**

- all three criteria hold

Rules + classifier against the same criteria: pass

**Recommendation (pre-registered rule): rules + classifier.**

Delay: from the injected fault start to the first second the policy fires, not capped. A miss: no fire from the fault start to the label end. Delay difference: policy minus rules, negative = faster. Firing: whether the policy would start a capture now, asked of an idle capture machine every second. One incident per injected fault (labels under the same fault merged). Pre-fired: already firing the second before the fault started (delay 0). Unexplained: labels with no injected fault start, left out.

## All policies (test set)

| Policy | Incidents | Misses | Median delay s | Delay diff vs rules, mean [95% CI] | Firing-s per calm hour | Pre-fired | Unexplained | Excluded |
|---|---|---|---|---|---|---|---|---|
| Never fires (floor) | 225 | 225 | - | - | 0.0 | 0 | 77 | 5 |
| Tuned rules | 225 | 8 | 13.0 | - | 137.3 | 33 | 77 | 5 |
| Rules + network, statistics only (primary) | 225 | 7 | 8.5 | -4.3 [-5.9, -2.6] (n=212) | 134.4 | 33 | 77 | 5 |
| Rules + classifier | 225 | 5 | 6.0 | -6.9 [-8.8, -5.3] (n=215) | 139.0 | 36 | 77 | 5 |
| Network alone, statistics only | 225 | 28 | 4.0 | +1.3 [-2.5, +5.4] (n=191) | 111.6 | 27 | 77 | 5 |
| Network alone, fixed weights | 225 | 169 | 34.5 | +21.3 [+8.9, +34.7] (n=53) | 12.8 | 2 | 77 | 5 |
| Classifier alone | 225 | 3 | 5.0 | -6.8 [-8.9, -4.7] (n=216) | 122.3 | 34 | 77 | 5 |

Misses vs rules, exact McNemar p (primary): 1.000 (primary-only misses 5, rules-only misses 6)

## By fault kind (descriptive)

| Kind | Incidents | Tuned rules misses / median delay | Rules + network, statistics only (primary) misses / median delay | Rules + classifier misses / median delay | Network alone, statistics only misses / median delay | Network alone, fixed weights misses / median delay | Classifier alone misses / median delay |
|---|---|---|---|---|---|---|---|
| conn | 15 | 0 / 14 | 1 / 22 | 1 / 9 | 4 / 68 | 15 / - | 1 / 18 |
| cpu | 69 | 6 / 31 | 2 / 23 | 2 / 22 | 2 / 22 | 45 / 36 | 1 / 21 |
| lock | 63 | 0 / 8 | 0 / 10 | 0 / 3 | 16 / 2 | 55 / 48 | 0 / 3 |
| query | 58 | 1 / 14 | 0 / 1 | 0 / 7 | 0 / 1 | 38 / 4 | 0 / 6 |
| spike | 20 | 1 / 62 | 4 / 34 | 2 / 1 | 6 / 66 | 16 / 71 | 1 / 2 |

## What the talk may and may not claim

- May claim: adding a small local network to tuned threshold rules detected injected faults 4.3 s sooner on average than the rules alone, over the faults both detected (95% interval 2.6 to 5.9 s), with no more missed faults and no more firing in calm periods.
- In a lab, on 225 injected database incidents of these kinds: conn, cpu, lock, query, spike; three database instances on one shared machine; compared offline on identical recordings.
- May not claim: results for fault kinds not tested, for production systems, or for full self-learning (not part of this test).

## Setup

- Frozen parameters: `results/nvr/frozen/params.json` (matched on dev: {'rules': True, 'classifier': True, 'dqn_rolling': True, 'dqn_frozen': True, 'rules_dqn': True, 'rules_classifier': True}); default rules fire 90.3 s per calm hour on dev; cost per capture-second in training 0.04.
- Test runs: ['20261207T160249Z']; dev runs: ['20261203T112704Z', '20261203T151623Z', '20261204T074105Z', '20261204T115100Z', '20261207T070705Z'] (dropped: ['20261203T075253Z']).
- Lab: three database containers (2 CPUs, 2 GB each) on one shared laptop; numbers are indicative.
- Round 1 (strict hit: a capture had to start near the incident): `results/round1/NET-VS-RULES.md`; round 2 (overlap hit, lead capped at 60 s): `results/round2/NET-VS-RULES.md`.
