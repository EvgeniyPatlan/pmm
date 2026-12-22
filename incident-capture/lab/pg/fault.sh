#!/usr/bin/env bash
# One self-ending PostgreSQL fault, run by lab.sh in container atc-pg-fault: fault.sh <kind> [n] (n 0 = default).
# Sessions connect as app through PGHOST/PGPORT/PGUSER/PGDATABASE/PGPASSWORD, all tagged application_name atc-pg-fault;
# on any exit they are terminated, replay on the replica is resumed and pgbench_accounts_pkey is recreated.
set -uo pipefail
kind=${1:-}
n=${2:-0}
export PGAPPNAME=atc-pg-fault
q() { psql -X -q -v ON_ERROR_STOP=1 "$@"; }
log() { echo "fault $kind: $*"; }

restore_pkey() {
  for _ in $(seq 1 60); do q -v lock_timeout=2s -f /lab-pg/repair.sql >/dev/null && return 0; sleep 1; done
  log "could not recreate pgbench_accounts_pkey"; return 1
}
resume_replay() {
  PGPASSWORD=$PG_ROOT_PASS q -p 5433 -U postgres -d postgres -c 'SELECT pg_wal_replay_resume()' >/dev/null ||
    log "could not resume replay on the replica"
}
cleanup() {
  trap - EXIT TERM INT
  local jobs
  jobs=$(jobs -p)
  # shellcheck disable=SC2086
  [ -z "$jobs" ] || kill $jobs 2>/dev/null
  q -c "SELECT pg_terminate_backend(pid) FROM pg_stat_activity
        WHERE application_name = 'atc-pg-fault' AND pid <> pg_backend_pid()" >/dev/null ||
    log "could not end the fault sessions"
  case "$kind" in
    plan) restore_pkey ;;
    replica) resume_replay ;;
  esac
  log ended
}
trap cleanup EXIT
trap 'exit 143' TERM INT

lock() {  # n sessions update the hot row while one session holds it FOR UPDATE for 60 s
  local waiters=$(( n > 0 ? n : 20 ))
  log "one holder, $waiters waiters, 60 s"
  q -c 'BEGIN' -c 'SELECT v FROM faults.hot WHERE id = 1 FOR UPDATE' -c 'SELECT pg_sleep(60)' -c 'COMMIT' >/dev/null &
  sleep 2
  for _ in $(seq 1 "$waiters"); do
    q -c "SET lock_timeout = '90s'" -c 'UPDATE faults.hot SET v = v + 1 WHERE id = 1' >/dev/null &
  done
  wait
}

conn() {  # client backends up to 90% of max_connections, or n new ones when n is given (the server refuses past its limit), for 60 s
  local max now open
  max=$(q -tA -c 'SHOW max_connections') || return 1
  now=$(q -tA -c "SELECT count(*) FROM pg_stat_activity WHERE backend_type = 'client backend'") || return 1
  open=$(( max * 90 / 100 - now ))
  [ "$n" -gt 0 ] && open=$n
  [ "$open" -gt 0 ] || { log "already $now client backends of $max"; return 0; }
  log "opening $open sessions next to $now client backends, max_connections $max, 60 s"
  for _ in $(seq 1 "$open"); do q -c 'SELECT pg_sleep(60)' >/dev/null & done
  wait
}

plan() {  # pgbench_accounts without its primary key for 90 s; the drop waits at most 1 s at a time behind pgbench
  q -tA -c "SELECT to_regclass('public.pgbench_accounts') IS NOT NULL" | grep -qx t ||
    { log "no pgbench_accounts; run lab/lab.sh pg load first"; return 1; }
  local dropped=
  for _ in $(seq 1 60); do
    q -c "SET lock_timeout = '1s'" -c 'ALTER TABLE public.pgbench_accounts DROP CONSTRAINT IF EXISTS pgbench_accounts_pkey' \
      >/dev/null 2>&1 && { dropped=1; break; }
    sleep 1
  done
  [ -n "$dropped" ] || { log "could not drop pgbench_accounts_pkey"; return 1; }
  log "pgbench_accounts_pkey dropped for 90 s"
  sleep 90 & wait
}

idle_xact() {  # one transaction holding a row no other session touches, idle for 480 s
  log "one session idle in transaction for 480 s"
  { echo 'BEGIN;'; echo 'UPDATE faults.hot SET v = v + 1 WHERE id = 2;'; sleep 480; echo 'COMMIT;'; } | q >/dev/null &
  wait
}

temp() {  # n sessions sorting 1M generated rows with 64kB work_mem for 60 s
  local sessions=$(( n > 0 ? n : 4 )) end=$(( SECONDS + 60 ))
  log "$sessions sessions spilling sorts to temp files, 60 s"
  for _ in $(seq 1 "$sessions"); do
    ( while [ "$SECONDS" -lt "$end" ]; do
        q -c "SET work_mem = '64kB'" -c 'SELECT g FROM generate_series(1, 1000000) g ORDER BY g DESC OFFSET 999999' >/dev/null || sleep 1
      done ) &
  done
  wait
}

replica() {  # replay paused on the replica for 120 s while the primary commits once a second
  PGPASSWORD=$PG_ROOT_PASS q -p 5433 -U postgres -d postgres -c 'SELECT pg_wal_replay_pause()' >/dev/null || return 1
  log "replay paused for 120 s"
  local end=$(( SECONDS + 120 ))
  ( while [ "$SECONDS" -lt "$end" ]; do q -c 'UPDATE faults.hot SET v = v + 1 WHERE id = 3' >/dev/null; sleep 1; done ) &
  wait
}

case "$kind" in
  lock|conn|plan|idle_xact|temp|replica) "$kind" ;;
  *) echo "usage: fault.sh lock|conn|plan|idle_xact|temp|replica [n]" >&2; exit 2 ;;
esac
