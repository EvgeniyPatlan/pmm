# PMM incident capture: stage 2 lab report

Measured in the lab: PMM 3.11.0, Percona Server 8.4.13, one server, on a shared laptop. The numbers are indicative.
The agent under test is the `atc-stage2` build at b1a24b0 (`bin/pmm-agent` from 2026-12-09, in image `atc-client:dev`).
The rules are the same as in stage 1. Each scenario runs 3 times and passes only on 3 out of 3. Inconclusive is never a pass, and any fail stops the stage.
Every judgment reads only samples that had landed in PMM (written at least `PMM_LAG_S` = 30 s earlier) after the scenario's own fault. A missing sample makes a check unknown, and an unknown check makes the run inconclusive.

| Scenario | Mode | Result | Evidence over 3 runs |
|---|---|---|---|
| lock_capture | rules | **pass** 3/3 | Each lock storm opened a new incident of type `locks` with cause `lock_contention`. The incident started 4.3, 0.3 and 0.9 s after the storm began (the limit is 15 s). This is the time to detect the incident, not to the first burst sample. The incident's start time is a whole second, so the figures carry up to 1 s of rounding. `atc_burst_active` was 1 after the storm and `atc_burst_*` series landed in PMM. No PMM scrape was missed, and cleanup was clean. |
| up_unchanged | rules | **pass** 3/3 | There were 19 PMM `up` series before the burst and 19 during it, and 0 `up` series from the agent. No scrape was missed. |
| guards_hold | rules | **pass** 3/3 | First the connection check: with connections held, the agent's latest reading was at most 3 free, the `connections` guard was active, and no burst started. Then 8 storms in about 50 min gave exactly 2 bursts per run, 1,205–1,220 s apart. That is at most 2 per hour and outside the 900 s cooldown. Each burst lasted 100–125 s, read from 5 s samples. No scrape was missed. |
| kill_tests | rules | **pass** 3/3 | Four kills: pmm-agent, the burst vmagent, MySQL and PMM Server. Before each kill, a landed sample showed the burst on. After each kill, a landed sample of `atc_burst_active` = 0 arrived within the burst's 5-minute length limit plus the lag allowances. One agent vmagent remained, the long-lived one the design keeps, and PMM was healthy afterwards. PMM missed 8, 10 and 8 client scrapes per run. That is expected, because these kills disrupt PMM on purpose, so for this scenario missed scrapes are not counted against it. |
| shadow_logs | shadow | **pass** 3/3 | The classifier's actions were exported (`classifier_series` = 1). There was 1 burst per run and 13 rule firings per run, counted as samples where a rule fired, not all samples. Every burst had a rule firing next to it. None came from the classifier alone. |
| off_is_off | off | **pass** 3/3 | No `atc_*` sample was written in the 90 s window after the switch. No agent vmagent ran, and the host reported `/usr/local/percona/pmm/data/atc` absent. |

**Stage 2 lab result: pass.** All six of Task 13's scenarios passed 3 out of 3 on the fixed tests.

## Re-run on the E2 build

The six scenarios ran again on the `atc-e2-postgres` build at 16c51f5 (2026-12-18 22:47 to 2026-12-19 03:17 UTC, log in `run.log`) and all passed 3 out of 3. The scenario JSON files in this folder now hold that run; the table above describes the stage-2 run, which is in git history. In the re-run the lock storm's incident started 0.4, 0.4 and 0.6 s after the storm, and `kill_tests` missed 14, 8 and 9 client scrapes. The PostgreSQL results are in `../stage2-pg/REPORT.md`.

Stage 2 as a whole, per spec section 11, also needs the DBA test: 12 injected faults, two of each type, with at least two people who are not told the fault. The spec's open question 2, who takes part, is still the user's to answer. Stage 2 is not done until that test runs.

## Open product risk (for the spec)

- **Guard state lives in memory.** A pmm-agent restart resets the cooldown, the 2-per-hour budget and the length timers. If pmm-agent crash-loops while the database is in trouble, each restart can start a fresh burst. The lab never tested this, because it restarts pmm-agent before each run to get a clean budget. The guard's unit tests do not cover it either. Possible fixes are to persist the last burst times on disk or to count restarts. This goes to the spec as an open item.

## Not checked

- **Dashboards.** The Home and Nodes panel changes were not checked in PMM's UI. Only the dashboard JSON was checked, by `check.py` and its unit tests.
- **Exporter kill.** This case was left out by ruling. Stage 1 covered it, and the burst vmagent scrapes the exporter but does not own it.
- **Listening ports.** `off_is_off` does not list them. The agent's metrics server lives inside pmm-agent, so "no extra port" is shown only indirectly: zero fresh `atc_*` samples, no agent vmagent and no agent data directory.
- **A leaked first vmagent.** `kill_tests` allows one agent vmagent after a kill, so it would not notice if the long-lived one were replaced by a leak. A leaked second one fails the check.
- **Stage-1 C3 (overhead)** is inconclusive and was accepted by the user for stage 2 on 2026-12-09. The 70% and lock-storm proof moves to a dedicated idle host in stage 3. See `../REPORT.md`.

## Superseded results

All superseded results are kept unedited in `superseded/` (and two older ones in this folder). Each was wrong because of the test or the lab, not the agent. Each was fixed with a test that failed first, then re-run from scratch.

- `lock_capture.no-broker.json` and `lock_capture.in-cooldown.json` are the first runs. They went without the host broker, then back to back into the guard cooldown left by the run before. A laptop suspend (lid closed, 05:46–07:37 UTC) also stretched one run. Suspend pauses the agent's monotonic clock.
- `superseded/lock_capture.json` read the storm's start after the helper's 4 s settle, so a capture 1 s in looked like none.
- `superseded/up_unchanged.json` and `superseded/guards_hold.json` were judged inside the cooldown left by the run before. pmm-agent now restarts before each run, outside the measured window.
- `superseded/kill_tests.json`: the PMM Server case demanded that the burst end at once. The spec asks that bursts "end on time", which means within the length limit.
- `superseded/off_is_off.json` counted the shadow run's last series, which PMM's roughly 5-minute lookback still showed.
- `superseded/off_is_off.no-dir-check.json`: the data-directory check could not read the client and counted "unknown" as a pass.
- `superseded/*.pre-review.json` (lock_capture, up_unchanged, guards_hold, kill_tests, shadow_logs) passed, but on weaker checks that a fresh review found:
  - a missing `atc_burst_active` sample counted as "burst ended";
  - the connection guard check could not fail once the rate guard had blocked;
  - lock_capture's evidence was not tied to that run's incident;
  - shadow counted every sample, about 120, instead of firings.
- `superseded/guards_hold.restart-inside.json` came out inconclusive 3/3. The fixed connection check restarted pmm-agent inside the window and cost 1 scrape. The check now runs first.
- `superseded/guards_hold.max-free.json` came out at 2 passes and 1 inconclusive. In run 1 the guard did block: PMM shows 2 free, the guard active and no burst. But the check took the highest free count in a window that still held the sample from before the hold. It now reads the latest value.

## Rulings made while running the lab

All are recorded in the plan's ledger (`.superpowers/sdd/2026-12-08-pmm-capture-stage2/progress.md`). Each is listed with its cost if it is wrong.

1. MySQL registration is retried across pmm-agent's restart after setup. Cost if wrong: none; a lab setup race.
2. Stage-2 scenarios run through the host broker (`lab/lab.sh stage2`). Cost if wrong: none.
3. pmm-agent restarts before each burst scenario's run, outside the measured window, so each run starts with a clean guard budget. Cost if wrong: guard state across restarts is not exercised; see the open product risk above.
4. The storm time is taken before the host helper returns. Cost if wrong: none.
5. Time limits are set per scenario (`guards_hold` takes about 50 min per run). Cost if wrong: a hung run takes longer to stop.
6. `off_is_off` counts only fresh samples. Cost if wrong: a late write from the previous mode could hide inside the 90 s window.
7. `kill_tests` lets a burst end by its length limit. Cost if wrong: a burst that outlives its capture by up to 5 minutes still passes.
8. `off_is_off` checks the data directory on the host, and an unknown answer is inconclusive. Cost if wrong: none found.
9. One long-lived agent vmagent is allowed after a kill, and more than one fails. Cost if wrong: a leaked first vmagent would not be caught.
10. Mode switches replace only the client (`lab/lab.sh client --atc MODE`) and never run `down`, which would remove the user's other containers and volumes. Cost if wrong: stale PMM inventory; the client is unregistered first.
11. The test fake answers "no data" for unmatched queries. Every judge now grades "no data" as inconclusive. Cost if wrong: a query typo in an untested branch reads as inconclusive, not pass.
12. The runner keeps going after a fail so that one lab session gives every verdict, but the report treats any fail as a stop. Cost if wrong: lab time spent after a fail.
13. The guards_hold connection check runs first, on the fresh budget, and reads the latest free count. Cost if wrong: none; PMM data confirmed the guard blocked in every run.
