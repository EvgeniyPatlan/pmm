# PostgreSQL trial recordings (pg-dev, 0.5 h, --trial)

Trial 1 (20261222T170711Z) failed: the plan fault's stop could not restore pgbench_accounts_pkey under load (lock timeout);
temp, cpu and spike were skipped as "service not confirmed clean". Fixed in 55ad5d4 (the index is built concurrently, then attached).
**Trial 2 (20261222T174738Z) is the one that counts.** Both runs are kept in results/nvr/pg-trial/ of the lab; only this file and
SHA256SUMS (all files of both runs) are committed, because the data is 5.9 MB.

Trial 2, `NVR_ENGINE=postgresql lab/nvr.sh record pg-dev 0.5 --trial`, 1798 rows per service:

| kind  | pg1 | pg2 | pg3 |
|-------|-----|-----|-----|
| lock, conn, plan, cpu, spike | start, ramped, stop, clean | same | same |
| temp  | skipped_load (host 1-min load 24.44 > 24) | same | same |

- temp was skipped on all three by the load guard (`load_skip=24`); the host was busy. temp is therefore not exercised by this trial.
- stop -> clean seconds (pg1/pg2/pg3): lock 0.4/0.6/0.2, conn 0.8/0.6/0.2, plan 0.8/0.6/0.4, cpu 0.6/0.6/0.6, spike 0.8/0.6/0.4.
- Largest gap between consecutive rows: 1.04 s on each service; 0 not-ok rows, no reconnects.
- pgbench progress lines with failed > 0: none in truth-pg1..3.log.
- query_mean_ms None while ok True: 10 of 1798 rows on each service.
- After the run: primary key present on atc-pgdb1..3, no atc-nvr-fault session, no atc-pgbN container, 1 CPU limit, atc-server and atc-client running.
