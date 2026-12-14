#!/bin/bash
# Stage-2 plan Task 13: every stage-2 scenario, grouped by the capture mode it needs (3 runs each, written to
# results/stage2/). Mode switches replace only the client (lab/lab.sh client --atc MODE). Keep the lid open.
set -u
cd "$(dirname "$0")/.."
log() { echo "$(date -u +%FT%TZ) $*"; }
lab/lab.sh client-image || exit 1
for group in "rules lock_capture up_unchanged guards_hold kill_tests" "shadow shadow_logs" "off off_is_off"; do
  set -- $group; mode=$1; shift
  log "client --atc $mode"
  lab/lab.sh client --atc "$mode" || { log "client --atc $mode failed"; exit 1; }
  log "scenarios: $*"
  lab/lab.sh stage2 "$@" || log "stage2 $* exited $?"
done
log "done"
