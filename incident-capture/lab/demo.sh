#!/usr/bin/env bash
# Dashboard demo: light background load, a warm baseline, then one fault at a time, so a person can watch PMM's
# dashboards and what the agent recorded. Run through `lab/lab.sh demo [lock|plan|conn ...]`; then
# `lab/lab.sh demo-report` judges the log from PMM.
#
# Fault i starts at load start + DEMO_WARM_S + i * DEMO_SPACING_S (start to start, default 20 min, so the agent's
# 15 min burst cooldown does not hide the next one) and lasts DEMO_FAULT_S. The agent allows 2 bursts an hour, so
# with the defaults the third fault may get no burst. Every step goes to results/demo/demo-<UTC stamp>.log; the
# fault and the load are stopped at the end and on Ctrl-C/TERM.
#
# Environment (defaults): DEMO_ORDER ("lock plan conn", the arguments win), DEMO_LOAD (16 = lab.sh load percent,
# ~200 tps), DEMO_WARM_S (300), DEMO_FAULT_S (180), DEMO_SPACING_S (1200), DEMO_TAIL_S (300, after the last fault),
# DEMO_INHIBIT (1: sleeps run under systemd-inhibit so the host neither suspends nor acts on the lid).
set -uo pipefail
cd "$(dirname "$0")/.." || exit 2
LAB=${DEMO_LAB:-lab/lab.sh}                    # DEMO_LAB is for dry runs against a stub
LOAD=${DEMO_LOAD:-16} WARM_S=${DEMO_WARM_S:-300} FAULT_S=${DEMO_FAULT_S:-180}
SPACING_S=${DEMO_SPACING_S:-1200} TAIL_S=${DEMO_TAIL_S:-300} INHIBIT=${DEMO_INHIBIT:-1}

die() { echo "error: $*" >&2; exit 2; }

order=("$@")
[ ${#order[@]} -gt 0 ] || read -ra order <<< "${DEMO_ORDER:-lock plan conn}"
[ ${#order[@]} -gt 0 ] || die "no fault to run"
for k in "${order[@]}"; do case "$k" in lock|plan|conn) ;; *) die "unknown fault '$k'; use lock, plan or conn" ;; esac; done
for v in LOAD WARM_S FAULT_S SPACING_S TAIL_S; do [[ "${!v}" =~ ^[0-9]+$ ]] || die "DEMO_$v must be a whole number"; done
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

current="" done_=0
finish() {
  [ "$done_" = 1 ] && return; done_=1
  [ -z "$sleeper" ] || kill "$sleeper" 2>/dev/null
  if [ -n "$current" ]; then lab fault none; log "fault stop $current"; fi
  lab load stop; log "load stop"
  log "demo end"
  echo "report: lab/lab.sh demo-report $LOG"
}
trap finish EXIT
trap 'log "interrupted"; exit 130' INT TERM

log "demo start order=$(IFS=,; echo "${order[*]}") load=$LOAD warm_s=$WARM_S fault_s=$FAULT_S spacing_s=$SPACING_S tail_s=$TAIL_S"
[ ${#order[@]} -lt 3 ] || [ $((2 * SPACING_S)) -ge 3600 ] ||
  log "note: the agent allows 2 bursts an hour; fault 3 starts $((2 * SPACING_S)) s after fault 1 and may get no burst"
log "load start $LOAD"
lab load "$LOAD" || { log "load failed"; exit 1; }
t0=$(date +%s)
for i in "${!order[@]}"; do
  kind=${order[$i]}
  until_t $(( t0 + WARM_S + i * SPACING_S ))
  log "fault start $kind"; current=$kind
  if ! lab fault "$kind"; then
    log "fault failed $kind"; lab fault none; log "fault stop $kind"; current=""; continue
  fi
  pause "$FAULT_S"
  lab fault none; log "fault stop $kind"; current=""
done
pause "$TAIL_S"
