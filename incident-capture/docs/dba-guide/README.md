# Incident Capture: a DBA's guide

How to read the three Incident Capture dashboards in PMM and what to do for each kind of incident.
The screenshots are from the lab demo on 2026-12-11, 16:15-18:01 UTC: PMM 3.11.0 with the `atc-stage2` agent build, light sysbench load, and a lock storm, a full-scan storm and a connection flood injected 30 minutes apart. Times are UTC.

## What the agent does, in one paragraph

pmm-agent samples MySQL once per second: global status, active sessions, lock waits and per-statement time from `performance_schema`.
It compares each signal with that server's own normal level. When a rule fires, it opens an incident and gives it:
- a type (locks, connections, query plan, disk, replication, memory or unknown);
- a cause and a confidence (clear, likely or unclear);
- the evidence, which is the blocking statement, the waiting statements, the top statements and the signals at detection.

If its limits allow, it also starts a burst: up to 5 minutes of extra, high-resolution MySQL metrics, so that PMM has detail for the minutes that matter.
All of this lands in PMM next to the normal metrics. The agent never changes anything in MySQL. Acting is your job, and this guide is about that.

## What it adds to standard PMM

Standard PMM shows how much: how many lock waits, connections and rows read, and which queries were busiest in each minute. When something breaks, you still have to work out who, what and why yourself, usually after the moment has passed. Incident Capture does that work at the moment the problem happens and saves the answer. Table 1 compares the two.

Table 1. Standard PMM and Incident Capture compared

| Need | Standard PMM | With Incident Capture |
|---|---|---|
| Noticing that something happened | Only the alert rules you have set up yourself, each with a fixed threshold. | Compares each server with its own normal level, every second, with no tuning. In two lab demos it caught each of the six injected faults within 1-10 s. |
| Kind of problem | You read a dozen graphs and decide. | Each incident gets a type (locks, connections, query plan, disk, replication, memory), a cause and a confidence. |
| Who blocked whom | InnoDB row-lock wait counts and time, but not which statement held the lock or which ones waited. Once the transaction ends, that information is gone from MySQL. | The blocking statement and the waiting statements, saved while the incident is happening. |
| Queries involved | QAN shows the busiest queries per minute, for all traffic. | The top statements during this incident, by time, each linked to its QAN page. |
| Severity, second by second | Metrics every 5, 10 or 60 s. MySQL 8 has no 5 s p99 latency in PMM. | 1 s sampling inside the agent. A burst adds up to 5 minutes of high-resolution MySQL metrics for the minutes that matter. |
| Next step | Up to you. | A playbook for each type (below), and a one-line suggestion on the dashboard. |
| Cost of monitoring | Not shown. | The Cost and Health dashboard shows the agent's own database time, free connections and bursts. Every incident whose burst was skipped shows why (cooldown, rate limit, no free connections). |

#### What stays the same

PMM's normal 5/10/60 s collection is never slowed or changed, and no existing graph or alert is touched. The agent only reads from MySQL. It needs no extra grants and never changes anything in MySQL. Query text is sent to PMM only in normalized form, with no literal values, session ids, users or hosts.

#### How sure we are

The points above come from the design and from the lab, where faults were injected. Two things are not proven yet:
- the false-alarm rate on a real workload (see "Known limitations");
- the planned blind test, in which DBAs judge 12 injected faults from standard PMM and then from PMM with this tool. It passes if they find the cause in at least 3 more cases with the tool and get none wrong that they had right before.

Until that test has run, treat the tool as a first pointer, not a verdict.

## The agent and how it is built

Incident Capture is a component inside pmm-agent, the PMM client that already runs on each database host. There is nothing new to install. It ships in the same binary, is off by default, and is turned on with `atc.mode` in `pmm-agent.yaml`. For each local MySQL service it runs one small set of workers, shown in Figure 1.

![Figure 1. Incident Capture inside pmm-agent, one set of workers per MySQL service](img/00-architecture.png)

The sampler feeds the record and the rules. An incident is always recorded. The guards decide only whether it also gets a burst. Table 2 lists what each part does.

Table 2. Parts of the agent

| Part | What it does |
|---|---|
| Sampler | One MySQL connection per service, with the credentials PMM's exporter already uses. Each query has a 200 ms time limit and a row limit; a late sample is skipped, never queued. It slows itself to 10 s for 5 minutes if it gets expensive. |
| Rolling record | The last 60 s of samples in memory, at most 16 MB per service. Used to explain an incident; never sent anywhere. |
| Normals and rules | Learn each signal's normal level and fire when a sign and a confirmation both hold (see "Self-learning"). |
| Shadow classifier | A small trained model scoring the same inputs. In this build it only logs its score (see "The perceptron"). |
| Incident and explanation | Fixed templates give each incident a type, cause and confidence, with the blocking, waiting and top statements as evidence. |
| Guards | Fixed limits that nothing learned can change: 5-minute bursts, 15-minute cooldown, 2 bursts per service per hour, 1 per host at a time, at least 4 free connections for the PMM user, and caps on CPU, memory and added database time. |
| Burst vmagent | A second vmagent, from the binary pmm-client already ships, on loopback only. During a burst it scrapes PMM's existing mysqld_exporter collectors every 2-10 s and writes them to PMM under `atc_burst_` names, so PMM's own series and panels are untouched. It also carries the `atc_*` metrics. |

#### How it is built

It is Go code in one new package, `agent/agents/atc`, in a fork of PMM 3.11, started by pmm-agent's supervisor. It finds services from the scrape configuration pmm-agent already holds and never calls PMM's inventory or settings APIs. The rules and the classifier are ports of the lab's Python code, checked against its outputs. Tests run against a real MySQL server as well as in isolation.

#### Off switches

Set `atc.mode: off` and restart pmm-agent, or create a file named `disable` in the agent's data directory. Either way, all activity stops within 2 s. A panic in this code is caught and disables the feature until restart, without stopping pmm-agent.

## What data it collects

Figure 2 shows how data moves from MySQL through the agent to PMM.

![Figure 2. How data moves from MySQL through the agent to PMM](img/12-dataflow.png)

The agent reads a small, fixed set of MySQL and host counters, keeps the detail on the host, and sends PMM only summaries without personal data. It never reads `SQL_TEXT` or query literals, only digests and their normalized text. Table 3 lists every read.

Table 3. What the agent reads

| How often | What it reads | Source | Limit |
|---|---|---|---|
| 1 s | About 20 counters: running and connected threads, questions, row-lock waits and time, buffer-pool waits and reads, rows read, aborted connections | `performance_schema.global_status` | named rows only |
| 1 s | Active sessions: id, user, host, command, state, time, statement digest | `performance_schema` | 200 rows |
| 1 s, only during lock waits | Who blocks whom | `performance_schema.data_lock_waits` | 100 rows |
| 5 s, only during lock waits | The blocker's recent statements and its transaction's age | statement history, `information_schema.innodb_trx` | 10 blockers |
| 5 s | Statement latency histogram, giving p50 and p99 over the last 15 s | `events_statements_histogram_global` | about 450 rows |
| 5 s | Top 50 statement digests by time, as deltas; PMM's own queries and `BEGIN`, `SET`, `SHOW` are left out | `events_statements_summary_by_digest` | 50 rows |
| 5 s | Host CPU, disk busy time, free memory, swap | `/proc` | Linux only |
| 10 s | Replication lag and state | replica status | 1 query |

Table 4 shows where each piece goes.

Table 4. What stays on the host and what goes to PMM

| Data | Stays on the host | Sent to PMM |
|---|---|---|
| Raw samples | Last 60 s in memory | No |
| Session ids, users, client hosts | In memory only | Never |
| Signals as ratios to normal | No | Yes, as `atc_*` metrics |
| Incident type, cause, confidence, start and end | No | Yes |
| Evidence statements | No | Digest plus normalized text, cut at 200 characters; text with any quote is sent empty |
| Burst data | No | Up to 5 minutes of PMM's existing exporter collectors, faster, as `atc_burst_*` |
| The agent's own cost | No | Database time, connections, bursts and guards |

Incident evidence is kept in PMM while the incident is open and for 10 minutes after, for at most 4 ended incidents per service and 16 per host (no more than 528 series). Incident timestamps are dropped 24 h after the incident ends.

## Self-learning

Today the agent learns one thing on each server: what normal looks like. A trained model runs beside the rules but only watches. A self-learning network that decides when to collect more is designed, and will only be allowed to act after it beats the rules in a fair test.

### Each server's normal

For each of 11 signals the agent keeps a trailing 10-minute median, recomputed every 10 s. Every rule compares the current value with that normal as a ratio, (value + 1) / (normal + 1), so the same rules fit a quiet server and a busy one without tuning. The 11 signals are running and connected threads, current and total row-lock waits, row-lock time, questions, buffer-pool reads, rows read, full scans, aborted connects and p99 latency.

A rule fires when a sign (such as running threads above max(2 × CPUs, 4 × normal), or row-lock waits averaging more than 1 session) and a confirmation both hold for 3 s. Hard limits, such as disk busy time, do not depend on the normal. A new service gets no ratio-based incident in its first 30 minutes, while its normal settles.

The design goes further, with a normal for the same hour of day over 7 days and with samples inside incidents excluded from it. The current build does not do this yet, so a slow drift over more than 10 minutes becomes the new normal.

## The perceptron

Two small perceptrons decide every second whether a capture should start now. This build ships the simpler one, a single-neuron classifier, and runs it in shadow. In the lab on 225 injected database faults, rules plus the classifier detected faults 6.9 s sooner on average than tuned rules alone, with fewer misses. The larger multilayer network was also faster than the rules but no better than the classifier, so it stays in the lab. Table 5 compares the two.

Table 5. The two perceptrons

| | Classifier | Network |
|---|---|---|
| Kind | Single-layer perceptron: one neuron with a sigmoid (logistic regression) | Multilayer perceptron, 15 → 64 → 32 → 2 with ReLU, trained as a deep Q-network |
| How many | 1 | 7, trained from different random seeds, voting by averaging their outputs |
| Output | Probability that an incident starts within 30 s | Value of "wait" against value of "burst" |
| Fires when | Score above 0.635 | Value of burst minus value of wait is above a tuned bias |
| Size and speed | 16 numbers, microseconds | About 90 KB of weights, about 11 µs per decision in Go |
| Where it runs | Inside pmm-agent, shadow mode only | Lab only (Python); not in pmm-agent |

### The 15 inputs

Both models get the same 15 numbers each second, all computed by the sampler on the host. None contains query text, session ids, users or hosts.
- 11 signal ratios, each as value against the server's own normal: running and connected threads, current and total row-lock waits, row-lock time, questions, buffer-pool reads, rows read, full scans, aborted connects, p99 latency. The classifier takes their logarithm, clipped to ±5, so 10× normal counts as 2.3 and a wild outlier cannot dominate.
- 2 history inputs - the share of the last 60 s and of the last 300 s in which any signal was above 2× normal.
- 2 state inputs - whether a capture is open, and the time since the last change, capped at 600 s and scaled to 0-1.

### How the classifier decides

The classifier adds up each input times its learned weight, plus a bias, and squashes the sum into a probability: score = 1 / (1 + e^−z), where z = bias + Σ weight × input. If the score is above 0.635, it would start a capture. Figure 3 draws this, and Table 6 lists the weights.

![Figure 3. The classifier: 15 inputs, one neuron, a sigmoid and a cut-off](img/10-classifier-perceptron.png)

Table 6. Classifier weights

| Input | Weight | Meaning |
|---|---|---|
| Running threads | +1.08 | The strongest single sign of trouble |
| Current row-lock waits | +0.85 | Sessions waiting on locks right now |
| Share of last 300 s above 2× normal | +0.50 | Trouble that has been building for minutes |
| p99 latency | +0.32 | Users feel it |
| Row-lock time | +0.19 | |
| Share of last 60 s above 2× normal | +0.14 | |
| Total row-lock waits | +0.14 | |
| Connected threads | +0.13 | How connection floods reach it |
| Full scans | +0.10 | |
| Rows read | −0.06 | Slightly against: heavy but normal reading |
| Buffer-pool reads, questions | about 0 | |
| Aborted connects, capture open, time since change | 0 | Learned to ignore |
| Bias | −0.90 | |

Three worked examples follow.
- All signals normal - every ratio is 1, so every log is 0; z = −0.90 and the score is 0.29. No capture.
- Running threads at 8× normal, everything else normal - z = −0.90 + 1.08 × ln 8 = 1.33; the score is 0.79. It fires.
- Current row-lock waits at 10× normal alone - z = −0.90 + 0.85 × ln 10 = 1.05; the score is 0.74. It fires.

### How it was trained

Both models were trained only on lab recordings: three MySQL containers under sysbench load, with lock storms, connection floods, CPU hogs, bad queries and load spikes injected at random. An incident label is set afterwards, from client-side latency and errors well above their own normal. The models never see the label as an input. Figure 4 shows the lab network.

![Figure 4. The lab network: 15 inputs, two hidden layers, two outputs, seven copies voting](img/11-lab-network.png)

- Classifier - logistic regression predicting "an incident starts within 30 s". Its cut-off, 0.635, was tuned on the development recordings to fire no more in calm periods than the rules.
- Network - reinforcement learning by replaying the same recordings, one decision a second, with a reward that matches how it is scored: +1 when an incident first gets detail, plus a bonus for being early; −1 for an incident that ends without detail; −0.04 for every second of capture; −0.2 for every capture started. Half of its early exploration copies the classifier's target, as a teacher. It uses the standard deep Q-network parts: experience replay, a target network and a Huber loss. The network code is written from scratch in NumPy, with no ML framework and no pretrained model.
- Freeze - all weights, cut-offs and thresholds were frozen, with hashes, before the test recordings were opened.

### How it is configured

There is one setting, `atc.mode` in `pmm-agent.yaml`. Table 7 lists its values.

Table 7. Modes and what the classifier does in each

| Mode | What the classifier does |
|---|---|
| `off` | Nothing runs |
| `record` | Nothing; only the rolling record runs |
| `rules` | Not used; only the rules start captures |
| `shadow` | Scores every second; the score appears on Service Decision. The rules still decide |
| `network` | Refused by this build: it is planned for a later stage |

The weights are built into the binary and cannot be changed on a running agent. The version shows as `atc_model_info` on the Mode and model panel, currently `round3-cba454d`. There is no per-server tuning knob. The guards cap whatever any model decides, and learning can never change them.

### What the lab showed on databases

The lab compared the policies on 225 injected faults that no model had seen in training, offline on identical recordings, at the same false-alarm budget. Table 8 has the results.

Table 8. Policies compared on 225 unseen lab faults

| Policy | Misses of 225 | Median delay | Faster than rules (mean, 95% interval) |
|---|---|---|---|
| Tuned rules | 8 | 13.0 s | baseline |
| Rules + network (normals keep learning) | 7 | 8.5 s | 4.3 s (2.6-5.9 s) |
| Rules + classifier (shipped) | 5 | 6.0 s | 6.9 s (5.3-8.8 s) |
| Classifier alone | 3 | 5.0 s | 6.8 s (4.7-8.9 s) |
| Network alone, normals keep learning | 28 | 4.0 s | not faster |
| Network alone, normals frozen | 169 | 34.5 s | slower |

The rule fixed before the test said: if the simple classifier does as well as the network, ship the classifier. It did, so pmm-agent carries the classifier and the network stays in the lab. Two more lessons came out of it. The network alone missed far more than with the rules beside it, and with frozen normals it almost stopped working, so a per-server normal is what makes any of this work. These are lab numbers: 3 database containers on one laptop, 5 fault kinds, replayed offline. Source: `incident-capture/results/NET-VS-RULES.md`.

### Planned self-learning on each server

The plan is to let each installation keep improving, inside fixed limits:
- three learning speeds - what is normal (always on, in this build), what detail costs on this server (measured from bursts), and the decisions themselves (by retraining a copy);
- retraining - a separate low-priority process (`nice 19`, idle I/O), nightly or on drift, at most 10 CPU minutes a day, skipped when the host is busy. It learns from this server's own recordings (15 numbers a second, kept 14 days, owner-only), real local incidents and the lab's fault library;
- acceptance - a new version replaces the current one only if it catches at least as many lab faults at least as early, replays local recordings with no more false bursts or cost, and then runs 24 h in shadow. The last three versions are kept, and the previous one returns automatically if misses or false alarms get worse;
- before it may act - in shadow first, then compared again with the rules and the classifier on faults it never trained on. If it is not clearly better, the classifier or the rules stay in charge.

## Where to find it

In PMM, open All dashboards → Incident Capture. Table 9 lists the three dashboards.

Table 9. The three dashboards

| Dashboard | What it covers |
|---|---|
| Incident Detail | What happened, why, and what to do. Start here. |
| Service Decision | Why the agent decided that this was (or was not) an incident. |
| Cost and Health | Whether the agent itself is healthy, and what it costs the server. |

## The 5-step routine

Figure 5 shows the path from an incident to an action.

![Figure 5. Triage: from an incident to an action](img/14-dba-triage.png)

1. Open Incident Detail and set the time range to cover the problem.
2. Read the Incidents table. Each row is one incident: type, cause, confidence, start and end. Several rows close together can be one event that changed type. For example, a connection pile-up turns into a lock storm.
3. Pick the incident in the Incident drop-down at the top. The evidence tables below it then show only that incident.
4. Read the evidence, top to bottom: blocking statement, waiting statements, top statements, signals at detection.
5. Act by type, using the playbooks below. The Suggestions by cause table at the bottom of the dashboard has the one-line version.

An incident can change type while it is open. One that opens as `unknown` keeps its id when the signals later make the type clear, and gets its burst then. Figure 6 shows this life cycle.

![Figure 6. An incident's life: open, typed, burst, end](img/13-incident-lifecycle.png)

How much to trust the incident depends on its confidence:
- `clear` - the evidence matches the type strongly.
- `likely` - good enough to act on, but confirm it first.
- `unclear` or type `unknown` - something moved far from normal, but the agent could not tell what. Look at the top statements and the signals at detection before you act. It may be a harmless change in load (see "Known limitations").

## Incident Detail, panel by panel

Figure 7 shows Incident Detail during the lock storm, and Table 10 explains each panel.

![Figure 7. Incident Detail during the lock storm](img/01-incident-detail-locks.png)

Table 10. Incident Detail panels

| Panel | What it shows | How to use it |
|---|---|---|
| Incidents | One row per incident: cause, confidence, id, service, type, start, end | Find your incident and check whether it is still open (no end time). |
| Blocking statement | For a lock incident, the blocker's statement and how long its transaction has been open | If the blocker is running nothing, this shows the last write in its open transaction, or `idle in transaction`: the application started a transaction and is not finishing it. See the locks playbook. |
| Waiting statements | Statements stuck behind the blocker, with their longest wait | Tells you which part of the application is suffering. |
| Top statements | Statements with the most time in the minute before detection | The digest is a link. Click it to open the statement in Query Analytics (QAN) with its examples and EXPLAIN. |
| Signals at detection | Each signal as a ratio to normal (1 = normal), beside the rule threshold, when the incident opened | Shows what was abnormal. Here only p99 was up (4.2×): this incident opened as `unknown` 108 s before the lock storm and was typed `locks` when the storm began. The storm itself shows in Blocked sessions and on Service Decision. |
| Open incidents by type | When each type was open (red = open) | Shows overlap and the order of events. |
| Blocked sessions | Sessions waiting on a lock, per second | Shows how big the lock storm was and when it ended. Here about 95 sessions for 3 minutes. |
| Running threads: PMM beside burst | Threads_running from PMM's normal scrape (green) and from the burst (yellow, every 1-2 s) | The burst shows the spikes PMM's normal interval smooths away. |
| Statement latency | p50 and p99 statement latency | Shows how much the users felt it. Empty in these screenshots because of a bug fixed after the demo (see "Known limitations"). |
| Top incident digests by statement time | Bar per statement, over the dashboard range | A quick view of where the time went. |
| Suggestions by cause | A fixed one-line hint per cause | The short version of the playbooks below. |

## Playbooks

### Locks (`lock_contention`)

What it looks like: row-lock waits and blocked sessions far above normal, and the waiting statements table filled.
In the lab, 96 sessions ran `SELECT v FROM atc_lock WHERE id = ? FOR UPDATE` behind one session that held the row. The agent typed it `locks` / `lock_contention` / `clear` 10 s after the storm began, and the burst started then.

1. Find the blocker on the server:
   ```sql
   SELECT waiting_pid, waiting_query, blocking_pid, blocking_query,
          wait_age, sql_kill_blocking_connection
   FROM sys.innodb_lock_waits ORDER BY wait_age DESC;
   ```
   If `blocking_query` is NULL, the blocker is idle in a transaction. The dashboard's Blocking statement panel then shows its last write, or `idle in transaction`, and how long the transaction has been open.
2. See who it is and how old its transaction is:
   ```sql
   SELECT t.trx_mysql_thread_id AS id, p.user, p.host, p.db, p.command, p.time,
          TIMESTAMPDIFF(SECOND, t.trx_started, NOW()) AS trx_age_s, t.trx_rows_locked
   FROM information_schema.innodb_trx t
   JOIN information_schema.processlist p ON p.id = t.trx_mysql_thread_id
   ORDER BY t.trx_started;
   ```
3. If the blocker is clearly stuck (idle, transaction minutes old, many waiters), `KILL <id>;` ends the session and rolls its transaction back. Tell its owner first if you can, because killing it loses that transaction's work.
4. To prevent it, find the code path that opens a transaction and then waits for something else (user input, a remote call). Keep transactions short. A lower `innodb_lock_wait_timeout` for the affected application makes waiters fail fast instead of piling up.

### Query plan (`plan_regression`)

Figure 8 shows Incident Detail during the full-scan storm.

![Figure 8. Incident Detail during the full-scan storm](img/02-incident-detail-plan.png)

What it looks like: rows read per query far above normal while the number of queries stays the same, with more full table scans and higher p99.
In the lab, rows read increased to 58 times normal, full scans to 12.5 times and running threads to 8.6 times, from 8 sessions running `SELECT COUNT(*) FROM sbtest.sbtestN WHERE pad LIKE ?`. The agent called it `query plan` / `plan_regression` within 4 s, with confidence `unclear`, because the scans are clear but it cannot prove a plan changed.

1. In Top statements, the same digest text over and over, each taking seconds, is the suspect.
2. Click its digest to open that statement in QAN. Check Examples for a real query and Explain for its plan. On the server, run:
   ```sql
   EXPLAIN FORMAT=TREE <the example query>;
   ```
   Look for `Table scan` on a large table, or an index the query should use but does not.
3. In QAN, widen the time range to compare with before. If the same digest was fast yesterday, the plan changed: the statistics are stale, or an index was dropped. If it is new, someone deployed a new query.
4. Fix it, from least to most invasive:
   - stale statistics - `ANALYZE TABLE <table>;`.
   - missing index - add it; on big tables use an online DDL tool.
   - new query - ask the owner to change it. A leading `%` in `LIKE` can never use an index.
   - stopping the damage now - `KILL QUERY <id>;` on the runaway sessions. Find them with `SELECT id, time, info FROM information_schema.processlist WHERE info LIKE 'SELECT COUNT(*) FROM%' ORDER BY time DESC;`.

### Connections (`connection_storm`)

Figure 9 shows Incident Detail during the connection flood.

![Figure 9. Incident Detail during the connection flood](img/05-incident-detail-connections.png)

What it looks like: Threads_connected far above normal (3.8 times here), sometimes with Aborted_connects rising and p99 up.
In the lab, about 95 extra idle sessions were opened at once on a server with `max_connections` = 151. The agent called it `connections` / `connection_storm` / `clear` within 1 s.
The statement tables help little here, because idle connections run no statements. The only top statement was PMM's own heartbeat.

1. See who holds the connections:
   ```sql
   SELECT user, SUBSTRING_INDEX(host, ':', 1) AS client, command, COUNT(*) AS n, MAX(time) AS max_idle_s
   FROM information_schema.processlist
   GROUP BY 1, 2, 3 ORDER BY n DESC;
   ```
   One user and client with many `Sleep` sessions is a connection pool that grew or leaks. Many short-lived `Connect` rows plus a rising `Aborted_connects` are clients retrying.
2. Check the headroom with `SHOW GLOBAL VARIABLES LIKE 'max_connections'; SHOW GLOBAL STATUS LIKE 'Max_used_connections';`. If the server runs out, new logins fail for every application, including monitoring.
3. Act on the cause:
   - a pool leaks or is oversized - ask its owner to cap it. Meanwhile you can end its idle sessions:
     ```sql
     SELECT CONCAT('KILL ', id, ';') FROM information_schema.processlist
     WHERE user = '<app user>' AND command = 'Sleep' AND time > 300;
     ```
   - a retry storm after a failure - fix the cause first (the database was slow or briefly down). The clients calm down by themselves.
   - the load is real and expected - raise `max_connections` (`SET PERSIST max_connections = …`). Check memory first, because each connection costs per-session buffers.
   - to make it rarer - a lower `wait_timeout` for application users closes forgotten idle sessions.

### Disk, replication, memory

The lab did not inject these yet, so the guide has no screenshots for them. The suggestion table gives the first step for each:
- disk - two causes. `disk_saturation` (the disk is busy more than 90% of the time and the database shows it): look for large scans or sorts in Top statements and check the disk's throughput. `slow_disk_writes` (writes take at least 2 ms and 4 times their normal, from the `disk_write_latency` signal): commits wait on fsync, so check the storage and other I/O on the host;
- replication - the replica's SQL thread errors and the source's write rate;
- memory - what grew on the host. The agent reports it but cannot tell you which process.

## Service Decision

This dashboard shows why the agent fired. Figure 10 is the Service Decision dashboard from the demo, and Table 11 explains its panels.

![Figure 10. Service Decision](img/03-service-decision.png)

Table 11. Service Decision panels

| Panel | Use |
|---|---|
| Signals against rule thresholds | Every signal's ratio to normal, with the rule thresholds as dashed lines. A capture starts when a signal stays above its line. Use this to judge a doubtful incident: a real signal crossed its line, or it only touched it. |
| Would start a capture | Red = the rules (bottom row) or the shadow classifier (top row) wanted a capture at that moment. Here both fired for each of the three faults; the classifier also fired briefly at other moments. |
| Guards | Which of the agent's safety limits stopped a burst, and when. Here only `length` at 17:27: the plan burst reached its 5-minute limit while the incident was still open. |
| Classifier score (shadow) | Only meaningful in shadow mode, where a learned model scores the same data without acting. |
| Mode and model | `rules`, `shadow` or `off`, and which model version. |

## Cost and Health

This dashboard shows whether the agent itself is behaving. Figure 11 is the Cost and Health dashboard from the demo, and Table 12 says what healthy looks like for each panel.

![Figure 11. Cost and Health](img/04-cost-and-health.png)

Table 12. Cost and Health panels

| Panel | Healthy looks like |
|---|---|
| Sampler database time | Under 2% of one core. Here it peaks around 0.4% during the lock and full-scan storms and sits near 0.1% otherwise. |
| Free connections for the PMM user | Never near 0. A burst needs at least 4 free and stops below 2. |
| Bursts | At most 1 running, and no more than 2 started per hour per service. Here three bursts, one per fault. |
| Slowest burst scrape | Well under the scrape interval. |

If the agent ever looks like part of the problem, switch it off for that client (`atc: mode: off` in `pmm-agent.yaml`, then restart pmm-agent). Everything else in PMM keeps working.

## Known limitations (lab build, 2026-12-11)

The first demo, that morning, found seven issues. They were fixed and the demo was run again from 16:15 to 18:01. Table 13 gives the status of each.

Table 13. Issues from the first demo and their status

| # | First demo | Now |
|---|---|---|
| 1 | Five incidents with no fault behind them, one right after pmm-agent restarted | Fewer. A new service gets no ratio-based incident in its first 30 minutes. The second demo had two false incidents, at 16:44 and 16:49, both `unknown` / `unclear`, both from p99 alone at 4-6 times normal; the disk was normal then. |
| 2 | False incidents used up the bursts, so no real fault got one | Fixed. An `unknown` incident gets no burst. All three faults got theirs. |
| 3 | Blocking statement empty for an idle blocker | Fixed. It shows the last write in the open transaction, or `idle in transaction`, and how long the transaction has been open. It still shows no session id, user or host, because those never leave the host. Use the SQL in the locks playbook. |
| 4 | Top statements full of PMM's own queries and `BEGIN` | Fixed. `performance_schema`, `information_schema`, `mysql` and `sys` statements, and `BEGIN`, `COMMIT`, `SET`, `SHOW` and the like, are left out. |
| 5 | The lock suggestion named a command that does not exist | Fixed. It gives the SQL. |
| 6 | "Back-offs, memory, CPU and faults" broken | Fixed, see the Cost and Health screenshot. |
| 7 | Periodic `unknown` incidents from the laptop's slow disk | Fixed after the demo. The `disk_write_latency` signal types them `disk` / `slow_disk_writes`. |

These are still open:
- Statement latency was empty in the second demo. The latency was exported on only one second in five, and PMM's scrape kept missing it. It was fixed after the demo, and the next screenshots will show it.
- Signals at detection are from when the incident opened. An incident that opened as `unknown` and was typed later shows the earlier signals, as in the lock screenshot. Use Blocked sessions and Service Decision for the full picture.
- "Signals against rule thresholds" has one linear axis, so a single huge ratio (row-lock time reached 17 million times normal) flattens every other line. Zoom in, or hide that series by clicking its legend.
- Disk, replication and memory incidents have not been injected in the lab yet.
- The lab numbers come from one MySQL server on a laptop, light load and three faults. They show the agent working, not how often it is right on your servers.
