# PMM Incident Capture

This branch (`atc-stage2`) of Percona Monitoring and Management (PMM) adds Incident Capture to pmm-agent. When a MySQL
server has a short incident, such as a lock storm, a connection pile-up or a bad query plan, ordinary monitoring scrapes
every 10 to 60 seconds and the evidence of who blocked whom is often gone before anyone looks. Incident Capture runs
inside pmm-agent, next to the database:

- It samples performance_schema and /proc every second over one read-only connection and compares each signal with its
  own trailing 10-minute median.
- Rules, confirmed for 3 seconds, open a capture: up to 5 minutes of fast metric collection, plus the last 60 seconds of
  samples kept in memory.
- It explains each capture on three Grafana dashboards: type, likely cause, confidence, blocking and waiting statements.
- A single-neuron perceptron scores the same inputs every second in shadow mode. On 225 unseen lab faults, rules plus
  this model detected faults 6.9 s sooner than tuned rules alone, with 5 misses against 8.
- Guards bound its own cost: a 15-minute cooldown, at most 2 bursts an hour, a free-connection check, and CPU and memory
  caps. In the lab the sampler used under 0.5% of one CPU core.

It explains and suggests. It never changes the database.

PostgreSQL services (13 to 17 supported, 17.12 tested) monitored by PMM's postgres_exporter are watched too, with the
same guards and dashboards; see [PostgreSQL](#postgresql).

Demo video (4:53): see the `incident-capture-demo` release of this fork, or build it from `video/`.

## What is in this folder

| Path | What it is |
|---|---|
| `../agent/agents/atc/` | The feature itself, in Go, inside pmm-agent (engine-neutral core: detect, classifier, guards, burst, metrics; MySQL adapter with sampler, my.cnf reader, rules, gates and explain under `engine/mysql/`; PostgreSQL adapter with sampler, DSN checks, rules and explain under `engine/postgresql/`) |
| `../agent/agents/atc/dashboards/` | The three Grafana dashboards and their import script |
| `build.sh` | Builds and tests pmm-agent in a Go container (no local Go needed), downloads the prebuilt one, packages a release |
| `INSTALL.md` | Installing on your own PMM 3.11 client host or pmm-client container |
| `lab/lab.sh` | A local lab on plain Docker: PMM Server 3.11.0, Percona Server 8.4.13, pmm-client with the new pmm-agent, load and fault injection |
| `spike/`, `tests/` | Lab tooling (Python) and its tests |
| `nvr/`, `lab/nvr.sh` | How the models were trained and compared with rules (perceptron and a DQN network ensemble) |
| `results/` | Lab reports: `stage2/REPORT.md` (6 of 6 scenarios pass), `stage2-pg/REPORT.md` (PostgreSQL, 6 of 6 pass) and `NET-VS-RULES.md` (rules vs network vs classifier) |
| `docs/` | Design (`design.md`), multi-engine design (`multi-engine-design.md`), model comparison design, and a guide for DBAs (`dba-guide/README.md`) |
| `video/` | Sources of the demo video (scenes, recorded footage, build scripts) |

## Two ways to try it

- In a self-contained lab on one machine (below): PMM Server, MySQL, load and faults, all in Docker, nothing else
  needed.
- On your own PMM 3.11 setup: replace pmm-agent on a client host, turn capture on, import the dashboards. See
  [INSTALL.md](INSTALL.md). Prebuilt binary and dashboards:
  [pmm-incident-capture-3.11.0-linux-amd64.tar.gz](https://github.com/EvgeniyPatlan/pmm/releases/tag/incident-capture-demo).

## Try it in the lab

### What you need

- Linux on x86_64 with Docker 24 or newer. The build targets linux/amd64.
- git, openssl and python3 on the host.
- About 20 GB of free disk space (the lab checks), 8 or more CPU cores and 16 GB of RAM. PMM Server gets 4 CPUs and
  8 GB, MySQL gets 2 CPUs and 2 GB.
- Port 18443 free on 127.0.0.1. All ports bind to 127.0.0.1 only.
- No containers, volumes or networks of your own named `atc*` or labelled `atc-lab`. The lab creates them and
  `lab/lab.sh down` removes everything labelled `atc-lab`.
- About 50 minutes, most of it waiting. The agent does not trigger in a service's first 30 minutes, except on hard
  limits, so it can learn what normal looks like.

### 1. Build and start (about 15 minutes)

```bash
git clone -b atc-stage2 https://github.com/EvgeniyPatlan/pmm.git
cd pmm/incident-capture

./build.sh build                 # pmm-agent with Incident Capture -> bin/pmm-agent (5 to 10 min the first time)
                                 # or: ./build.sh download   (the prebuilt binary from the release, sha256-checked)
lab/lab.sh client-image          # pmm-client 3.11.0 image with that pmm-agent: atc-client:dev
lab/lab.sh up --atc shadow       # PMM Server, MySQL and the client; capture in shadow mode
lab/lab.sh dashboards            # imports the 3 dashboards into the "Incident Capture" folder
lab/lab.sh status
```

`up` generates random passwords into `incident-capture/.env` (mode 0600, git-ignored). It pulls about 3 GB of images
the first time.

Capture modes, chosen with `--atc`: `off`, `record` (rolling record only, no captures), `rules` (rules start
captures), `shadow` (rules start captures, and the perceptron scores every second next to them without acting), `assist`
(rules or the model start captures; needs an approved model, else runs shadow (rules if the weights are invalid)). To
switch later without touching PMM Server or MySQL: `lab/lab.sh client --atc rules`.

In `assist` a capture starts when the assist rules fire or the model's score is above the assist cut in any second; every
guard applies whichever started it. During the 30 minute warm-up only the hard limits start captures, as in the other
modes. The mode actually running is in `atc_mode`: `assist` with an unapproved model runs as `shadow`, and a model
whose file is invalid or does not match the engine's signals runs as `rules`; the agent log says why. Each incident
carries `atc_incident_info{trigger="rules"|"model"|"both"}`, which says what started its capture.

### 2. Open PMM

```bash
lab/lab.sh login --show          # prints the URL, user admin and the generated password
```

Open https://127.0.0.1:18443 and accept the self-signed certificate. The dashboards are under Dashboards, folder
Incident Capture. The MySQL service is called `lab-mysql`.

### 3. Give it normal traffic, then wait 30 minutes

```bash
lab/lab.sh load 16               # sysbench at 16% of the measured maximum, about 200 tps here
```

The first run creates 10 sysbench tables and measures the maximum rate for 60 s. The load then runs in the background
until `lab/lab.sh load stop`. Leave it for 30 minutes: on Service decision you can watch the signals settle and the
perceptron's score stay low.

### 4. Cause an incident

```bash
lab/lab.sh fault lock 60         # 60 sessions wait on one locked row (a lock storm)
# watch the dashboards for about 3 minutes, then
lab/lab.sh fault none
```

What to look for. These are from the run shown in the video.

| Dashboard | What you should see |
|---|---|
| Service decision | Within a few seconds: "would start a capture" turns red for the rules and for the classifier; the perceptron score jumps towards 1; guards stay off |
| Incident detail | Pick the incident (named like `lab-mysql-<epoch seconds>`): type locks, cause lock contention, confidence likely. Signals at detection: row-lock waits about 60 times normal and running threads about 12 times, against thresholds of 2 and 4. Blocking and waiting statements, each linked to Query Analytics |
| Cost and health | The sampler's own database time (well under 1% of a core), burst scrape duration, guard state |

Other faults: `lab/lab.sh fault conn` (a pile of idle connections) and `lab/lab.sh fault plan` (sessions looping an
unindexed full scan). Wait at least 15 minutes between faults: the cooldown allows a burst at most every 15 minutes and
2 an hour. The capture and its explanation still appear while a guard blocks the burst, with the guard named.

### 5. Unattended demo (optional, about 70 minutes)

```bash
lab/lab.sh demo                  # light load, 5 min warm-up, then lock, plan and conn faults 20 min apart
lab/lab.sh demo-report           # reads PMM and judges what the agent caught
```

Run it after the 30-minute warm-up, or the first fault falls inside it. The log goes to `results/demo/`.

### Run the demo: rules and perceptron, MySQL and PostgreSQL

> Perceptron in shadow mode: it does not trigger captures; assist failed the calm-firing criterion on MySQL (round 4)
> and PostgreSQL PG-2 is pending.

One client watches `lab-mysql` and `lab-pg-1` (and the replica `lab-pg-replica-1`). The shipped rules start every
capture; the perceptron scores each service every second next to them and starts nothing.

```bash
./build.sh build && lab/lab.sh client-image
lab/lab.sh up --atc shadow       # or, on a running lab: lab/lab.sh client --atc shadow
lab/lab.sh pg up                 # PostgreSQL primary and replica, registered with the client
lab/lab.sh dashboards            # adds "Incident Capture — rules and perceptron (shadow)"
lab/lab.sh load 16; lab/lab.sh pg load 10   # then wait out the 30-minute warm-up
DEMO_WARM_S=60 DEMO_FAULT_S=120 DEMO_SPACING_S=300 DEMO_TAIL_S=120 lab/lab.sh demo lock pg:lock
lab/lab.sh demo-report           # one section per fault; PostgreSQL windows read only PostgreSQL services
```

`lab/lab.sh client --atc shadow` replaces the client and its two volumes and registers MySQL only; run
`lab/lab.sh pg up` after it to register PostgreSQL again. Fault words: `lock`, `plan`, `conn` for MySQL;
`pg:lock`, `pg:conn`, `pg:plan`, `pg:idle_xact`, `pg:temp`, `pg:replica` for PostgreSQL (these end on their own after 60
to 480 s, whatever `DEMO_FAULT_S` says). MySQL load runs only when the order has a MySQL fault, pgbench load
(`DEMO_PG_LOAD`, default 10 percent) only when it has a PostgreSQL one; both stop at the end and on Ctrl-C. The burst
limits are per service, so a MySQL fault and a PostgreSQL fault may be closer together than 15 minutes.

On the dashboard, per engine: the perceptron score with the shadow cut of the model the agent embeds as a red line
(MySQL round 4: 0.675, PostgreSQL PG-2: 0.9655), a timeline of the rules firing, the burst they start, the open incident
and the seconds the score is over its cut, the bursts and starts in the time range, and the incidents with their
`trigger` (always `rules` in shadow mode).

In the lab run on 2026-12-28 (`lock pg:lock`, the timings above) the rules caught both faults (a locks incident on
`lab-mysql` at +0 s and on `lab-pg-1` at +5 s, each with a burst). The MySQL score went from about 0.3 to 1 for the
whole lock storm and also crossed its cut on three calm seconds before it. The PostgreSQL PG-1 score did not rise
during `pg:lock`; it crossed 0.95 only when the load stopped, and the replica's score swings between 0.1 and 0.7 with no
fault (PG-1 weights; PG-2 has the same weights and a cut of 0.9655).

A second run the same day with PG-2 (`pg:plan pg:temp pg:lock`, 6 minutes apart): the rules caught all three (query
plan at +6 s, disk / temp_files at +10 s, locks at +4 s; the 15-minute cooldown blocked the bursts of the last two). The
PG-2 score rose to 0.9 (average 0.68) during `pg:plan`, stayed at its calm level (0.1-0.56) during `pg:temp` and
`pg:lock`, never crossed 0.9655 during a fault or on a calm second, and crossed it for about 9 s once the load stopped.

`DEMO_MAX_LOAD=12` makes the demo wait before its load and each fault until the host's 5-minute load average is below
12, for a host shared with other jobs.

### 6. Clean up

```bash
lab/lab.sh load stop; lab/lab.sh fault none
lab/lab.sh down                  # removes every container, volume and network labelled atc-lab
```

## PostgreSQL

PostgreSQL services that PMM monitors with postgres_exporter (13 to 17 supported; the lab tested 17.12) are watched
like MySQL ones: one sampler connection, a trailing 10-minute median per signal, rules, guards, a burst and an
explanation. `rules`, `shadow` and `assist` are implemented. The PostgreSQL rule values are untuned placeholders. The
agent runs the configured mode: `rules` stays `rules`, `shadow` scores the PG-2 model every second next to the rules
without acting, and `assist` falls back to `shadow` because the model is not approved (`assist_approved` is false).

The model file is `agent/agents/atc/engine/postgresql/classifier_postgresql_pg2.json` (version `pg2-69a5780`), trained
and tuned on the three `pg-dev` recordings only. Round PG-1 failed on dev (no operating point matched the firing band;
[results/nvr/PG1.md](results/nvr/PG1.md)). Round PG-2 re-tuned on the same recordings with a wider cut grid and is frozen
in `results/nvr/freeze-pg2.json`: shadow cut 0.9655, assist scale 1.0, hold 2, cut 0.995, confirm 10, against a firing
budget of 7.32 s per calm hour. Its held-out test (`pg-test1`) passed the pre-registered rule, with a modest gain
(median delay 13 s against 15 s) and identical misses and calm firing; see [results/nvr/PG2.md](results/nvr/PG2.md). The
24 h shadow run still decides assist approval. For comparison, MySQL's round 4 failed its criterion 3 (calm firing 16.8 s per hour
against 4.2 for the rules; [results/nvr/ROUND4.md](results/nvr/ROUND4.md)), so MySQL also stays `shadow`.

The PG-2 assist point carries a risk. It sits on the edge of the firing band, because the perceptron alone fired 0 calm
seconds per hour on dev at cut 0.995 (`results/nvr/round_pg2/tuning.json`), so criterion 3 of `pg-test1` depended on that
holding on new data; it held (1.4 against 1.4 s per calm hour).

Re-running the PostgreSQL rounds, from `incident-capture/` (the lab uses three PostgreSQL services and `pgbench`):

```bash
NVR_ENGINE=postgresql lab/nvr.sh up pg-dev          # start the dev lab
NVR_ENGINE=postgresql lab/nvr.sh max                # measure the maximum load
NVR_ENGINE=postgresql lab/nvr.sh record pg-dev 4    # hours
NVR_ENGINE=postgresql lab/nvr.sh tool python -m nvr.round_pg2 freeze --lab-commit <sha>   # tunes on dev, writes freeze-pg2.json
NVR_ENGINE=postgresql lab/nvr.sh up pg-test1        # test set; needs freeze-pg2.json
NVR_ENGINE=postgresql lab/nvr.sh max
NVR_ENGINE=postgresql lab/nvr.sh record pg-test1 6.5
NVR_ENGINE=postgresql lab/nvr.sh tool python -m nvr.round_pg2 score   # judges the sealed test set once
```

`pgbench` runs open loop (a fixed schedule), so its latency includes time spent queued behind a stalled server. The
ground truth for PostgreSQL slowness is therefore the pgbench latency minus the schedule lag (ruling S12), which marks the
database being slow and not the client draining its own queue. Do not change `nvr/*.py` between the PG-2 freeze and
the test score (ruling S14): the freeze hashes that code.

Requirements, which [INSTALL.md](INSTALL.md) repeats with the log messages:

- The exporter's DSN points at a local server (loopback or a Unix socket) and contains `sslmode=disable`; a DSN without
  `sslmode` is refused too. Anything else, such
  as a TLS parameter, a remote host, a host list, `hostaddr` or `service`, `PGHOSTADDR` in the agent's environment, or
  control characters in the credentials, makes Incident Capture refuse the service. The reason is logged once per
  credential change; the DSN is never logged.
- The sampler session is read-only (`statement_timeout` 200 ms, `lock_timeout` 100 ms, `application_name` `pmm-atc`).
  No new grants: `pg_monitor`, which PMM already requires, is enough.
- Add the service to PMM with a dedicated monitoring user, as PMM's own setup docs create (for example `pmm`). Sessions
  and statements of that user are not counted, so an application that connects as the same user is invisible to
  Incident Capture.
- `pg_stat_statements` in `shared_preload_libraries`, with the extension created in the database the DSN names, gives
  statement evidence. Without it everything else works and `query_mean_ms` stays empty; the agent log warns once
  with the reason.
- `compute_query_id` on (or `auto` with `pg_stat_statements`) gives wait events a query id. PostgreSQL 13 has none.

The 11 signals: `active`, `connections`, `lock_waiters`, `idle_in_xact`, `oldest_xact_age_s`, `xact_per_s`,
`blks_read_per_s`, `tup_returned_per_s`, `temp_files_per_s`, `deadlocks_conflicts_per_s` and `query_mean_ms`. Incident
types are locks, connections, disk, query plan, replication, memory, long transaction (a session idle in transaction
with the oldest transaction at least 300 s old, a hard limit) and unknown. Replication lag over 60 s beyond
`recovery_min_apply_delay`, or a stopped WAL receiver on a standby that has a `primary_conninfo`, held for 10 s is also
a hard limit; a standby that recovers from the archive only has no receiver to stop. `lock_waiters` is floored at 6: a ratio against a normal below
6 waiters is measured as if the normal were 6, so 14 or more waiters on a quiet normal fire. Causes include `long_transaction` and
`temp_files`. PostgreSQL has no latency percentiles, so the p50 and p99 panels are empty for it.

A burst scrapes collectors of the exporter chosen by incident type: `postgres`, `exporter` and `custom_query.hr` for
locks, connections, long transaction and unknown; `postgres` and `custom_query.mr` for query plan; `postgres` alone for
disk, replication and memory; they were measured on postgres_exporter 0.15.0 from pmm-client 3.11.0.

On the dashboards, the `engine` variable selects MySQL or PostgreSQL, and Incident detail has a PostgreSQL row.

PostgreSQL in the lab:

```bash
lab/lab.sh pg up                 # primary atc-pg and a streaming replica, registered in PMM as lab-pg-1 and lab-pg-replica-1
lab/lab.sh pg max                # measure the pgbench maximum
lab/lab.sh pg load 16            # pgbench at 16% of it; lab/lab.sh pg load stop
lab/lab.sh pg fault lock         # also: conn, plan, idle_xact, temp, replica; then fault none
lab/lab.sh pg down
lab/stage2-run.sh --engine postgresql   # the end-to-end scenarios, results/stage2-pg/
```

## Tests

```bash
lab/lab.sh unit pytest -q tests  # lab tooling and model code (about 800 tests, 4 min)
./build.sh mysql up              # Percona Server 8.4 for the Go tests on 127.0.0.1:33306
./build.sh vmagent               # vmagent from the pmm-client image, used by burst tests
./build.sh test                  # go test -race on ./agent/agents/atc/...
./build.sh mysql down
./build.sh postgres up [--replica]  # PostgreSQL 17 on 127.0.0.1:35432 (replica on 35433) for the PostgreSQL Go tests
./build.sh postgres down
```

`build.sh test` passes the PostgreSQL connection strings to the tests as `ATC_TEST_PG_DSN` and, with `--replica`,
`ATC_TEST_PG_REPLICA_DSN`; without a running server the integration tests are skipped.

The lab's own end-to-end scenarios (`lab/stage2-run.sh`, about 3 hours) produced `results/stage2/REPORT.md`. The
PostgreSQL run (`lab/stage2-run.sh --engine postgresql`) produced `results/stage2-pg/REPORT.md`: all six scenarios pass
3 out of 3, and each of the six injected PostgreSQL faults (locks, connections, plan, long transaction, temp files,
replica lag) opened an incident of the expected type: in 1 to 8 s for the first three and 12 s for temp files; in
about 313 s and 75 s for the long transaction and replica lag, which wait for their 300 s and 60 s limits.

## How it decides

Every second, per service (MySQL; PostgreSQL has its own signals and rules, above):

1. Sample: threads running and connected, row-lock waits, query latency p99, statement counters, disk latency and
   others, over one connection (connect timeout 2 s, read and write 1 s). It reuses the credentials of the
   mysqld_exporter that pmm-agent already runs, and refuses non-loopback hosts and TLS settings.
2. Normal: each signal's trailing 10-minute median, recomputed every 10 s. Ratio = (value + 1) / (normal + 1).
3. Rules: a sign on the ratios (for example running threads above 4 times normal), held for 3 s. Hard limits on disk
   and connections fire even during warm-up.
4. Perceptron (shadow): 15 inputs (11 clipped log-ratios, 2 shares of recent time above 2 times normal, capture open,
   time since last change), one sigmoid, cut-off 0.635. Weights: `../agent/agents/atc/detect/classifier_round3.json`.
   Exported as `atc_risk`.
5. Guards, then a burst: a second vmagent scrapes the exporters PMM already runs, faster, for up to 5 minutes.
6. Explain: type, cause and confidence from a fixed template, exported as `atc_*` metrics that the dashboards read.

Why a perceptron and not a bigger network: the lab trained an ensemble of 7 small DQN networks as well. It was faster
than rules too, but no better than the perceptron, and the rule written down before the test said to ship the simpler
model in that case. Details in `results/NET-VS-RULES.md` and `docs/dba-guide/README.md`.

## How it differs from server-side anomaly detection

The common approach finds anomalies afterwards, in metrics already stored on the server: PromQL rules with z-scores and
seasonal baselines ([an example guide](https://www.ajayk.sh/blog/prometheus-anomaly-detection-alerts-guide/)), or
VictoriaMetrics [vmanomaly](https://docs.victoriametrics.com/anomaly-detection/), a separate service that queries
stored metrics and writes back an anomaly score. Incident Capture works at the edge, while the incident is happening.

| | PromQL anomaly rules | vmanomaly | Incident Capture |
|---|---|---|---|
| Where it runs | Recording and alert rules on the server | Separate service that reads from and writes to VictoriaMetrics | Inside pmm-agent, next to MySQL |
| Data it sees | Stored series, typically a 5 min rate against a 1-week baseline | Stored series at the query step, typically 1 min | Live samples every 1 s from performance_schema and /proc |
| Baseline | 1-week mean and deviation, week-over-week seasonality, median and MAD | Online z-score and MAD, rolling quantile, seasonal envelope, Prophet and more | Trailing 10-minute median per signal |
| Time to fire | Typically 15 to 20 min (rate window plus `for: 10m` or `15m`) | Next inference, typically within 1 min, plus the alert's own delay | 3 s of confirmation; lab lock storms were caught 0.3 to 4.3 s after they began |
| Output | An alert | An anomaly score (above 1 is anomalous), alerted on by vmalert | A capture: up to 5 min of fast scrapes, the previous 60 s of samples, blocking and waiting statements, type, cause and confidence |
| Warm-up | About a day for adaptive bands; 3 weeks of history for week-over-week rules | 16 samples for most online models | 30 minutes |
| License | Open source | VictoriaMetrics Enterprise (license key) | Open source, inside pmm-agent |

The trade-off: the short baseline ignores daily and weekly cycles. Incident Capture is built for short, sharp incidents
such as lock storms, connection pile-ups and plan flips, not for slow drift like "traffic is lower than last
Tuesday", where seasonal models do better. The two fit together: a seasonal model on the server for trends, Incident
Capture on the host for incidents that last seconds and leave little trace.

The comparison figures for the other two tools come from the pages linked above, as read in December 2026.

## Troubleshooting

- `only N GiB free`: free disk space where Docker keeps its data, or set `MIN_FREE_GB` lower at your own risk.
- `a network named atc exists but is not ours`: another project uses that name; remove or rename it.
- No incident after a fault: check the client has been up for 30 minutes (`docker ps` shows its age), the load is
  running (`docker ps --filter name=atc-load`), and 15 minutes have passed since the previous burst.
- `lab/lab.sh up` says a container name is in use: the lab is already there. Start it with
  `docker start atc-net atc-mysql atc-server atc-client`, or remove it with `lab/lab.sh down` and run `up` again.

## License

pmm-agent code is under the repository's license. Parts of `agent/agents/atc` are ports of obs-agent (MIT); see
`../agent/agents/atc/NOTICE-atc.md`. `nvr/vendor/` is MIT, see its LICENSE.
