#!/usr/bin/env bash
# Dashboard demo: light background load, a warm baseline, then one fault at a time, so a person can watch PMM's
# dashboards and what the agent recorded. Run through `lab/lab.sh demo [lock|plan|conn|pg:<kind> ...]`; then
# `lab/lab.sh demo-report` judges the log from PMM. lock, plan and conn are MySQL faults (`lab/lab.sh fault`);
# pg:lock, pg:conn, pg:plan, pg:idle_xact, pg:temp and pg:replica are PostgreSQL faults (`lab/lab.sh pg fault`),
# which end on their own after 60 to 480 s. MySQL load runs only when the order has a MySQL fault, pgbench load only
# when it has a PostgreSQL one.
#
# Fault i starts at load start + DEMO_WARM_S + i * DEMO_SPACING_S (start to start, default 20 min, so the agent's
# 15 min burst cooldown does not hide the next one) and lasts DEMO_FAULT_S. The agent allows 2 bursts an hour, so
# with the defaults the third fault may get no burst. Every step goes to results/demo/demo-<UTC stamp>.log; the
# fault and the load are stopped at the end and on Ctrl-C/TERM.
#
# Environment (defaults): DEMO_ORDER ("lock plan conn", the arguments win), DEMO_LOAD (16 = lab.sh load percent,
# ~200 tps), DEMO_WARM_S (300), DEMO_FAULT_S (180), DEMO_SPACING_S (1200), DEMO_TAIL_S (300, after the last fault),
# DEMO_INHIBIT (1: sleeps run under systemd-inhibit so the host neither suspends nor acts on the lid), DEMO_PG_LOAD
# (10 = lab.sh pg load percent), DEMO_MAX_LOAD (empty = off; else the load and each fault wait, polling every 30 s,
# until the host's 5-minute load average is below it, so a busy host delays the fault rather than taking it).
set -uo pipefail
cd "$(dirname "$0")/.." || exit 2
LAB=${DEMO_LAB:-lab/lab.sh}                    # DEMO_LAB is for dry runs against a stub
LOAD=${DEMO_LOAD:-16} WARM_S=${DEMO_WARM_S:-300} FAULT_S=${DEMO_FAULT_S:-180}
SPACING_S=${DEMO_SPACING_S:-1200} TAIL_S=${DEMO_TAIL_S:-300} INHIBIT=${DEMO_INHIBIT:-1} PG_LOAD=${DEMO_PG_LOAD:-10}
MAX_LOAD=${DEMO_MAX_LOAD:-} LOADAVG=${DEMO_LOADAVG:-/proc/loadavg}   # DEMO_LOADAVG is for tests
PG_KINDS="lock conn plan idle_xact temp replica"

die() { echo "error: $*" >&2; exit 2; }

order=("$@")
[ ${#order[@]} -gt 0 ] || read -ra order <<< "${DEMO_ORDER:-lock plan conn}"
[ ${#order[@]} -gt 0 ] || die "no fault to run"
mysql=0 pg=0
for k in "${order[@]}"; do
  case "$k" in
    lock|plan|conn) mysql=1 ;;
    pg:*) [[ " $PG_KINDS " == *" ${k#pg:} "* ]] || die "unknown fault '$k'; use pg:${PG_KINDS// /, pg:}"; pg=1 ;;
    *) die "unknown fault '$k'; use lock, plan or conn, or pg:<kind>" ;;
  esac
done
for v in LOAD WARM_S FAULT_S SPACING_S TAIL_S PG_LOAD; do [[ "${!v}" =~ ^[0-9]+$ ]] || die "DEMO_$v must be a whole number"; done
[ -z "$MAX_LOAD" ] || [[ "$MAX_LOAD" =~ ^[0-9]+$ ]] || die "DEMO_MAX_LOAD must be a whole number"
{ [ "$FAULT_S" -ge 1 ] && [ "$FAULT_S" -lt "$SPACING_S" ]; } || die "DEMO_FAULT_S must be at least 1 and below DEMO_SPACING_S"

mkdir -p results/demo
LOG=results/demo/demo-$(date -u +%Y%m%dT%H%M%SZ).log
log() { printf '%s %s\n' "$(date -u +%FT%TZ)" "$*" | tee -a "$LOG"; }
lab() {  # runs a lab.sh command; its output goes to the log as "| ..." lines
  local out rc line
  out=$("$LAB" "$@" 2>&1); rc=$?
  while IFS= read -r line; do [ -z "$line" ] || log "| $line"; done <<< "$out"
  return "$rc"
}

sleeper=""
pause() {  # seconds; in the background so a trap runs at once, not when the sleep ends
  [ "$1" -gt 0 ] || return 0
  if [ "$INHIBIT" = 1 ] && command -v systemd-inhibit >/dev/null; then
    systemd-inhibit --what=sleep:handle-lid-switch --who=atc-lab --why="lab demo" sleep "$1" &
  else
    sleep "$1" &
  fi
  sleeper=$!; wait "$sleeper"; sleeper=""
}
until_t() { pause $(( $1 - $(date +%s) )); }
calm() {  # waits while the 5-minute load average is at or above DEMO_MAX_LOAD
  local l
  [ -n "$MAX_LOAD" ] || return 0
  while l=$(cut -d' ' -f2 "$LOADAVG") && awk -v l="$l" -v m="$MAX_LOAD" 'BEGIN{exit !(l >= m)}'; do
    log "waiting: 5-minute load $l is not below $MAX_LOAD"; pause 30
  done
}

fault_on() { case "$1" in pg:*) lab pg fault "${1#pg:}" ;; *) lab fault "$1" ;; esac; }
fault_off() { case "$1" in pg:*) lab pg fault none ;; *) lab fault none ;; esac; }

current="" done_=0
finish() {
  [ "$done_" = 1 ] && return; done_=1
  [ -z "$sleeper" ] || kill "$sleeper" 2>/dev/null
  if [ -n "$current" ]; then fault_off "$current"; log "fault stop $current"; fi
  if [ "$mysql" = 1 ]; then lab load stop; log "load stop"; fi
  if [ "$pg" = 1 ]; then lab pg load stop; log "pg load stop"; fi
  log "demo end"
  echo "report: lab/lab.sh demo-report $LOG"
}
trap finish EXIT
trap 'log "interrupted"; exit 130' INT TERM

pg_note=""; [ "$pg" = 0 ] || pg_note=" pg_load=$PG_LOAD"
log "demo start order=$(IFS=,; echo "${order[*]}") load=$LOAD warm_s=$WARM_S fault_s=$FAULT_S spacing_s=$SPACING_S tail_s=$TAIL_S$pg_note"
# Bursts are limited per service, so the third fault is counted per engine.
for engine in mysql pg; do
  at=()
  for i in "${!order[@]}"; do
    case "${order[$i]}" in pg:*) [ "$engine" = pg ] && at+=("$i") ;; *) [ "$engine" = mysql ] && at+=("$i") ;; esac
  done
  [ ${#at[@]} -lt 3 ] && continue
  gap=$(( (at[2] - at[0]) * SPACING_S )); [ "$gap" -ge 3600 ] && continue
  what="fault 3"; [ "$engine" = mysql ] || what="PostgreSQL fault 3"
  log "note: the agent allows 2 bursts an hour; $what starts $gap s after ${what% 3} 1 and may get no burst"
done
calm
if [ "$mysql" = 1 ]; then
  log "load start $LOAD"
  lab load "$LOAD" || { log "load failed"; exit 1; }
fi
if [ "$pg" = 1 ]; then
  log "pg load start $PG_LOAD"
  lab pg load "$PG_LOAD" || { log "pg load failed"; exit 1; }
fi
t0=$(date +%s)
for i in "${!order[@]}"; do
  kind=${order[$i]}
  until_t $(( t0 + WARM_S + i * SPACING_S ))
  calm
  log "fault start $kind"; current=$kind
  if ! fault_on "$kind"; then
    log "fault failed $kind"; fault_off "$kind"; log "fault stop $kind"; current=""; continue
  fi
  pause "$FAULT_S"
  fault_off "$kind"; log "fault stop $kind"; current=""
done
pause "$TAIL_S"
