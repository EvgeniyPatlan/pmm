# PMM Incident Capture for every PMM database: design

Date: 2026-12-14. Status: approved by the user on 2026-12-14.
Builds on: `incident-capture/docs/design.md` (the MySQL design, called "the base design" below) and
`incident-capture/docs/net-vs-rules-design.md` (the model comparison, rounds 1 to 3).
Code today: branch `atc-stage2` of the fork EvgeniyPatlan/pmm, package `agent/agents/atc`, lab in `incident-capture/`.

Tags: [User] decided by the user; [Call] my call, open to correction.

## 1. Intent

Get Incident Capture accepted into PMM itself [User]. Today it works only for MySQL. A PMM user running PostgreSQL,
MongoDB or Valkey/Redis should get the same thing: detection within seconds, a capture of the evidence, and an
explanation, from a component that is off by default and bounded in cost.

The perceptron is part of the product, not a lab curiosity [User]: on every engine it starts captures itself, with
the rules as a backstop [User]. Each engine gets its own perceptron [User], and that perceptron is allowed to act only
after it has passed a held-out test on its own engine [Call, user agreed to the shape in conversation].

## 2. Goals

1. One engine-neutral core in pmm-agent, with a small adapter per engine (approach A) [User].
2. Adapters for PostgreSQL, MongoDB and Valkey (which also covers Redis, through PMM's Valkey service type).
3. A new capture mode, `assist`: a capture starts when the engine's perceptron fires or when the rules fire, inside the
   same guards [User: "perceptron acts with rules as backstop"].
4. A trained perceptron per engine, frozen in the release, with the same input layout as the MySQL one.
5. For each engine, evidence a PMM reviewer can check: lab scenarios passing 3 of 3 (as stage 2 did for MySQL), and a
   pre-registered held-out fault test (as round 3 did for MySQL) before `assist` is allowed on it.
6. A sequence of upstream pull requests small enough to review, starting with a refactor that leaves MySQL unchanged.

## 3. Non-goals

- ProxySQL and HAProxy. Their incidents are backend or pool problems that the database behind them already shows
  [Call].
- Remote services (RDS, Azure, any non-loopback host). The base design's local-only rule stays.
- TLS connections to the database. Same as MySQL today; a later change for all engines at once.
- Per-installation learning. Weights are fixed per release. The base design's self-learning stays a later stage.
- Automatic fixes. v1 explains and suggests, on every engine.
- One shared model across engines (approach B, rejected below).

## 4. Anti-goals (failure even if it works)

- Any change in MySQL behaviour from the refactor. The round-3 golden vectors and the stage-2 lab scenarios must give
  the same results before and after.
- A perceptron acting on an engine where it has not passed that engine's test.
- New database grants, new database users, or writes to the database.
- Sampling that costs more than the MySQL budget: under 1% of one core of database time per service, and the agent's
  own CPU under 2% of one core.
- Load on a single-threaded Valkey that a DBA could notice (section 7.4).
- Weakening any guard to make an engine pass.

## 5. Constraints

- PMM's process: specs belong in Percona-Lab/pmm-specs under `tickets/<JIRA-KEY>-<name>/`; commits and PRs are titled
  `PMM-XXXX Short summary` and signed off; each Go PR passes `make prepare-pr`; new non-agent Go files carry the
  license header. Our current branch uses a different commit style, so upstream branches are cut fresh from it.
- Credentials come only from what pmm-agent already holds for that service's exporter (base design 7.2). No new
  configuration for credentials.
- The supervisor passes the core one `ATCInputs` value; it is extended, not replaced.
- Lab: the existing Docker lab on a shared 20-core laptop, tool containers capped at 2 CPUs, everything labelled
  `atc-lab`. The user's other containers are never touched.
- Engine versions: those PMM 3.11 supports. The lab uses one current version per engine [Call]: Percona Distribution
  for PostgreSQL 17, Percona Server for MongoDB 8.0, Valkey 8.

## 6. Approaches

A. One core, one adapter per engine, one perceptron per engine. Chosen [User]. Each model is trained and tested on its
own engine, which is the evidence reviewers will ask for. It splits cleanly into PRs. Cost: native code and lab work
per engine.

B. Shared signal roles and one perceptron for all engines. Rejected: a lock wait in MongoDB does not behave like one in
InnoDB, the model would favour whichever engine supplied the most faults, and one mixed test proves less per engine.

C. Read signals from PMM's exporters every second instead of querying the database. Rejected: exporters are not built
for 1 s scrapes (several mysqld_exporter and mongodb_exporter collectors are expensive), which breaks the cost budget,
and they cannot show who blocked whom, so direct queries would still be needed.

## 7. Design

### 7.1 Core and adapter split

The core keeps: normals, ratios, rules engine, features, perceptron evaluation, capture lifecycle, guards, burst
vmagent, rolling record, explain engine, metrics, kill switch, warm-up, the 8-services-per-host limit.

An adapter supplies, per engine [Call on the exact shape; the builder may adjust names]:

| Adapter part | What it is |
|---|---|
| Match | Which exporter agent type it serves (`MYSQLD_EXPORTER`, `POSTGRES_EXPORTER`, `MONGODB_EXPORTER`, `VALKEY_EXPORTER`) |
| Credentials | Parse that exporter's requested state into a connection; refuse non-loopback and TLS, with a logged reason |
| Sampler | One connection; a 1 s fast sample and slower samples; returns a sample with the engine's signals, sessions, blocking pairs, latency, top statements and free connections |
| Signals | An ordered list of about 10 signal names, which are gauges and which are counters, and the rule signs and thresholds on them |
| Types and causes | The incident types and causes the engine can report, and the explain templates |
| Burst | Which collectors of that engine's exporter to scrape faster, per incident type |
| Model | The engine's frozen weights file (section 7.6) |
| Free connections | How to compute free connections for the guard |

The base design's sample struct becomes engine-neutral: signals as a name to value map in the adapter's order, plus
evidence lists (sessions, blocking pairs, top statements) whose fields are the common subset (id, state, wait, time,
statement id, normalized text). Engine-only fields go in a per-engine extra field that only that engine's explain
templates read.

`atc_*` metric names stay. Each series gains the label `engine` (mysql, postgresql, mongodb, valkey) [Call]. Signal
names in `atc_signal_value{signal}` are the engine's own names.

### 7.2 Credentials per engine

| Engine | Source in the requested state | Notes |
|---|---|---|
| MySQL | `TextFiles["myCnf"]` | Unchanged |
| PostgreSQL | env `DATA_SOURCE_NAME` (a `postgres://` URL or socket form) | Set `default_transaction_read_only=on`, `statement_timeout=200ms`, `application_name=pmm-atc`, so its own sessions can be excluded |
| MongoDB | env `MONGODB_URI` | `readPreference=primaryPreferred` is not needed: every command used runs on the node itself. `maxTimeMS` 200 on each command; `appName=pmm-atc` |
| Valkey | the `--redis.addr` argument (`redis://user:pass@host:port`) | Only the commands in 7.4. `CLIENT SETNAME pmm-atc` |

The supervisor's `publishATCInputs` collects these alongside `myCnf`, keyed by exporter agent id. The values are
secrets: never logged, never exported, compared only for change detection (as `myCnf` is today).

### 7.3 Signals per engine

Starting lists [Call]. Each engine's list is final only after the lab tuning of that engine (section 8), and then it is
frozen with the model, because the perceptron's inputs follow it.

PostgreSQL (from `pg_stat_activity`, `pg_stat_database`, `pg_locks`, `pg_stat_statements` when installed):
active backends; total connections; backends waiting on a lock (`wait_event_type = 'Lock'`); idle in transaction;
age of the oldest transaction (s); commits plus rollbacks per s; blocks read from disk per s; tuples returned per s;
temp files per s; deadlocks plus conflicts per s; p99 query time (ms).
Evidence: `pg_blocking_pids()` pairs, waiting and blocking queries by `query_id` (normalized text from
`pg_stat_statements` only; `pg_stat_activity.query` is never read because it holds literals).

MongoDB (from `serverStatus`, `$currentOp`):
active readers plus writers (`globalLock.activeClients`); queued readers plus writers (`globalLock.currentQueue`);
current connections; operations per s (opcounters sum); documents scanned per s (`metrics.queryExecutor.scannedObjects`);
keys scanned per s; write conflicts per s; pages read into the WiredTiger cache per s; available read plus write
tickets (inverted, so higher means worse); asserts per s; p99 operation time (ms).
Evidence: `$currentOp` with `waitingForLock`, `planSummary` (COLLSCAN), `queryHash`; no literal filters (only the
shape is kept, as QAN does).

Valkey/Redis (from `INFO` sections and `LATENCY LATEST`):
connected clients; blocked clients; commands per s; keyspace misses per s; evicted keys per s; rejected connections
per s; used memory as a share of `maxmemory` (or of host memory when unset); latest fork time (ms); expired keys per s;
p99 command time (ms, from `INFO latencystats` where available, else from `LATENCY` events).
Evidence: `SLOWLOG GET 32` (command names and key counts, never argument values), `CLIENT LIST` only during a capture
(blocked command names, idle times).

p99 latency per engine is a known unknown (section 12): only MySQL has a server-side histogram that is cheap to read.

### 7.4 Sampler cost and safety per engine

- One connection per service, reused, as on MySQL. A late sample is skipped, never queued.
- PostgreSQL: the 1 s sample is two queries (activity summary, database counters). `pg_locks` is read only while
  lock waits are above 0, limited to 100 rows. `pg_stat_statements` every 5 s, top 50 by total time, as deltas.
- MongoDB: `serverStatus` with sections excluded that are large and unused (for example `tcmalloc`, `metrics.commands`)
  every 1 s; `$currentOp` limited to 200 operations every 1 s while queues or active clients are above normal, every
  5 s otherwise.
- Valkey: `INFO` every 1 s (constant time). `CLIENT LIST` and `SLOWLOG` only inside a capture, at most every 5 s,
  because `CLIENT LIST` is linear in clients on a single-threaded server. Commands outside this allowlist are never
  sent: `INFO`, `LATENCY LATEST`, `SLOWLOG GET`, `CLIENT LIST`, `CLIENT SETNAME`, `CONFIG GET maxmemory`,
  `CONFIG GET maxclients`. `KEYS`, `SCAN`, `MONITOR` and `DEBUG` are never sent.
- The base design's back-off applies on every engine: three slow samples in a row, or own database time above 1% of
  one core over a minute, drops the sampler to 10 s for 5 minutes.
- Own database time: PostgreSQL from `pg_stat_statements` rows of the `pmm-atc` session's statements; MongoDB from
  the sampler's own measured command time; Valkey from `INFO commandstats` deltas for the allowlisted commands.

### 7.5 Guards per engine

All base-design guards apply unchanged. Free connections per engine:

| Engine | Free connections |
|---|---|
| PostgreSQL | `max_connections - superuser_reserved_connections - current backends` |
| MongoDB | `connections.available` from `serverStatus` |
| Valkey | `maxclients - connected_clients` |

### 7.6 Perceptron per engine

- Same model as MySQL: one neuron, inputs = the engine's N clipped log-ratios, plus the 60 s and 300 s shares above
  2 x normal, capture open, and time since change. N is the length of the engine's signal list, so the input count is
  N + 4 (15 for MySQL).
- Weights file per engine, `detect/classifier_<engine>_<round>.json`, holding: engine, signal names in order, weights,
  bias, cut-off, hold, version, the lab commit it was frozen at, and `assist_approved` (true only after the engine's
  test passed, section 7.8). Golden vectors per engine prove the Go evaluation matches the lab's Python.
- The core refuses a weights file whose signal names do not match the adapter's list, and runs that engine in rules
  only, logging why.

### 7.7 The `assist` mode

- New value `assist` for `atc.mode` [User]. It takes the place of the base design's reserved `network` mode, which
  remains unavailable [Call].
- In `assist`, a capture starts when either holds: the perceptron's score is above its cut-off in any second (the
  perceptron has no hold of its own, as in the lab), or the rules fire. The rules and the perceptron run at the
  jointly tuned settings frozen for that combined policy, not at their stand-alone settings [Call: only the tested
  combination may act]. For MySQL round 3 that is rules at scale 1.5 and hold 3 with the perceptron cut at 0.7, while
  `rules` and `shadow` keep the stand-alone values (rules scale 1.0, hold 2; shadow cut 0.635). The weights file
  therefore stores two settings: `shadow` (cut) and `assist` (cut, rules scale, rules hold). Which one started it is recorded and exported as
  `atc_incident_info{trigger="model"|"rules"|"both"}`.
- Every guard applies the same way whichever started it. Captures and bursts started by the model count against the
  same cooldown and hourly limits.
- If an engine's weights are missing, do not match, or have `assist_approved` false, that engine runs `shadow` while
  the mode says `assist`, and `atc_mode{mode="shadow"}` plus a log line say so. The mode never silently means something
  else without telling.
- `shadow` and `rules` stay, so a DBA can compare before switching.

### 7.8 Gate before the model may act on an engine

The same shape as round 3, written down before that engine's test data is recorded:

1. Train on the engine's dev set; tune rules on the dev set too.
2. Freeze weights, cut-off and hold, and the tuned rules, at a lab commit. "Tuned rules" means the rules exactly as
   the Go code ships them, including every gate in `detect/gate.go` (signal floors, the plan sign, the disk and
   connection hard limits). The lab replay runs the same gates, checked by golden vectors against the Go code, so
   the baseline the model must beat is the one a user actually gets [User, for every engine].
3. Record a held-out test set: at least 200 injected faults over the engine's fault kinds, with calm periods.
4. Pass when rules plus perceptron, against tuned rules alone, on that test set:
   misses no more; detection sooner on faults both caught, with the 95% interval of the mean difference above 0;
   calm firing seconds per hour no more than the rules plus 5%. Same scoring code as round 3.
5. Then a 24 h live run in the lab at baseline load, no injected faults, in `shadow` mode, judged from the exported
   `atc_policy_action` series: the combined policy may not have opened more calm captures than the rules plus 5%
   [Call: no hidden override is needed in upstream code to run an unapproved model in `assist`].

`assist_approved` is set by a pull request that carries the test report, so approval always ships in a release with
its evidence [Call].

MySQL's round 3 (225 faults) does not count for approval: it tested rules without the gates added after the
2026-12-11 demo [User]. MySQL therefore runs a new round 4: port the shipped gates into the lab replay, re-tune rules
and perceptron together on the existing dev data, freeze, record a new held-out set (about 6.5 h, unattended), score
it, then step 5. Round 3 stays in the repo as history, not as evidence.

If an engine fails, it ships with rules and its shadow score, and the result is reported as it is. The test is not
re-run with changed rules until it passes; any new attempt is a new round on newly recorded data.

### 7.8a Captures the model starts before a type is known

The base design's rule stays: a capture typed `unknown` gets no burst until it is typed. The rolling record is pinned
from the moment the model starts the capture, so the evidence from the earliest seconds is kept either way. The gate
still measures detection from capture start; the lab report also states, per engine, how many model-started captures
were typed within 10 s [Call: no new guard decision; revisit if that share is low].

### 7.9 Incident types and explanations

| Engine | Types (first cut) [Call] |
|---|---|
| PostgreSQL | locks, connections, long transaction (idle in transaction or old snapshot), query plan (sequential scans), disk and temp files, replication |
| MongoDB | locks and tickets, connections, query plan (collection scans), cache pressure, write conflicts, replication |
| Valkey | memory and eviction, blocking command, fork or persistence stall, connections, unknown |

Each type has fixed templates with evidence and confidence, as on MySQL. Suggestions are text only. No query plan is
run automatically on any engine.

### 7.10 Bursts per engine

The burst vmagent scrapes collectors of the engine's own exporter that are already enabled, faster, per type. First
cut [Call]: PostgreSQL exporter's default collectors at 2 s for locks, connections and long transaction;
mongodb_exporter's `diagnosticdata` and `currentopmetrics` at 2 s for locks and tickets; valkey_exporter's default
metrics at 2 s for all types. Collectors that are expensive on a large server (for example mongodb_exporter
`collstats`, `indexstats`, `dbstats`) are never used. All burst names keep the `atc_burst_` prefix.

### 7.11 Dashboards

The three dashboards gain an `engine` variable and show engine-specific evidence panels only for that engine. Signal
panels read `atc_signal_value` by name, so they work unchanged. Incident detail's blocking and waiting tables link to
Query Analytics where the engine has it (PostgreSQL via `pg_stat_statements` or pg_stat_monitor query id, MongoDB via
query hash); for Valkey they show command names.

### 7.12 Deployment shapes in scope

[Call] PostgreSQL: primaries and streaming replicas. MongoDB: `mongod` (standalone, replica set primaries and
secondaries); `mongos` and arbiters are skipped with a logged reason, because `serverStatus` there lacks the lock and
cache sections the signals need. Valkey/Redis: standalone and replicas; a cluster node is treated as its own local
service; Sentinel processes are skipped. The lab tests a single node plus one replica per engine.

## 8. Lab per engine

For each engine, in `incident-capture/lab/`:

- Services: one engine container next to PMM Server and the client, added with `pmm-admin add <engine>` as on MySQL,
  plus three more for recording (as `nvr.sh` does with three MySQL services).
- Load: pgbench (PostgreSQL), YCSB or a small Python driver (MongoDB), `valkey-benchmark` or memtier (Valkey), at a
  rate calibrated as a share of the measured stable rate (base design 17).
- Fault kinds, at least four per engine [Call]:
  - PostgreSQL: row lock storm (`SELECT ... FOR UPDATE` held), connection pile-up, plan change (index dropped then
    restored), long idle-in-transaction, temp-file heavy sorts.
  - MongoDB: document write contention (long transactions on hot documents), connection pile-up, collection scans
    (index dropped then restored), cache pressure (large scans over a cold collection).
  - Valkey: memory fill to `maxmemory` with evictions, a blocking Lua script or large-key command, fork stall
    (`BGSAVE` with a large dataset), connection pile-up.
- Stage-2 style scenarios per engine (3 runs each): capture on fault, nothing on calm, guards hold, kill tests, off is
  off, shadow logs, and for the gate, assist runs.
- `nvr/` becomes engine-neutral: shared training, freezing, replay and scoring; recorders and fault injectors per
  engine.

## 9. Stages and pull requests

Each stage ends with evidence in the lab and stops for the user's go-ahead.

| Stage | Content | Upstream PR |
|---|---|---|
| E0 | Core and adapter split; MySQL as the first adapter; `engine` label | Yes: refactor, MySQL identical (golden vectors, stage-2 scenarios) |
| E1 | `assist` mode; gate fields in the weights file; shipped gates in the lab replay (golden vectors against Go); MySQL round 4 and its 24 h run (7.8) | Yes: `assist`, MySQL approved if it passes |
| E2 | PostgreSQL adapter, rules, explain, burst, dashboards; lab scenarios | Yes |
| E3 | PostgreSQL recordings, perceptron trained, shadow; held-out test; 24 h run | Yes: weights, approved or shadow-only as the result says |
| E4, E5 | MongoDB, as E2 and E3 | Yes |
| E6, E7 | Valkey, as E2 and E3 | Yes |

Starting point [Call]: the MySQL feature is only on the fork. E0 is done on the fork, and "MySQL identical" is
proven against `atc-stage2` at 16d1325. The first upstream series then brings the feature already split: core, MySQL
adapter, dashboards, each as its own PR. No MySQL-only version goes upstream first only to be refactored. Before that
series: a Jira ticket from Percona and the spec in pmm-specs (the user's call who to approach).
The base design's stages 3 to 5 (incident files and commands, self-learning) are independent of this and not
reordered by it.

## 10. Testing

- Go unit tests per adapter against recorded samples, and integration tests against a real engine container
  (`build.sh` gains `postgres up`, `mongo up`, `valkey up` like `mysql up`).
- Golden vectors per engine for features and the perceptron.
- Lab tests as in section 8. Coverage target 80% for new code, as for stage 2.

## 11. Left to the builder

- Go interface names and package layout of the adapter split, as long as the MySQL path stays byte-for-byte equal in
  its outputs.
- Driver choice per engine, preferring drivers already in `go.mod` (pgx or lib/pq, the MongoDB Go driver, a Redis
  client already used by PMM if any).
- Exact queries and section filters, within the limits in 7.4.
- Exact burst collector lists after measuring their cost.

## 12. Known unknowns

- p99 latency on PostgreSQL, MongoDB and Valkey without an expensive source. Candidates: pg_stat_monitor histograms
  where installed, else the change in mean time from `pg_stat_statements`; MongoDB `opLatencies` histograms
  (`serverStatus` with `opLatencies.histograms`); Valkey `latencystats` (Valkey 8 and Redis 7+). If a good p99 is not
  available, the signal becomes mean latency and the engine's model is trained on that.
- Whether 10 minute normals work for Valkey, whose load is often bursty by design.
- Whether every fault kind can be injected safely and repeatably in the lab (MongoDB cache pressure, Valkey fork
  stalls on a laptop disk).
- How many held-out faults per engine the laptop can record in reasonable time (MySQL test3 took about 6.5 h of
  recording).
- Whether PMM reviewers accept `assist` on by choice only, or want an extra feature flag.
