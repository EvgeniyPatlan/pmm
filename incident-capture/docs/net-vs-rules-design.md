# Network vs rules on MySQL: replay comparison (design)

Date: 2026-12-03. Parent spec: `2026-11-30-pmm-incident-capture-design.md` (called "the spec" below).
Marks: **[User]** decided by the user, **[Call]** designer's call, open to correction.

## 0. Two-day PoC version (supersedes conflicting parts below) [User, 2026-12-03]

The user has **2 days** to deliver a PoC: **the network-vs-rules verdict on MySQL, with numbers** **[User]**. No live demo. Changes to the design below:

- **Denser faults [User: "pick up more incidents in an hour"].** Faults last 30-90 s, ramps 15-60 s, calm gaps 1-3 min, on 3 services side by side. Expected about 35 labelled incidents an hour across the lab, so about 6-7 h of test recording gives 200. Dev recording about 3 h. Cost: faults come almost back to back, which is less realistic; the results say so.
- **Shorter windows [Call].** Network and rule normals: trailing 10 min, warm-up 10 min (was 60 and 30). Label normal: trailing 10 min. Capture end: inputs back within 2x normal for 30 s (was 60 s), or 30 min.
- **No simulator [Call].** A burst does not change what the sampler records, so the dev recordings themselves are the training environment: the network trains by replaying them with rewards from the labels. Section 7's simulator is dropped.
- **Fault types [Call].** Harmful: lock storm, connection storm, disk stall, plan regression. Harmless: traffic spike. Replication lag, memory pressure, backup and batch job are dropped; the results claim nothing about them.
- **Stage 1 [Call].** Closed with the report written on the 28 recorded runs (lock at 4 pairs), not by re-running the last pair.
- **Execution [Call].** Done inline by the designer, with one fresh whole-branch review at the end, instead of a reviewer per task.
- **Timeline.** Day 1: stage 1 report; 3-service lab, fault injector, recorder; dev recording; training and tuning; freeze with hashes and the pre-registered verdict. Night 1: test recording (about 7 h, unattended, sleep blocked). Day 2: scoring, `results/NET-VS-RULES.md`, review.
- **Disk.** The user frees disk to at least 20 GB before any lab run **[User]**.

## 1. Intent and why

The user's goal is "end user who would get benefits from improved observability with local perseptron which will be faster then rules" **[User]**. The talk and the product both rest on one claim: a small local network starts capturing detail earlier than tuned rules, at the same extra cost.

That claim is only shown on an HTTP bench (obs-agent: 7.4 s vs 10.8 s to detail, misses 3/239 vs 6/225, misses not distinguishable). Nothing is known on databases. In the spec's order it is tested only in stage 4, after two full builds. The user chose to test it first **[User: "A first", 2026-12-03]**, because if the network cannot beat rules on MySQL, that changes what is worth building and what the talk may claim.

## 2. The question

On injected MySQL faults never used in training, with equal extra collection:
1. Does the network miss no more incidents than tuned rules?
2. Does it start capturing earlier, with a 95% interval of the paired lead-time difference that excludes zero?
3. Does it beat a simple "incident starting?" classifier on the same inputs?

The answer may be "no". A clear "no" is a successful outcome of this stage.

## 3. Goals, non-goals, anti-goals

**Goals**
- A paired, reproducible comparison of the policies in section 6 on real lab recordings of MySQL faults.
- A short results document with one verdict per question above, per-fault-type tables, and what the talk may and may not claim.

**Non-goals**
- Dashboards, the burst sender, the rolling record, explain-and-suggest, the DBA test (spec stage 2 B, done later).
- Go code, pmm-agent changes, anything shipped to users.
- Full self-learning (retraining during the test stream) **[Call]**: deferred to spec stage 4. This stage tests fixed weights and statistics-only adaptation. If neither beats rules, full self-learning has nothing to rescue on this evidence.
- Changing obs-agent. It is talk material and stays read-only.

**Anti-goals (failure even if it runs)**
- The network presented as better than rules without the section 8 evidence.
- Anything tuned, trained or looked at on the test set before every policy is frozen.
- Rules handicapped: they get the same tuning effort and the same dev data as the network.
- Faults the network can only "win" because of something the rules cannot see (all policies get the same inputs).

## 4. Approaches

1. **Record real faults, replay through every policy [chosen, User]**. Real data; every policy sees exactly the same incidents (paired); one laptop suffices. Cost: many lab hours. Limit: a burst does not change what the sampler records, so effects of a policy's own actions are not modelled. That is acceptable here because the question is about timing of the decision, and the record is the same for every policy (spec section 9).
2. Simulator only: fast, but fault shapes would be invented; rejected by the anti-goal above.
3. Live head-to-head, each policy acting on the lab: closest to real, but one laptop runs them one after another (about 7x the lab time) and incidents are not paired. Rejected.

## 5. Lab and recording

**Lab [Call].** The stage 1 lab (`pmm-capture-lab`): PMM Server and client 3.11.0, Percona Server 8.4.13, PMM user with `MAX_USER_CONNECTIONS 10`, sysbench outside the client, everything labelled `atc-lab`, all stage 1 safety rules. Work happens on a new branch `net-vs-rules` of that repo. Code is experiment quality but tested (80% coverage, tests first); results are kept.

**Recorder.** The stage 1 one-connection sampler, extended to the spec 7.3 signals needed for the 15 network inputs, written once a second to a local file. Same time and row limits as 7.3. It never reads `SQL_TEXT`.

**Truth (never an input).** Client-side latency and errors from sysbench, per second, read from the load container. The incident label follows spec 7.5: p99 or connection errors above 4x the service's own normal for 15 s or more. Label start is the first second of that window.

**Injection log (never an input).** What was injected, when, with which parameters. Used only to check labels and to split results by fault type.

**Fault library [Call].** Spec section 10 types, each with randomised intensity, duration (1-10 min) and onset shape (sudden, or ramp over 30-180 s; ramps are where "earlier" can show):
- harmful: lock storm, connection storm, disk stall, plan regression, replication lag, memory pressure;
- harmless look-alikes: backup, batch job, traffic spike (to measure false captures).
Between faults: calm gaps of 3-15 min, background load drifting between 20% and 70% of the measured maximum.

**Volume [User: three services, 2026-12-03].** Target at least 200 labelled incidents in the test set (the HTTP comparison used about 230 per policy). One MySQL service yields about 2 labelled incidents an hour, so the lab runs **three MySQL services side by side**, each with its own sysbench and its own fault schedule, all registered with the same PMM Server and each with its own PMM user limited to `MAX_USER_CONNECTIONS 10`. Estimated: about 10 h of dev recording and about 35 h of test recording, roughly 5 overnight sessions, run unattended under `systemd-inhibit --what=sleep`, started only when the 5-min load is below 15 and free disk is at least 20 GB. Faults on the three services are scheduled independently, so they overlap only by chance; each incident is scored on its own service.

**Deadline.** None given by the user. If one appears, the fallback is the four required fault types and fewer incidents; the verdict is then weaker and the results say so.

## 6. Policies compared

All run on identical recorded inputs, second by second, with the same guards (spec 7.7) and the same cap of at most 2 bursts per service-hour.

| Policy | What it is |
|---|---|
| PMM alone | never captures; the floor |
| Tuned rules | spec 7.5 rules trigger, thresholds tuned on dev (section 7) |
| Classifier | logistic regression on the same 15 inputs predicting "label starts within 30 s"; threshold tuned on dev **[Call]** |
| DQN, fixed weights | 7 voting networks, 15-64-32-2 (wait or burst), weights trained on dev, frozen |
| DQN, statistics only | same weights; per-service normals keep updating during the test stream (spec 9, speed 1 and 2) |

"Rules plus record" from spec 9 is dropped here **[Call]**: the record does not change when a capture starts, so its timing equals tuned rules.

## 7. Training and tuning (dev set only)

- **Network code.** obs-agent's `nn.py` is copied unchanged; `dqn.py` is copied and changed only where it must be (2 actions instead of 5 level changes, 1 s decisions instead of 5 s ticks), each change marked in the file. obs-agent's MIT notice is kept; obs-agent itself is not modified **[Call]**.
- **Simulator.** Built from dev recordings: calm segments and fault segments spliced, scaled in intensity and time, with fitted reading noise (obs-agent's approach). The network trains in it; obs-agent's selection step (dev seeds, voting groups) picks the 7 networks.
- **Reward.** Spec section 9 form; weights start from obs-agent's and are tuned on dev.
- **Rules.** Thresholds and confirmation times searched on dev for the earliest capture at the same false-capture budget as the network. The rules get at least as many tuning trials as the network gets training runs.
- **Matching cost.** Each policy's operating point is set on dev so false-capture seconds per hour are equal across policies (within 10%). Equal extra collection is then checked again on the test set and reported.
- **Freeze.** When everything is frozen, the commit hash and the SHA-256 of each frozen artifact are written to the ledger before the test set is opened.

## 8. Test set and scoring

- **Separation.** Test recordings use fault parameters and setups not used in dev **[Call]**: different intensities and onset lengths, a different buffer pool size, and a different table count. Test files are recorded into a separate directory and not read until the freeze is recorded.
- **Per incident and policy.** Capture or miss (spec 7.5 definition: a capture starting from 60 s before to the end of the label); lead time = label start minus capture start (positive is earlier).
- **Per hour and policy.** False captures, burst-seconds, switches.
- **Statistics.** Lead time: paired difference per incident (network minus rules), 95% bootstrap interval over incidents. Misses: paired test on discordant incidents (exact McNemar). Per-fault-type tables are descriptive only.
- **Verdicts (spec section 9 gate).** The network passes if it misses no more than tuned rules, is earlier with the interval excluding zero, at no more extra cost and at most 2 bursts per service-hour. If the classifier does as well, the classifier is the recommendation. If statistics-only adds nothing over fixed weights, it is dropped. If nothing beats rules, the recommendation is rules, and the talk must not claim the network is faster on databases.

## 9. Outputs

- `results/NET-VS-RULES.md`: the verdicts, the main table (misses, median lead, interval, false captures per hour, burst-seconds per hour per policy), per-fault-type tables, and a plain list of what the talk may and may not claim.
- Recordings (dev and test), the injection logs, the frozen artifacts and their hashes, kept in `results/`.

## 10. Constraints carried from stage 1

All stage 1 rules hold: only `atc-lab` docker objects; never `docker restart atc-client`; no PMM inventory or settings API after setup; no `custom_query.*`; never `SQL_TEXT`; PMM grants and `MAX_USER_CONNECTIONS 10` unchanged; passwords and live UUIDs never in results; never push; never change a threshold to turn a fail into a pass; original fails stay on record.

## 11. Prerequisites

1. Stage 1 closed: the last lock pair run (or the report written with 4 lock pairs, user's choice) and `results/REPORT.md` committed.
2. Free disk at least 20 GB (3.5 GB on 2026-12-03, filled by a workload outside the lab).

## 12. Risks and known unknowns

- Lab faults may not look like production faults; the verdict holds for these fault shapes only, and the results document says so.
- Some fault types may yield few test incidents; per-type numbers are descriptive.
- Laptop noise adds latency spikes that may be labelled as incidents. They count for every policy alike (paired), and the injection log shows them as unexplained.
- Replay cannot show effects of bursts on the database; stage 1 measured those separately.

## 13. Decisions from the builder check [Call unless marked]

1. **Captures vs bursts.** Detection is scored on the capture start (the decision), as spec 7.5 defines it: a capture exists even when a guard blocks its burst. Guard-blocked captures are counted and reported separately per policy, so the cap never turns a detection into a miss.
2. **Normals.** Every policy, including the rules and the classifier, gets the same normals: a rolling median and spread per signal over the trailing 60 min, after a 30 min warm-up at the start of each recording, excluding seconds where that signal is above 4x its normal. "DQN, fixed weights" freezes its normals at the end of the warm-up; "DQN, statistics only" keeps them rolling. That is the only difference between the two. Spec 7.5's same-hour-over-7-days baseline needs weeks of data and is out of scope here.
3. **Labels.** The label's own normal is the rolling median of client p99 and error rate over the trailing 10 min, excluding labelled seconds. Whatever crosses the label is an incident, harmless look-alike or not; the injection log never changes a label, it only names the type in reports. Captures with no label are false captures.
4. **Operating point of the network.** It bursts when Q(burst) - Q(wait) is above a bias `b`; `b` is the knob tuned on dev, like the rules' thresholds and the classifier's cut-off.
5. **Capture end and cost.** Captures end by one rule for all policies: every network input back within 2x normal for 60 s, or 30 min. Each burst lasts min(5 min, capture length). Extra collection is total burst-seconds per service-hour. Operating points are matched on dev by false-capture seconds per hour (within 10%); on test the gate requires total burst-seconds per service-hour no more than tuned rules + 5%.
6. **Pre-registered verdict.** Primary comparison: "DQN, statistics only" vs tuned rules. Misses: raw count no higher than rules. Lead time: paired over incidents both captured, 95% bootstrap interval excluding zero; misses are reported separately, never imputed. Classifier vs rules and fixed-weights vs statistics-only are secondary and descriptive. This wording is committed before the test set is opened and is not changed afterwards.
7. **Fault types.** Required: lock storm, connection storm, disk stall (I/O throttling of the `atc-mysql` container through `docker update`), plan regression (index dropped or statistics skewed on the sysbench tables). Attempted, dropped if they cannot be made reliable: replication lag (a replica container labelled `atc-lab`, allowed by the stage 1 rules), memory pressure. Harmless: backup (`mysqldump` inside the lab), batch job, traffic spike. A dropped type narrows what the results may claim; it does not block the stage.
8. **Truth stream.** sysbench runs with errors ignored and reconnects on. Label errors are sysbench errors plus reconnects per second. The first 30 s after any load (re)start and any truth gap over 5 s are marked missing; an incident overlapping missing truth is excluded for every policy alike and counted.
9. **Branch.** `net-vs-rules` branches from `safety-spike` after stage 1 is closed.
10. **Talk wording.** The "what the talk may claim" list is written vendor-neutral, without database or product names, as the talk requires.

## 14. Left to the builder

File layout inside the branch; recorder file format; simulator details beyond section 7; bootstrap settings; how fault parameters are drawn, within section 5.

## 15. Round 2 (2026-12-04) [User: "go ahead, count overlapping captures but it shouldn't overload laptop"; rest Call]

Round 1 (commit 420b5d5, `results/NET-VS-RULES.md`) failed the pre-registered verdict. The final review found that a "miss" meant "no new capture started near the incident" (an open capture merged several incidents) and that the network's training reward credited being in a capture, which scoring did not. Round 1 stays as recorded. Round 2 is a new pre-registered comparison with its own freeze and a fresh test set; where it conflicts with sections 6-8 and 13, this section wins.

1. **Hit [User].** A capture serves an incident when it overlaps the window from 60 s before the label start to the label end, including a capture that opened earlier. Lead = label start - start of the earliest serving capture, capped at +60 s, so a capture left open long before cannot claim more than the early window. A capture serving no label and touching no excluded label is false.
2. **Cost and matching.** Because merged captures are no longer false, operating points are matched on dev by **total capture-seconds per service-hour**. Tuned rules are matched within 10% of default rules on dev. Every challenger is then matched into 0.9-1.0x the tuned rules' dev capture-seconds per service-hour, with burst-seconds per service-hour no more than the tuned rules'. This way the test gate below is not failed just by where in the band tuning landed (review of ff71d8e). Among matched settings the tuner picks the fewest misses, then the earliest median lead. On test the gate requires both total capture-seconds and burst-seconds per service-hour no more than tuned rules + 5%.
3. **Primary policy: rules + network.** A capture starts when the rules or the network ("statistics only") fires. Its knobs, rule scale and hold plus network bias, are tuned jointly to the same budget. Secondary, descriptive: rules + classifier, network alone (statistics only and fixed weights), classifier alone. Recommendation: if rules + classifier passes the same criteria, rules + classifier; else if the primary passes, rules + network; else rules.
4. **Reward.** The reward matches scoring: +1 once per incident at the second it first becomes served, plus earliness (lead / 60); -1 once per incident whose label ends unserved; a cost per capture-second; -0.2 per capture start. Exploration follows a teacher (the classifier's "label within 30 s" target) half of the time and random actions otherwise, a warm start for the network. The cost per capture-second is chosen from {0.005, 0.01, 0.02, 0.04} by training on two dev runs and scoring the held-out third (20261204T074105Z), then the networks are retrained on all dev.
5. **Data.** Dev: 20261203T112704Z plus round 1's opened test runs 20261203T151623Z and 20261204T074105Z. 20261203T075253Z is dropped (recorded before the stronger CPU and query faults). Test: new set `test2`, setup not used in dev (buffer pool 384M, 6 tables), new seeds, at least 200 usable incidents.
6. **Truth seconds.** A sysbench report's second is its segment start + its own `[ Ns ]` counter, not its rounded timestamp, so two reports landing in one wall-clock second no longer overwrite each other.
7. **Freeze.** The test loader refuses any directory under a test set unless the freeze matches, and the freeze check also compares the code hashes.
8. **Laptop load [User].** The 20-core laptop is shared with other work, so the lab stays bounded. The user ruled that a host load of 45-70 from other work is not a problem, so the load guards only catch extremes:
   - Recording starts only when the 5-min load is below 80.
   - The injector skips a new fault while the 1-min load is above 100, logged as `skipped_load`.
   - Databases keep `--cpus 2`, sysbench `--cpus 1`, PMM stopped (R3).
   - Training, tuning and scoring run in one tool container limited to `--cpus 2` with single-threaded numpy, one job at a time.
9. **Pre-registered verdict (round 2).** Primary: rules + network ("statistics only") vs tuned rules on `test2`. It passes if (1) its raw miss count is no higher than the rules'; (2) the 95% bootstrap interval of the paired lead difference over incidents both served is above zero; (3) its capture-seconds and burst-seconds per service-hour are each no more than the rules' + 5%.
10. **Host suspend during test2 (2026-12-07).** The first `test2` run (20261204T115100Z) stopped when the lid closed at 2026-12-04 15:32:54 local time; `systemd-inhibit --what=sleep` does not block lid-close suspend. On resume 65 h later the run wrote one more sample per database, plus a sysbench backlog burst into truth. Left in, a capture open at the suspend would count as about 236 000 capture-seconds and the run's service-hours would read 67 h. Rule, fixed before any policy was scored and taken from the system journal, not from results: every line of that run at or after 15:32:54 is cut (rec, inject, truth); the untouched files stay in `results/nvr/test2-raw/`. The trimmed run holds 1.7 h per database and 127 usable incidents. A second run, 20261207T070705Z (3 h, `--what=sleep:handle-lid-switch`), brings `test2` past 200 usable incidents. Both runs are scored together; the frozen code is unchanged.

## 16. Round 3: detection time from the fault start (2026-12-07)

Round 2 could not tell policies apart. Tuned rules missed 0 of 239 test2 incidents, and almost every policy hit the 60 s lead cap, because captures are open about half the time. A smaller capture budget does not fix this. On dev, even rules 24 times less sensitive than the default keep captures open about 480 s/h, and median leads stay near the cap. So round 3 measures what "faster than rules" means directly: how soon each policy fires after a fault starts, at an equal false-alarm level. The user chose this round after seeing that analysis.

1. **Onset and incidents.** One incident per injected fault that produced at least one label. Labels whose start falls between a fault's start and 60 s after its stop belong to that fault; they are merged (first label start, last label end) and the onset is the fault start. A fault the recording ended inside runs to the end. Labels with no injected fault (load steps, "unexplained") and labels near missing truth are left out and reported as counts. Harmless spikes that produce a label are incidents like any other.
2. **Firing and detection.** Every second each policy is asked whether it would start a capture now, as seen from an idle capture machine (no capture open, last change long ago). This is the same question for every policy, because a model's output while a capture is open starts nothing (review of the round-3 draft). Detection is the first non-missing second at or after the onset at which it fires, up to the merged label end; delay = that second - onset, not capped. No fire is a miss. Firing in the second just before the onset too counts as pre-fired (still delay 0).
3. **Cost.** Firing-seconds per calm hour. Calm seconds are not missing and lie outside every injected fault except spikes ([start, stop + 60 s]), every explained label ([start, end + 60 s]) and every unexplained label ([start - 60 s, end + 60 s]). Seconds before a known fault start are calm, so firing early is charged. Spikes are decoys, so firing on one is a false alarm. No calm seconds at all refuses to score.
4. **Tuning on dev.** Tuned rules are matched within 10% of default rules' calm firing. Every challenger is matched into 0.9-1.0x the tuned rules'. Among matched settings the fewest misses win, then the shortest median delay. A challenger not matched on dev fails the verdict. Rules + model: the rule scale is chosen from {1, 1.5, 2, 3, 4} (hold 3), jointly with the model knob.
5. **Training.** Unchanged from round 2 (reward, teacher, 7 seeds, 4 passes); cost per capture-second fixed at 0.04, round 2's held-out pick. The networks and the classifier are retrained on the new dev set.
6. **Data.** Dev: 20261203T112704Z, 20261203T151623Z, 20261204T074105Z, and the two test2 runs 20261204T115100Z (trimmed, 15.10) and 20261207T070705Z, now opened. 20261203T075253Z stays dropped. On dev, default rules fire about 90 s per calm hour, median delay 13 s, 31 misses of 404 fault incidents. Test: new set `test3`, setup not used before (buffer pool 320M, 8 tables), new seeds, dev load rates, at least 200 fault incidents (about 6.5 h). Recorded with `systemd-inhibit --what=sleep:handle-lid-switch`.
7. **Pre-registered verdict (round 3).** Primary: rules + network ("statistics only") vs tuned rules on `test3`. It passes if (1) its raw miss count is no higher than the rules'; (2) the 95% bootstrap interval of the paired delay difference (it minus rules) over incidents both detected is below zero; (3) its firing-seconds per calm hour are no more than the rules' + 5%; and it must have been matched on dev. Secondary, descriptive: rules + classifier, network alone (statistics only and fixed weights), classifier alone. Recommendation: if rules + classifier passes the same criteria, rules + classifier; else if the primary passes, rules + network; else rules.
8. **Scope of this change.** Round 3 is the last change to the scoring rule in this PoC. Whatever the result, it is reported with rounds 1 and 2.
