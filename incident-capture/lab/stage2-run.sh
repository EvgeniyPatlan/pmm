#!/bin/bash
# Stage-2 plan Task 13: every stage-2 scenario, grouped by the capture mode it needs (3 runs each, written to
# results/stage2/, or results/stage2-pg/ with --engine postgresql). Mode switches replace only the client
# (lab/lab.sh client --atc MODE), which registers MySQL only, so PostgreSQL is registered again after each switch
# (lab/lab.sh pg up keeps its containers and data). Keep the lid open.
set -u
cd "$(dirname "$0")/.." || exit 1
log() { echo "$(date -u +%FT%TZ) $*"; }
usage() { echo "usage: lab/stage2-run.sh [--engine mysql|postgresql]" >&2; exit 2; }
engine=mysql
if [ $# -gt 0 ]; then
  [ $# -eq 2 ] && [ "$1" = --engine ] || usage
  engine=$2
fi
case "$engine" in
  mysql) groups=("rules lock_capture up_unchanged guards_hold kill_tests" "shadow shadow_logs" "off off_is_off") ;;
  postgresql) groups=("rules lock_capture types_capture up_unchanged guards_hold kill_tests" "off off_is_off") ;;
  *) usage ;;
esac
lab/lab.sh client-image || exit 1
# The max-rate run (and pgbench -i) happens here, outside every scenario window; a measured rate is kept, as lab.sh does.
if [ "$engine" = postgresql ] && [ ! -f results/pg_max_rate.json ]; then
  lab/lab.sh pg max || { log "pg max failed"; exit 1; }
fi
for group in "${groups[@]}"; do
  set -- $group; mode=$1; shift
  log "client --atc $mode"
  lab/lab.sh client --atc "$mode" || { log "client --atc $mode failed"; exit 1; }
  if [ "$engine" = postgresql ]; then
    lab/lab.sh pg up || { log "pg up failed"; exit 1; }
  fi
  log "scenarios ($engine): $*"
  lab/lab.sh stage2 --engine "$engine" "$@" || log "stage2 $* exited $?"
done
log "done"
