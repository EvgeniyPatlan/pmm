# PMM incident capture: stage 2 lab report, PostgreSQL (E2)

Measured in the lab: PMM 3.11.0, Percona Distribution for PostgreSQL 17.12.1 (a primary, `lab-pg-1`, and a streaming replica, `lab-pg-replica-1`), one server, on a shared laptop. The numbers are indicative.
The load is pgbench tpcb-like at 20% of the measured maximum rate (16 clients, scale 10). The agent runs in `rules` mode; PostgreSQL has no trained model in E2.
The rules for the scenarios are the same as in the MySQL report (`../stage2/REPORT.md`): each scenario runs 3 times and passes only on 3 out of 3, and every judgment reads only samples that had landed in PMM after the scenario's own fault.

Builds: `types_capture` ran on `atc-e2-postgres` at 89313a5 (run 3, 2026-12-22). The other five scenarios ran on 16c51f5 (run 2, 2026-12-19). The one change between them, 89313a5, touches only the replica's replication reading, which is absent on the primary those five scenarios use.

| Scenario | Mode | Result | Evidence over 3 runs |
|---|---|---|---|
| lock_capture | rules | pass 3/3 | Each lock storm opened a new `locks` incident with cause `lock_contention`. The incident started 2.5, 2.3 and 2.1 s after the storm (the limit is 15 s), and `atc_burst_active` was 1 after it. Each burst wrote 615 `atc_burst_*` series. No PMM scrape was missed. |
| types_capture | rules | pass 3/3 | Six faults per run, each judged on the incident it opened (table below). Every fault got an incident of the expected type and cause within its limit. |
| up_unchanged | rules | pass 3/3 | 25 PMM `up` series before the burst and 25 during it, 0 `up` series from the agent. No scrape was missed. |
| guards_hold | rules | pass 3/3 | With connections held, the connection guard blocked the burst. Then 8 storms in about 50 min gave exactly 2 bursts per run, 1,220 s apart (outside the 900 s cooldown, at most 2 per hour), each 120 s long. No scrape was missed. |
| kill_tests | rules | pass 3/3 | Four kills: pmm-agent, the burst vmagent, PostgreSQL and PMM Server. Each time the burst was on before the kill and had ended after it, one long-lived agent vmagent remained and PMM was healthy afterwards. PMM missed 19, 25 and 15 client scrapes per run, which these kills cause on purpose and are not counted. |
| off_is_off | off | pass 3/3 | No `atc_*` sample in the window after the switch, no agent vmagent, no agent data directory. |

**Stage 2 PostgreSQL lab result: pass.** All six scenarios passed 3 out of 3.

## types_capture: time from fault to incident (s)

| Fault | Expected type, cause | Limit | Run 1 | Run 2 | Run 3 |
|---|---|---|---|---|---|
| lock | locks, lock_contention | 120 | 4.0 | 4.4 | 4.5 |
| conn | connections, connection_storm | 120 | 1.5 | 1.2 | 1.4 |
| plan | query plan, plan_regression | 120 | 4.2 | 8.1 | 4.9 |
| idle_xact | long transaction, long_transaction | 420 | 313.3 | 313.2 | 314.3 |
| temp | disk, temp_files | 120 | 12.5 | 11.5 | 12.0 |
| replica | replication, replication_lag | 120 | 74.7 | 72.1 | 76.6 |

The long-transaction and replica times follow from their limits, not from detection speed: a transaction counts as long after 300 s, and replay lag counts after 60 s held for the 10 s confirm time. Incident start times are whole seconds, so the figures carry up to 1 s of rounding.

## MySQL with the E2 build

The six MySQL scenarios ran again on the E2 build (16c51f5, 2026-12-18 22:47 to 2026-12-19 03:17 UTC) and all passed 3 out of 3. Their files in `../stage2/` now hold this run; see the note there.

## Superseded results

Kept unedited in `superseded/`. Each failure was in the agent or the lab, was fixed with a test that failed first, and was re-run.

- `superseded/run1/` (2026-12-18, build 47d54e3). Three causes, found from the PMM data:
  - The ratio-only lock storm (20 waiters) fell inside the agent's 30-minute warm-up after each per-run restart, where only hard limits trigger. The PostgreSQL storm now fills connections (80 clients), as the MySQL storm does, so it crosses the connections hard limit (16c51f5).
  - pgbench hot-row waves of 9 to 12 lock waiters lasting up to about 110 s opened false `locks` incidents every few minutes and mistyped other faults. Lock waiters now have a floor of 6 (e3daa73).
  - Nothing triggered on replication lag. A replication hard limit was added (e3daa73).
  - `types_capture`'s first steps also ran inside the warm-up; it now starts warm (16c51f5).
- `superseded/run2/types_capture.json` (2026-12-19, build 16c51f5). Five of six faults passed; the replica fault opened no incident. The sampler reads replication every 5 s and left the reading empty for the 4 s between, so the 10 s confirm count restarted every 5 s. The last reading is now carried for up to 10 s (89313a5).

## Rulings made while running the lab

Recorded in the plan's ledger.

1. After 89313a5 only `types_capture` re-ran; the other five scenarios stand from run 2. Cost if wrong: the report mixes two builds for scenarios the change cannot reach.
2. MySQL was not re-run after e3daa73 and 89313a5, which change only the PostgreSQL package and docs. Cost if wrong: a MySQL change goes unnoticed; the unit and golden tests still cover it.
3. The run-3 attempt on 2026-12-20 was refused by the lab's 20 GiB disk check before any scenario started (space used by unrelated work on the host) and ran again on 2026-12-22 unchanged. Cost if wrong: none.
