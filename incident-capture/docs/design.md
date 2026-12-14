# Incident capture inside pmm-client: design

Status: approved by the user ("go"), 2026-11-30, after a builder review. Nothing is built.
Background: `reports/PMM adaptive telemetry integration.md` and `research_notes/PMM adaptive telemetry integration/` (same workspace). PMM source read at `main` ea2c3f8, four days after 3.11.0. No PMM system has been run, so PMM behaviour below comes from code unless marked measured.

Marks: **[User]** decided by the user. **[Call]** proposed by the designer, open to correction. Everything unmarked is fact from source or follows from these.

## 1. Intent

**Who:** the person running MySQL under PMM, mainly DBAs and managed-service teams who investigate after the fact.

**What they get:** when a database has trouble, the evidence is already saved, including the seconds before anyone noticed, on one page with a likely cause and a suggestion.

**Why:** the user's goal is "end user who would get benefits from improved observability with local perseptron which will be faster then rules" **[User]**. PMM tickets since 2020 ask for incident detail to be captured (PMM-6479, PMM-12671, PMM-15020, PMM-15237).

## 2. Goals

1. Save detail automatically during MySQL incidents, starting before the trigger.
2. Run inside `pmm-client`, locally, with a small fixed resource budget **[User]**.
3. A small local neural network decides when to collect more, and learns on each installation **[User]**.
4. Dashboards that show what happened, why it was captured, and what it cost **[User]**.
5. Explain the incident and suggest a next step **[User: v1 stops here]**.

**Success measures [Call]**
- Main: on injected faults, how often a DBA finds the cause from Incident Detail when standard PMM did not show it.
- Network: earlier capture than tuned rules at the same extra cost (gate in section 9).
- Safety: no lost PMM scrape and database p99 regression under 2%.

## 3. Non-goals

- Lowering PMM's storage or collection. PMM's 5/10/60 s schedule is never slowed. Bursts add some storage.
- Applying fixes, or running them after approval. That is a separate later project.
- PostgreSQL, MongoDB, Valkey, RDS, Kubernetes operators, and pull-mode agents in v1.
- MySQL monitored from another host, or from a container that does not share MySQL's host **[Call]**: `/proc` would describe the wrong machine.
- PMM HA, external VictoriaMetrics, and any injected `VMAGENT_*` setting in v1 **[Call]**: the write credential differs there. The agent detects these and stays off.
- Predicting truly sudden failures.
- Trace sampling. No trace sampling control was found in PMM.

## 4. Anti-goals (failure even if it works)

- It makes a struggling database worse.
- It breaks or distorts an existing PMM graph or alert.
- It can stop PMM monitoring on a host.
- Query literals or personal data leave the host.
- The network is presented as better than rules without evidence.

## 5. Constraints

| Constraint | Consequence |
|---|---|
| A resolution change through PMM restarts the node's only vmagent | Never use PMM's inventory or settings API to act |
| `mysqld_exporter` can answer 429 when overlapping requests start with `custom_query.*` | Bursts never request `custom_query.*` |
| PMM's MySQL user normally has `MAX_USER_CONNECTIONS 10`. Worst case today: 3 scrapes x 3 + QAN 1 = 10; adding the sampler (1) and a burst (3) makes 14 | One sampler connection; bursts need measured headroom (7.7) |
| PMM's documented MySQL 8 grants are `SELECT, PROCESS, REPLICATION CLIENT, RELOAD, BACKUP_ADMIN` | Read-only product; no extra grants |
| No dedup flag is set in PMM; overlapping identical series are all stored | Burst series get their own metric names |
| MySQL 8 has no 5 s p99 in PMM | Read `performance_schema.events_statements_histogram_global` directly |
| Built-in agents can only send status, QAN and RTA data | Samples leave through a vmagent we own |
| On a standalone server, remote write needs a PMM Admin-role credential; HA and external VictoriaMetrics use others | Support the standalone case only; reuse the credential pmm-agent already holds; store no new secret |
| `pmm-agent` deletes every subdirectory of its temp directory on reload and stop | Keep the burst queue and incidents in a new data directory |
| MySQL QAN agents carry no service identity | Map services through the exporter's agent ID |
| Agent IDs can change (operators re-register) | Key all local state by service name |
| `agent/` is Apache-2.0, `managed/` is AGPL-3.0 | v1 changes only `agent/`; keep obs-agent's MIT notice |
| PMM requires Go 1.27.4 | Build in a container; do not depend on the host's Go 1.22.5 |

Minimum versions **[Call]**: PMM 3.11.0 on both sides, MySQL or Percona Server 8.0.28+, push mode, Performance Schema on, MySQL reached through a socket or loopback on the same host. If any is missing, the agent stays off and says why.

## 6. Approaches

1. **Bursts only.** Smallest. Detail starts after the trigger.
2. **Bursts plus a rolling record of the last minutes. Chosen [User].** Adds light constant polling and recovers the time before the trigger.
3. **Container calling PMM's API.** Dropped: each change restarts vmagent (about every 2.7 minutes at the bench agent's change rate, calculated). Still an option for RDS later.

Inside approach 2 **[Call]**: a second vmagent rather than reloading PMM's own one, because it can be killed without touching PMM's collection.

## 7. Design

```
 MySQL <---- one connection ---- SAMPLER (1 s) ---> ROLLING RECORD (memory, 5 min)
   ^                                |                        |
   |                                v                        | pinned on trigger
 mysqld_exporter              TRIGGER: rules | network       v
   ^                                |                  INCIDENT FILE (host only)
   | collect[]=... (burst only)     v                        |
 BURST VMAGENT <---- config ---- GUARDS <--- budgets         v
   | remote write                   |                   EXPLAIN + SUGGEST
   v                                v                        |
 PMM VictoriaMetrics <------- atc_* metrics <----------------+
        |
        v   Grafana dashboards (own folder)
```

All Go code lives in a new package `agent/agents/atc/`, started by the supervisor when enabled. It is not a server-visible agent type in v1. It is a sibling goroutine set, one per eligible MySQL service.

### 7.1 Enabling and configuration [Call]
- `pmm-agent.yaml` section `atc`, also by flag or environment, off by default. `mode: off | record | rules | shadow | network`.
- `record` keeps the rolling record only. `rules` lets rules trigger. `shadow` is `rules` plus the network logging what it would do. `network` lets the network trigger, with rules as fallback.
- New path setting `atc.data-dir`, default `<paths base>/data/atc` (same rule as PMM's Nomad data directory). Holds the burst queue, incidents, recordings and weights.
- Kill switch: creating the file `disable` in that directory stops all activity within 2 s.

### 7.2 Finding services and credentials
- The supervisor already holds the PMM vmagent's scrape config (`TextFiles["vmagentscrapecfg"]`). It contains each exporter's address, authentication and exact labels. Burst jobs are derived from it and re-derived whenever it changes.
- The exporter's agent ID is in the scrape labels (`instance`) and keys its process state, so it identifies the service. Database access uses that exporter's `myCnf`. If it is not usable, the service is skipped with a logged reason.
- If the PMM vmagent's environment is not the standalone default, the agent stays off.
- No code path calls inventory or settings APIs.

### 7.3 Sampler
Every query has a time limit (`MAX_EXECUTION_TIME` 200 ms) and a row limit. A late sample is skipped, never queued.

| Every | What | Limit |
|---|---|---|
| 1 s | about 20 named counters from `performance_schema.global_status`: running/connected threads, questions, row-lock waits and time, buffer-pool waits and reads, rows read, aborted connections | named rows only |
| 1 s | active sessions: id, user, host without port, command, state, time, statement digest | 200 rows |
| 1 s, only while row-lock waits are above 0 | blocking pairs from `performance_schema.data_lock_waits` | 100 rows |
| 5 s | statement latency histogram; p50 and p99 of the last 15 s | about 450 rows |
| 5 s | top 50 statement digests by total time, as deltas | 50 rows |
| 5 s | host CPU, disk busy time, free memory, swap | read from `/proc` |
| 10 s | replication lag and state | 1 query |

- Off Linux or without `/proc`, host signals are marked missing and the rest continues.
- If the PMM user's connection count is within 2 of its limit, three samples in a row exceed 200 ms, or the sampler's own database time (from its thread's statement totals) exceeds 1% of one core over a minute, the sampler drops to 10 s for 5 minutes and reports it.
- Only digests and digest text (no literals) are ever read. `SQL_TEXT` is never read.

### 7.4 Rolling record and incident files
- In memory, at most 16 MB per service; oldest data dropped first. Stage 2 keeps 60 s, for explanation only; stage 3 extends it to 5 minutes and adds files and commands.
- The record is always on while the agent is enabled. No policy can switch it off.
- On trigger the record is pinned and extended until the burst ends, then written to `incidents/` under `atc.data-dir`, owner-only (0600). (Stage 3.)
- Compressed JSON, versioned schema. Keep at most 100 incidents or 200 MB or 14 days, whichever comes first.
- Read with a new local command `pmm-agent atc incidents` and `pmm-agent atc show <id>`. Session IDs appear here only.

### 7.5 Triggers
**Baseline.** Per service and signal: median and spread for the same hour of day over 7 days; until that exists, over the available history. No trigger in the first 30 minutes except hard limits. Samples inside incidents are excluded from the baseline.

**Incident definition (the label, used afterwards, never an input)** **[Call, user has not objected]**
- p99 latency or connection errors above 4 x the service's own normal for 15 s or more; or
- p99 above an absolute limit the user can set, so slow decline cannot become "normal" (default: not set); or
- marked by the user: `pmm-agent atc mark <service> <start> <end>` (stage 3).

Statement errors are not used in v1 because they are only available at 60 s in PMM's default.

**Rules trigger.** Fires when one sign and one confirmation hold for 3 s:
- running threads above max(2 x CPUs, 4 x normal);
- row-lock waits above an average of 1 session;
- p99 above 4 x normal;
- disk busy above 90% with running threads rising;
- connected threads above 80% of `max_connections`.

Confirmation is any second item, or the same item for 10 s. These are starting values, tuned on the lab before any comparison.

**Network trigger.** Section 9.

**Two separate objects [Call].** A *capture* is what a trigger creates: it starts at the trigger and ends when the trigger signals have been normal for 60 s, or after 30 min. It exists and appears on dashboards even when a guard blocks the burst, with the guard named. A *label* is the after-the-fact incident above, used only for training and scoring. A label with no capture starting within 60 s before to its end is a miss and gets its own row. A capture with no label is a false capture. Bursts are shorter than captures. Baselines exclude both. `record` mode creates no captures except ones the user marks.

**Incident type** is chosen by simple rules from the same signals: locks, connections, disk, query plan, replication, memory, unknown. Trend lines, not the network, forecast disk-full and connection exhaustion.

### 7.6 Bursts
- Second vmagent from the binary pmm-client already ships, with its own data directory, port from the supervisor's port registry, loopback only. Always running when enabled; it also carries `atc_*` metrics. Config is rewritten and reloaded with `/-/reload`.
- Burst jobs read **collectors already enabled**, faster, chosen by incident type:

| Type | Collectors | Interval |
|---|---|---|
| locks | processlist, engine_innodb_status, eventswaits | 2 s |
| connections | processlist | 2 s |
| disk | file_events, eventswaits, engine_innodb_status | 2 s |
| query plan | eventsstatements | 10 s |
| replication | slave_status | 2 s |
| memory | memory_events | 10 s |
| unknown | processlist, engine_innodb_status | 5 s |

- `global_status` is always first in the collector list. `custom_query.*` and table-statistics collectors are never used.
- All burst metric names get the prefix `atc_burst_`. Identity labels (`service_name`, `node_name`, `environment`, `cluster`, and so on) stay; `job` is `atc_burst`. vmagent's own `up` and `scrape_*` series would reach PMM's Home and Nodes panels, so remote-write relabelling renames them to the same prefix. Both renames must be proven in stage 1.
- Every burst carries its own expiry. A restarted agent removes leftovers first. If pmm-agent dies, the child dies (Linux parent-death signal).

### 7.7 Guards (learning can never change these) [Call]

| Guard | Starting value |
|---|---|
| Burst length | 5 min maximum, then 15 min cooldown |
| Bursts | 2 per service per hour; 1 at a time per host |
| Connections | a burst starts only with at least 4 free connections for the PMM user, and stops below 2; the dashboard recommends raising the limit to 20 when this blocks bursts |
| Back off | stop the burst if a scrape takes over 50% of its interval, times out, or estimated added database time exceeds 2% of one core |
| Memory | 64 MB for the burst vmagent, 16 MB per service record |
| CPU | 2% of one core average for the agent, excluding database work |
| Faults | panic in our code is recovered and disables the feature until restart |
| Host | 8 services per host maximum |

Raising is immediate; lowering waits at least 30 s.

**Measuring database time.** PMM, QAN, bursts and the sampler share one MySQL user. The sampler's cost is exact, from its own thread. A burst's cost is estimated: that user's statement time during the burst (`events_statements_summary_by_user_by_event_name`) minus its rate in the minutes before, minus the sampler. It is labelled an estimate everywhere. If stage 1 shows it is not usable, the guard falls back to scrape duration and connections, and the metric is dropped.

### 7.8 Explain and suggest
Fixed templates, one or two per incident type, filled from the record. Each names its evidence and confidence (clear, likely, unclear). "Unclear" shows evidence with no suggestion. Suggestions are text only. `EXPLAIN` is not run automatically in v1.
- Grafana shows cause, suggestion type, totals and digests. The local command also shows session IDs and the exact `KILL` text for a person to review.
- Cause is exported as a label from a fixed list, never free text.

### 7.9 Metrics
Served on loopback, scraped by the burst vmagent every 5 s with the service's identity labels. No session IDs, users, hosts or literal query text as labels. Digest labels: at most 10 per incident. **Exception [User: "can we do both?", 2026-12-11]:** the incident evidence series may carry the *normalized* statement text (performance_schema DIGEST_TEXT, literals already replaced) as a `text` label, collapsed to single spaces and cut at 200 characters; any text that still contains a quote is sent empty. The digest stays beside it and links to Query Analytics, whose query id is the same digest.

Minimum set: `atc_mode`, `atc_risk`, `atc_signal_value`, `atc_signal_threshold`, `atc_policy_action{policy}`, `atc_burst_active`, `atc_bursts_total`, `atc_guard_active{guard}`, `atc_incident_active{type}`, `atc_incident_info{id,type,cause,confidence}`, `atc_incident_start_timestamp_seconds{id}`, `atc_incident_end_timestamp_seconds{id}`, `atc_blocked_sessions`, `atc_digest_wait_seconds_total{digest}`, `atc_latency_seconds{quantile}`, `atc_sampler_seconds_total`, `atc_db_time_seconds_total`, `atc_connections`, `atc_scrape_duration_seconds`, `atc_model_info{version}`, `atc_training_runs_total{result}`. Incident evidence: `atc_incident_query_seconds{id,role,digest,text}` (role = blocker, waiter or top) and `atc_incident_signal_value{id,signal}`. They are kept while the incident is open and for 10 minutes after it ends; ended incidents keep evidence for at most 4 per service and 16 in all, so a host carries at most 504 evidence series.

`atc_incident_*{id}` series are dropped 24 h after the incident ends.

## 8. Dashboards

Own Grafana folder, imported through the Grafana API by a script in the repository; datasource variable because PMM's datasource UID differs between servers; PMM's variable names (`environment`, `cluster`, `node_name`, `service_name`).

| Dashboard | Question | Main panels | Stage |
|---|---|---|---|
| Incident Detail | What happened, why? | incident list, cause, suggestion, before/during/after timeline, blocked sessions, top digests, PMM baseline beside burst data, Query Analytics link | 2 (record panels in 3) |
| Service Decision | Why was it captured? | risk or rule value against threshold, rule and network actions, guards | 2 |
| Cost and Health | Is it safe? | added database time, connections, CPU, memory, bursts, back-offs, errors | 2 |
| Shadow Comparison | Is the network better? | missed, time to detail, false bursts, cost, with incident counts; accepted and rejected retrainings | 4 |
| Fleet Overview | Where to look first? | risk by service, active incidents, agents down | 5 |

Samples from before the trigger reach PMM late. The record's aggregates are written with their original timestamps so the timeline shows them in place **(must be proven in the spike; if not possible, the record stays in the local file and the panel says so)**.

Grafana annotations are not used in v1: they need an Editor token and are visible across label-based access boundaries.

## 9. Network and self-learning

**Form [Call].** 7 networks voting, each 15 inputs-64-32-outputs, as in obs-agent (measured in Go: about 11 µs per decision, about 90 KB of weights). Inputs are the sampler signals relative to each service's own normal, plus time since change, current state, and the share of recent samples above normal over 1, 5 and 60 minutes. Actions: wait or burst (the record is always on). Decision every second, rate-limited by guards. Existing weights cannot be reused; inputs and actions differ.

**What "detail" means here [Call, see question 1].** Burst data: waits, file events, InnoDB status, memory, faster than PMM collects them. The record is the same for every policy, so the network is scored on bursts only. The whole product is scored on whether the cause was found.

**Reward** (worked out afterwards): plus for burst detail ready at incident start; minus per second without detail during an incident; minus for extra samples and database time; minus for frequent switching.

**Learning at three speeds [User wants self-study]**
1. What is normal: running statistics, always on.
2. What detail costs here: measured from bursts, always on.
3. The decisions: retrain a copy of the network.

**Order.** Experiments and the comparison use the existing Python code in the lab. The Go trainer is built only if full self-learning passes. Reward weights start from obs-agent's, are set on development faults, and are frozen before the test set is opened.

**Retraining.** A Go trainer, run as a separate low-priority process (`nice 19`, idle I/O), nightly or on drift, at most 10 CPU minutes a day, skipped when the host is busy. Data mix: a simulator built from this service's recordings, with lab fault shapes scaled to it; real local incidents with extra weight; lab data always present. Recording: 15 numbers a second, 14 days, owner-only.

**A new network is accepted only if** it catches at least as many lab-library faults at least as early; replays local recordings with no more false bursts or extra cost; and runs 24 h in shadow. The last three accepted versions are kept. If misses or false bursts then worsen, the previous one returns automatically. With few local incidents this mostly proves "not worse", and the dashboard says so.

**Gate for letting the network act.** Compared on identical inputs, with equal extra collection, on faults and setups not used in training: PMM alone, tuned rules, rules plus record, a simple "incident starting?" classifier, DQN with fixed weights, DQN with statistics only, DQN with full self-learning. Incidents are paired across policies, with independent client-side latency as truth. The DQN must miss no more than tuned rules, and capture earlier with a confidence interval excluding zero at no more extra cost, with at most 2 bursts per service-hour. If the classifier does as well, ship the classifier. If full self-learning adds nothing over statistics, drop it. If nothing beats rules, ship rules.

Known evidence: on the HTTP bench the lean agent missed 3/239 against 6/225 for threshold rules (p = 0.33, not distinguishable) and 14/230 for burn-rate rules (p = 0.006). Nothing is known yet on databases.

## 10. Testing

- **Unit:** sampler parsing, baselines, triggers, guards, record limits, templates, Go network against NumPy outputs. At least 80% coverage of new code; tests first.
- **Integration:** real MySQL and exporter in containers; burst configuration derived from a real scrape config.
- **Failure:** kill pmm-agent, burst vmagent, exporter, MySQL and PMM Server in turn; fill the disk; exhaust connections.
- **Faults:** lock storm, connection storm, disk stall, plan regression, replication lag, memory pressure; and harmless ones: backup, batch job, traffic spike.
- **Lab:** PMM Server 3.11.0; pmm-client 3.11.0 sharing Percona Server 8.4's network namespace (so MySQL and exporters are on loopback), with `MAX_USER_CONNECTIONS 10`; sysbench outside it. Plain `docker`, so Compose v2 is not needed. Disk is 94% full, about 54 GB free.

## 11. Stages and stops

| Stage | Build | Continue only if |
|---|---|---|
| 1. Safety spike (throwaway) | second vmagent, forced bursts, late-timestamp writes, renamed `up`, connection headroom, database-time estimate, one-connection sampler | criteria below |
| 2. Rules and bursts | sections 7.1-7.3, 60 s record, 7.5 rules, 7.6-7.9; three dashboards | guards hold; DBA test below |
| 3. Rolling record | section 7.4, local commands, record panels | overhead within guards; record shows causes bursts missed |
| 4. Network in shadow, self-learning | section 9, Shadow Comparison | gate in section 9 |
| 5. Network acts | opt-in hosts, Fleet Overview | same guards; every burst has a shown reason |

**Stage 1 passes [Call]** when, over 10 alternating pairs of 10-minute runs with and without the agent, at 30% and 70% load and during a lock storm:
- no PMM scrape fails that would have succeeded without the agent, and `up` panels are unchanged;
- all bursts end on time, including after each kill test;
- the 95% interval of median p99 change stays under 2% at 30% and 70% load, and under 5% in the lock storm;
- the burst vmagent stays under 64 MB. Between 64 and 128 MB the limit is raised and reported; above that, stop and reconsider the sender;
- bursts can start on a default install in at least half of attempts. Otherwise ask the user whether to require a higher connection limit.

**Stage 2 DBA test [Call; who takes part is question 2].** 12 injected faults, two per type, each judged once from standard PMM and once from PMM plus this tool, in random order, at least two people, not told the fault. Pass: cause found in at least 3 more of 12 with the tool, and no correct answer lost.

Each stage gets its own implementation plan. The first plan covers stage 1 only, then stage 2 once its results are in.

## 12. Where it lives [Call]

- Code: a branch of a `percona/pmm` fork, only under `agent/`. Local until the user decides to publish.
- Lab, trainer experiments, dashboards and import script: a new private repository beside `obs-agent`. The public `obs-agent` repository and the talk stay vendor-neutral.
- Custom `pmm-client` build first, following PMM's conventions. Before proposing a merge: check PMM-15237 and MySQL Real-Time Analytics (planned for 3.12), and write a pmm-specs entry.

## 13. Left to the builder

Package layout inside `agent/agents/atc/`, data structures, exact SQL, JSON schema, baseline algorithm details, template wording, panel layout, test tooling, and the trainer's hyperparameters.

## 14. Known unknowns

Second vmagent memory; database cost of each collector and of the sampler; whether late samples display correctly; whether `data_lock_waits` is affordable during a lock storm; how far lab-trained weights transfer; how much DBAs value this. Stages 1 to 3 are designed to answer these cheaply.

## 15. Questions and answers

1. Network scored on bursts only, and the simple classifier or rules may ship if the DQN is not better: designer's recommendation, adopted with the user's general "go".
2. Who takes part in the stage 2 DBA test: open, needed before stage 2.
3. Should guard state survive a pmm-agent restart: open, needed before stage 3. See section 18.

## 16. Spike findings so far (2026-12-01, before the final review)

Measured in the lab: PMM 3.11.0, Percona Server 8.4.13, one server, 20-core shared laptop. Original verdicts are kept in `pmm-capture-lab/results/quick.json`.

- Passed: renamed series, late samples, connection headroom (free never below 5 of 10), lock query (p95 6.7 ms with 127 waiting sessions), kill tests.
- Failed: second vmagent memory (128 MiB guard after about 147 s), the same with PMM down, and the burst database-time estimate (within 25% in 3 of 5, needed 4).
- Diagnostics, not acceptance: peak over 10 min 152 MiB and growing as designed; 129 with GOGC=30; 72 with forcePromProto; 40 and flat with GOMAXPROCS=2. The heap profile points at per-CPU zstd buffers.
- **Decided by the user:** run the burst vmagent with GOMAXPROCS=2 and repeat the memory and kill tests as a new test. Memory limits (64 and 128 MiB) are unchanged.
- Database-time estimate: use the section 7.7 fallback (scrape duration and connections); drop the metric.
- The disk queue cannot be bounded at 64 MiB (vmagent rounds up to 512), so the queue is memory-only and drops when full: burst data is lost if PMM is unreachable for more than about 3 to 4 minutes (measured before GOMAXPROCS=2).
- For the product: enforce memory with an operating-system limit (cgroup), because per-tick checks overshoot, and because a controller and launcher that hang together are not covered.

## 17. C3 redesign (2026-12-08, before any new run) [User: "go"]

**Why.** In the first overhead run the tool-off arms alone ranged from 66 ms to 77 s median p99 at "70%" load. A check on 2026-12-08 showed why: 70% of the 32-thread closed-loop maximum (1091 tps that day) is more than the 2-CPU MySQL sustains as a steady rate (731 of 764 tps achieved, p99 5-34 s), and other work on the shared laptop made even 30% unsteady. Those runs measured the host, not the tool, so they are void for C3. They stay in `results/overhead.json`, and the stage 1 report says why.

**Method, fixed now:**
- **Stable rate.** `lab/lab.sh calibrate --closed-loop-tps T` steps an open-loop rate through 20, 30, ..., 90% of T, 180 s each, and stops at the first unstable step. The stable rate is the highest stable step. A step (or run) is *stable* when the achieved rate is at least 98% of the asked rate, the p90 of sysbench's per-second p99 is at most 3x its median, and at least 60 seconds were measured.
- **Load.** The 30 and 70 conditions are 30% and 70% of the stable rate. The lock storm is on top of the 70% load, as before.
- **Quiet host.** Before every calibration step and every run, the host's 1-min and 5-min load must be below 12. Otherwise the run waits, polling every 60 s, and gives up after 4 h. The run resumes where it stopped.
- **Void pairs.** A pair whose tool-off run is not stable is void: not counted, and listed. A tool-on run that is not stable still counts, because the tool may be what made it unstable.
- **Unchanged.** 10-minute runs, alternating order, a `locks` burst from minute 3, at least 8 measured pairs per condition (`MIN_PAIRS`), the 95% interval of the median p99 change, and the limits (2% at 30 and 70, 5% in the lock storm).
- **Results.** `results/stable_rate.json` and `results/overhead-c3v2.json`. The run is 8 pairs per condition, overnight, with `systemd-inhibit --what=sleep:handle-lid-switch`.

**Ruling (2026-12-09) [User: "go" on option 1].** The overnight v2 run ended at 18:21 UTC on 2026-12-09.
- **30% load:** 8 pairs. The median p99 change is -3.5%, so no measurable cost. The 95% interval (about -10% to +11%) is wider than the 2% limit, so the result is inconclusive. Pair 1 ran through a host sleep (lid closed; logind ignores the inhibitor for the lid by default) and is re-run. Since lab commit 6de9eb2, a run whose wall-clock window outgrows its plan by more than 120 s voids its pair.
- **70% load and lock storm:** 7 of 8 and 8 of 8 tool-off runs were not stable, so those pairs are void and the result is inconclusive. Most of the noise came from the shared laptop: compiles and package installs drove host load to 8-15 between runs. Where both arms can be compared, they are alike. The connections guard ended 3 tool-on bursts early, as designed.
- **Decision:** C3 is accepted for stage 2 on the 30% result and the tool's measured cost (about 5 CPU s and 0.5-2 s of database time per 10-minute run). The 70% and lock-storm proof moves to a dedicated idle host in stage 3. The stage 1 report shows C3 as inconclusive, with this decision listed under "Decided by the user".

## 18. Stage 2 lab findings (2026-12-11)

The lab part of stage 2 passed: all six scenarios passed 3 out of 3 on the `atc-stage2` build at b1a24b0. The report is `incident-capture/results/stage2/REPORT.md`. The DBA test (section 11, question 2) is still to run, so stage 2 is not done.

**Open risk: guard state lives in memory.** The cooldown, the 2-per-hour budget and the length timers live in pmm-agent's memory, and a restart resets them. If pmm-agent crash-loops while the database is in trouble, each restart can start a new burst, which breaks the section 7.7 limits exactly when they matter. Neither the lab nor the unit tests cover this: the lab restarts pmm-agent before each run on purpose, to get a clean budget. Options:
- write the last burst times to the agent's data directory and read them at start;
- treat a restart as a burst for the cooldown, so no burst starts for 15 minutes after a restart;
- both.

Designer's recommendation: both. The cost is a small file and one lost capture window after a normal restart. This is question 3 in section 15.

**Not shown in stage 2:**
- the Home and Nodes panel changes in PMM's UI (only the dashboard JSON was checked);
- the exporter kill case (covered in stage 1);
- that off mode opens no port (shown only indirectly);
- a leaked first vmagent after a kill;
- C3 at 70% load and under a lock storm (moved to stage 3, section 17).

## 19. Fixes after the first dashboard demo (2026-12-11)

The first demo with the evidence build caught all 3 injected faults with the right type, but 5 incidents had no fault behind them and used the burst budget, so no real fault got a burst. These rulings change sections 7.5, 7.6 and 7.9; the code is on `atc-stage2`.

- **Warm-up (7.5).** It was specified but never wired. Only hard limits can fire until 30 minutes after a service's own first sample; a restart warms up again. — Cost if wrong: a fault in the first 30 minutes after a restart is caught only by a hard limit.
- **No burst for type unknown (7.6) [Call].** An `unknown` incident is recorded with its evidence but never asks the guards, so it spends no cooldown or hourly budget. When it is re-typed, it asks for a burst through the normal guards. A typed incident with `unclear` confidence still bursts: the demo's real query-plan fault was `query plan` / `unclear`. — Cost if wrong: an unknown episode that is a real problem gets no burst detail.
- **Disk hard limit (7.5).** Disk busy above 0.9 must hold for 10 s, and one of running threads, p99 or row-lock waits must be above 2x normal. It still fires during warm-up. — Cost if wrong: a disk incident with no database sign is left to the ratio rules.
- **The periodic `unknown` incidents** were real: NVMe write latency on the laptop rose from about 0.5 ms to 2–7 ms, commits waited on fsync, and p99 stayed above 4x normal for 2–2.5 minutes. They meet the 7.5 incident definition, so detection is unchanged. Proposed next step: read disk write latency from `/proc/diskstats` against its own normal, to type them as `disk`.
- **Evidence (7.9).** Top digests leave out reads of `performance_schema`, `information_schema`, `mysql` and `sys`, and `BEGIN`, `COMMIT`, `ROLLBACK`, `SET`, `SHOW`, `SELECT @@` (filtered in SQL and in Go); this applies to all digest data, not only the top role. The blocker row always exists for a lock incident: the running statement; or, for an idle blocker, its last write or locking read in the open transaction from statement history; or digest `""` with text `idle in transaction`. Its value is how long the blocking transaction was known to be open. Thread ids stay on the host. Two extra queries run only during lock waits, at most every 5 s, for at most 10 blockers.
- **Dashboards (8).** Timelines fed by series that exist only while on now get a 0 series per known value, so quiet ranges still have a time field. Mode and model is one joined query. `check.py` catches both kinds of fault. The lock suggestion now gives SQL instead of a `pmm-agent atc` command that does not exist yet.
- **Disk write latency (7.3, 7.5, 7.8, 7.9).** The sampler reads the worst whole disk's write latency from `/proc/diskstats` (Δ ms writing / Δ writes), with its own 10-minute median. It is not a trigger and not a classifier input. An incident that something else opened is typed `disk` when write latency is at least 2 ms and at least 4x its normal (normal floored at 0.1 ms); in type precedence it comes after memory and before unknown, and an open unknown incident is relabelled in place. New fixed cause `slow_disk_writes`. Exported as `signal="disk_write_latency"`, so the evidence bound is now 528 series per host, not 504. — Cost if wrong: a slow disk that moves no database sign opens nothing; a replica lagging from a slow disk is typed `replication`.
- **Second demo (16:15–18:01 UTC).** Lock, plan and connection faults each captured with a burst (+10 s, +4 s, +1 s); two false `unknown` incidents from p99 alone, no burst. Exported latency (`atc_latency_seconds`) is now carried for 15 s between the sampler's 5 s histogram reads, like detection's p99: it was set on one tick in five and PMM's scrape never saw it. `demo-report` counts an incident that was already open when a fault started (the lock fault landed in an `unknown` incident opened 108 s earlier and typed `locks` at +10 s).
