#!/usr/bin/env bash
# Network-vs-rules lab: three MySQL services with their own sysbench, recorded by the tool container.
# Touches only objects labelled atc-lab, and of those only atc-db*, atc-sb*, atc-nvr-* (plus a stop/start
# of atc-server and atc-client around recordings, ruling R3).
set -euo pipefail
cd "$(dirname "$0")/.."
LABEL=atc-lab
MYSQL_IMG=percona/percona-server:8.4.13
SYSBENCH_IMG=perconalab/sysbench@sha256:f45deecdad67dd55c759353e685fd202b0fb133cbc74fba86402979c5ae0beaf
SB_THREADS=16
DBS=(1 2 3)
CTL=results/scratch/ctl
# NVR_ENGINE=postgresql selects three PostgreSQL services (atc-pgdb1..3) with their own pgbench (atc-pgb1..3).
# Same image as lab/lab.sh pg (a test keeps the two equal); rulings P8/P9 give PostgreSQL its own CPU and load defaults.
PG_IMG=percona/percona-distribution-postgresql:17@sha256:96ad7aafb3e3e231a6ba3bb33c4e4343442c82cee59b275ad8f21a3e0253aa1b  # 17.12.1
PG_FLAGS=(-c shared_preload_libraries=pg_stat_statements -c compute_query_id=on -c max_connections=100 -c shared_buffers=256MB)
PG_CLIENTS=16
PG_SCALE=20
case "${NVR_ENGINE:-mysql}" in
  mysql) PG=0; DEFAULT_LOAD=80; DEFAULT_TOOL_CPUS=2 ;;
  postgresql) PG=1; DEFAULT_LOAD=12; DEFAULT_TOOL_CPUS=1 ;;
  *) echo "error: NVR_ENGINE must be mysql or postgresql, got '${NVR_ENGINE}'" >&2; exit 1 ;;
esac

die() { echo "error: $*" >&2; exit 1; }

# NVR_RESULTS (an absolute host directory) replaces results/nvr on the host and is mounted at /work/results/nvr.
NVR_DIR=results/nvr
NVR_MOUNT=()
if [ "${NVR_RESULTS+set}" = set ]; then
  [[ "$NVR_RESULTS" = /* ]] || die "NVR_RESULTS must be an absolute path, got '$NVR_RESULTS'"
  [ -d "$NVR_RESULTS" ] || die "NVR_RESULTS '$NVR_RESULTS' is not an existing directory"
  NVR_DIR=${NVR_RESULTS%/}
  NVR_MOUNT=(-v "$NVR_DIR:/work/results/nvr")
fi
SETUP_FILE="$NVR_DIR/setup"; [ "$PG" = 0 ] || SETUP_FILE="$NVR_DIR/setup-pg"

load_env() {
  [ -f .env ] || die "no .env; run 'lab/lab.sh up' first"
  if [ "$PG" = 0 ]; then
    if ! grep -q '^MYSQL_OBS_PASS=' .env; then (umask 077; echo "MYSQL_OBS_PASS=$(openssl rand -hex 12)" >> .env); fi
  else
    local v
    for v in PG_ROOT_PASS PG_APP_PASS PG_OBS_PASS; do
      if ! grep -q "^$v=" .env; then (umask 077; echo "$v=$(openssl rand -hex 12)" >> .env); fi
    done
  fi
  set -a; . ./.env; set +a
}

ours() { docker ps -aq --filter "label=$LABEL" --filter "name=^/$1\$"; }
rm_ours() { local id; id=$(ours "$1"); [ -z "$id" ] || docker rm -fv "$id" >/dev/null; }
valid_db() { [[ "${1:-}" =~ ^[123]$ ]]; }

check_space() {
  local need=$(( ${NVR_MIN_FREE_GB:-20} * 1024 * 1024 * 1024 )) root free
  root=$(docker info --format '{{.DockerRootDir}}')
  free=$(df -B1 --output=avail "$root" | tail -1 | tr -dc 0-9)
  [ "${free:-0}" -ge "$need" ] || die "less than ${NVR_MIN_FREE_GB:-20} GiB free on $root"
  free=$(df -B1 --output=avail . | tail -1 | tr -dc 0-9)
  [ "${free:-0}" -ge "$need" ] || die "less than ${NVR_MIN_FREE_GB:-20} GiB free here"
}

setup_of() { case "$1" in dev) echo "512M 10" ;; test) echo "256M 4" ;; test2) echo "384M 6" ;; test3) echo "320M 8" ;; test4) echo "448M 6" ;; *) die "setup is dev, test, test2, test3 or test4" ;; esac; }

# Design 15.8: the laptop is shared, so a recording starts only when the 5-min load is below NVR_MAX_LOAD.
check_load() {
  local five
  five=$(cut -d' ' -f2 "${NVR_LOADAVG:-/proc/loadavg}")
  awk -v l="$five" -v m="${NVR_MAX_LOAD:-$DEFAULT_LOAD}" 'BEGIN{exit !(l < m)}' || die "5-min load $five is not below ${NVR_MAX_LOAD:-$DEFAULT_LOAD}"
}
current_setup() { cat "$SETUP_FILE" 2>/dev/null || true; }

root_sql() {  # db, then mysql args
  local n=$1; shift
  docker exec -i -e MYSQL_PWD="$MYSQL_ROOT_PASS" "atc-db$n" mysql -uroot -h127.0.0.1 "$@"
}

sb() {  # db, name ("" = foreground), sysbench args...
  local n=$1 name=$2 tables run=(docker run --rm -i); shift 2
  tables=$(setup_of "$(current_setup)" | cut -d' ' -f2)
  [ -z "$name" ] || run=(docker run -d --name "$name")
  "${run[@]}" --label "$LABEL" --network atc --cpus 1 -e MYSQL_SBTEST_PASS "$SYSBENCH_IMG" \
    sh -c 'umask 077; printf "mysql-password=%s\n" "$MYSQL_SBTEST_PASS" > /tmp/sb.cnf; exec sysbench --config-file=/tmp/sb.cnf "$@"' -- \
    oltp_read_write --db-driver=mysql --mysql-host="atc-db$n" --mysql-port=3306 --mysql-user=sbtest --mysql-db=sbtest \
    --mysql-ssl=REQUIRED --tables="$tables" --table-size=100000 "$@"
}

up() {  # setup
  local set=${1:-dev} bp n
  check_space; load_env
  bp=$(setup_of "$set" | cut -d' ' -f1)
  docker network inspect atc >/dev/null 2>&1 || die "no network atc; run 'lab/lab.sh up' first"
  mkdir -p "$NVR_DIR"; echo "$set" > "$SETUP_FILE"
  for n in "${DBS[@]}"; do
    rm_ours "atc-sb$n"; rm_ours "atc-db$n"
    docker volume rm "atc-db$n-data" >/dev/null 2>&1 || true
    docker volume create --label "$LABEL" "atc-db$n-data" >/dev/null
    docker run -d --label "$LABEL" --name "atc-db$n" --network atc --cpus 2 --memory 2g \
      -e MYSQL_ROOT_PASSWORD="$MYSQL_ROOT_PASS" -e MYSQL_ROOT_HOST=% -e MYSQL_DATABASE=sbtest \
      -v "atc-db$n-data:/var/lib/mysql" "$MYSQL_IMG" --innodb-buffer-pool-size="$bp" >/dev/null
  done
  for n in "${DBS[@]}"; do
    for _ in $(seq 90); do root_sql "$n" -e "SELECT 1" >/dev/null 2>&1 && break; sleep 2; done
    sleep 5
    for _ in $(seq 30); do root_sql "$n" -e "SELECT 1" >/dev/null 2>&1 && break; sleep 2; done
    root_sql "$n" <<SQL
CREATE USER IF NOT EXISTS 'obs'@'%' IDENTIFIED BY '$MYSQL_OBS_PASS' WITH MAX_USER_CONNECTIONS 10;
GRANT SELECT, PROCESS, REPLICATION CLIENT, RELOAD, BACKUP_ADMIN ON *.* TO 'obs'@'%';
CREATE USER IF NOT EXISTS 'sbtest'@'%' IDENTIFIED BY '$MYSQL_SBTEST_PASS';
GRANT ALL ON sbtest.* TO 'sbtest'@'%';
SQL
    sb "$n" "" --threads=4 prepare >/dev/null
  done
  echo "up: $set"
}

down() {
  local n id
  for n in "${DBS[@]}"; do rm_ours "atc-sb$n"; rm_ours "atc-db$n"; done
  for id in $(docker ps -aq --filter "label=$LABEL" --filter "name=^/atc-nvr-"); do docker rm -fv "$id" >/dev/null; done
  for n in "${DBS[@]}"; do
    id=$(docker volume ls -q --filter "label=$LABEL" --filter "name=^atc-db$n-data\$")
    [ -z "$id" ] || docker volume rm "$id" >/dev/null
  done
  rm -f "$SETUP_FILE"
  echo "nvr removed"
}

status() { docker ps -a --filter "label=$LABEL" --format 'table {{.Names}}\t{{.Status}}' | grep -E 'NAMES|atc-(db|sb|nvr)' || true; }

max() {
  load_env
  local set n out tps json="{"
  set=$(current_setup); [ -n "$set" ] || die "lab not up"
  for n in "${DBS[@]}"; do
    out=$(sb "$n" "" --threads="$SB_THREADS" --time=30 run 2>&1) || { echo "$out" | tail -3 >&2; die "sysbench run failed on db$n"; }
    tps=$(echo "$out" | sed -nE 's/^ *transactions: +[0-9]+ +\(([0-9.]+) per sec.*/\1/p')
    [ -n "$tps" ] || die "no rate for db$n"
    json+="\"$n\": $tps, "
  done
  echo "${json%, }}" > "$NVR_DIR/max_rate-$set.json"
  cat "$NVR_DIR/max_rate-$set.json"
}

load_start() {  # db, percent
  local n=$1 pct=$2 tps rate set
  valid_db "$n" && [[ "$pct" =~ ^[0-9]+$ ]] && [ "$pct" -ge 1 ] && [ "$pct" -le 100 ] || { echo "bad load request" >&2; return 1; }
  set=$(current_setup)
  tps=$(sed -nE "s/.*\"$n\": ([0-9.]+).*/\1/p" "$NVR_DIR/max_rate-$set.json")
  [ -n "$tps" ] || { echo "no max rate for db$n" >&2; return 1; }
  rate=$(awk -v t="$tps" -v p="$pct" 'BEGIN{r=int(t*p/100+0.5); print (r<1)?1:r}')
  save_truth "$n"; rm_ours "atc-sb$n"
  sb "$n" "atc-sb$n" --rate="$rate" --threads="$SB_THREADS" --time=86400 --report-interval=1 --percentile=99 \
    --mysql-ignore-errors=all run >/dev/null
  echo "db$n load $pct percent = $rate tps"
}

# Before an atc-sbN container goes away, its per-second report is appended to the recording's truth file.
save_truth() {  # db
  local id; [ -n "${TRUTH_DIR:-}" ] || return 0
  if [ "$PG" = 1 ]; then
    id=$(ours "atc-pgb$1"); [ -z "$id" ] || docker logs --timestamps "$id" >> "$TRUTH_DIR/truth-pg$1.log" 2>&1
    return 0
  fi
  id=$(ours "atc-sb$1"); [ -z "$id" ] || docker logs --timestamps "$id" >> "$TRUTH_DIR/truth-db$1.log" 2>&1
}

cpus_set() {  # db, value
  local n=$1 v=$2 id
  valid_db "$n" || { echo "bad db" >&2; return 1; }
  [[ "$v" =~ ^[0-9]+(\.[0-9]+)?$ ]] && awk -v v="$v" 'BEGIN{exit !(v>=0.01 && v<=2)}' || { echo "cpus must be 0.01..2" >&2; return 1; }
  id=$(ours "atc-db$n"); [ -n "$id" ] || { echo "no atc-db$n" >&2; return 1; }
  docker update --cpus "$v" "$id" >/dev/null
  echo "db$n cpus $v"
}

clean_check() {  # db
  local n=$1 id nano helpers
  valid_db "$n" || return 1
  id=$(ours "atc-db$n"); [ -n "$id" ] || { echo "no atc-db$n" >&2; return 1; }
  nano=$(docker inspect -f '{{.HostConfig.NanoCpus}}' "$id")
  helpers=$(docker ps -q --filter "label=$LABEL" --filter "name=^/atc-nvr-db$n-")
  if [ "$nano" = 2000000000 ] && [ -z "$helpers" ]; then echo clean; else echo "dirty cpus=$nano helpers=$(echo $helpers | wc -w)"; fi
}

broker_handle() {
  if [ "$PG" = 1 ]; then pg_broker_handle "$@"; return; fi
  case "${1:-}" in
    load) load_start "${2:-}" "${3:-}" ;;
    load_stop) valid_db "${2:-}" && rm_ours "atc-sb$2" && echo stopped ;;
    cpus) cpus_set "${2:-}" "${3:-}" ;;
    cpus_reset) cpus_set "${2:-}" 2 ;;
    clean) clean_check "${2:-}" ;;
    *) echo "unknown request" >&2; return 1 ;;
  esac
}

# --- PostgreSQL mode (NVR_ENGINE=postgresql): atc-pgdbN with pgbench atc-pgbN; every function carries the pg_ prefix. ---

pg_root() {  # db, then psql arguments; superuser over loopback; stdin is passed only for -f -
  local n=$1 in=(); shift
  [ "${*: -2}" != "-f -" ] || in=(-i)
  PGPASSWORD=$PG_ROOT_PASS docker exec "${in[@]}" -e PGPASSWORD "atc-pgdb$n" psql -X -q -v ON_ERROR_STOP=1 -U postgres -h 127.0.0.1 "$@"
}

pgb() {  # db, name ("" = foreground, auto-removed), pgbench arguments; runs as app on database app
  local n=$1 name=$2 run=(docker run --rm -i); shift 2
  [ -z "$name" ] || run=(docker run -d --name "$name")
  PGPASSWORD=$PG_APP_PASS "${run[@]}" --label "$LABEL" --network atc --cpus 1 \
    -e PGPASSWORD -e PGHOST="atc-pgdb$n" -e PGPORT=5432 -e PGUSER=app -e PGDATABASE=app \
    --entrypoint pgbench "$PG_IMG" "$@"
}

pg_wait_ready() {  # db, attempts; 2 s apart
  local _
  for _ in $(seq "$2"); do pg_root "$1" -d postgres -tAc "SELECT 1" >/dev/null 2>&1 && return 0; sleep 2; done
  return 1
}

pg_set_ok() { [[ "${1:-}" =~ ^pg-(dev|test1)$ ]]; }

pg_up() {  # pg-dev|pg-test1
  local set=${1:-pg-dev} n
  pg_set_ok "$set" || die "setup is pg-dev or pg-test1"
  check_space; load_env
  docker network inspect atc >/dev/null 2>&1 || die "no network atc; run 'lab/lab.sh up' first"
  mkdir -p "$NVR_DIR"; echo "$set" > "$SETUP_FILE"
  for n in "${DBS[@]}"; do
    rm_ours "atc-pgb$n"; rm_ours "atc-pgdb$n"
    docker volume rm "atc-pgdb$n-data" >/dev/null 2>&1 || true
    docker volume create --label "$LABEL" "atc-pgdb$n-data" >/dev/null
    POSTGRES_PASSWORD=$PG_ROOT_PASS docker run -d --label "$LABEL" --name "atc-pgdb$n" --network atc --cpus 1 --memory 2g \
      -e POSTGRES_PASSWORD -v "atc-pgdb$n-data:/data/db" "$PG_IMG" "${PG_FLAGS[@]}" >/dev/null
  done
  for n in "${DBS[@]}"; do
    # ready over TCP only once the entrypoint's init server (socket only) has stopped
    pg_wait_ready "$n" "${NVR_PG_WAIT_FIRST:-90}" || die "atc-pgdb$n not ready"
    sleep 5
    pg_wait_ready "$n" "${NVR_PG_WAIT_SETTLE:-30}" || die "atc-pgdb$n not ready"
    PGPASSWORD=$PG_ROOT_PASS docker exec -i -e PGPASSWORD -e PG_APP_PASS -e PG_OBS_PASS "atc-pgdb$n" \
      psql -X -q -U postgres -h 127.0.0.1 -d postgres -f - < lab/pg/nvr_init.sql >/dev/null
    pgb "$n" "" -i -q -s "$PG_SCALE" >/dev/null
  done
  echo "up: $set"
}

pg_down() {  # only atc-pgdb*, atc-pgb* and their volumes
  local n id
  for n in "${DBS[@]}"; do rm_ours "atc-pgb$n"; rm_ours "atc-pgdb$n"; done
  for n in "${DBS[@]}"; do
    id=$(docker volume ls -q --filter "label=$LABEL" --filter "name=^atc-pgdb$n-data\$")
    [ -z "$id" ] || docker volume rm "$id" >/dev/null
  done
  rm -f "$SETUP_FILE"
  echo "nvr pg removed"
}

pg_status() { docker ps -a --filter "label=$LABEL" --format 'table {{.Names}}\t{{.Status}}' | grep -E 'NAMES|atc-pg(db|b)' || true; }

pg_max() {
  load_env
  local set n out tps json="{"
  set=$(current_setup); [ -n "$set" ] || die "lab not up"
  for n in "${DBS[@]}"; do
    out=$(pgb "$n" "" -n -c "$PG_CLIENTS" -j 4 -T 30 -P 10 2>&1) || { echo "$out" | tail -3 >&2; die "pgbench run failed on pgdb$n"; }
    tps=$(echo "$out" | sed -nE 's/^tps = ([0-9.]+) .*/\1/p' | head -1)
    [ -n "$tps" ] || die "no rate for pgdb$n"
    json+="\"$n\": $tps, "
  done
  echo "${json%, }}" > "$NVR_DIR/max_rate-$set.json"
  cat "$NVR_DIR/max_rate-$set.json"
}

pg_load_start() {  # db, percent
  local n=$1 pct=$2 tps rate set
  valid_db "$n" && [[ "$pct" =~ ^[0-9]+$ ]] && [ "$pct" -ge 1 ] && [ "$pct" -le 100 ] || { echo "bad load request" >&2; return 1; }
  set=$(current_setup)
  tps=$({ sed -nE "s/.*\"$n\": ([0-9.]+).*/\1/p" "$NVR_DIR/max_rate-$set.json" 2>/dev/null; } || true)
  [ -n "$tps" ] || { echo "no max rate for pgdb$n" >&2; return 1; }
  rate=$(awk -v t="$tps" -v p="$pct" 'BEGIN{r=int(t*p/100+0.5); print (r<1)?1:r}')
  save_truth "$n"; rm_ours "atc-pgb$n"
  pgb "$n" "atc-pgb$n" -n -c "$PG_CLIENTS" -j 4 -R "$rate" -P 1 -T 86400 >/dev/null
  echo "pgdb$n load $pct percent = $rate tps"
}

pg_cpus_set() {  # db, value
  local n=$1 v=$2 id
  valid_db "$n" || { echo "bad db" >&2; return 1; }
  [[ "$v" =~ ^[0-9]+(\.[0-9]+)?$ ]] && awk -v v="$v" 'BEGIN{exit !(v>=0.01 && v<=1)}' || { echo "cpus must be 0.01..1" >&2; return 1; }
  id=$(ours "atc-pgdb$n"); [ -n "$id" ] || { echo "no atc-pgdb$n" >&2; return 1; }
  docker update --cpus "$v" "$id" >/dev/null
  echo "pgdb$n cpus $v"
}

pg_clean_check() {  # db: 1 CPU, no helper, the primary key present, no fault session left
  local n=$1 id nano helpers pkey sessions
  valid_db "$n" || return 1
  id=$(ours "atc-pgdb$n"); [ -n "$id" ] || { echo "no atc-pgdb$n" >&2; return 1; }
  nano=$(docker inspect -f '{{.HostConfig.NanoCpus}}' "$id")
  helpers=$(docker ps -q --filter "label=$LABEL" --filter "name=^/atc-nvr-pgdb$n-")
  pkey=$(pg_root "$n" -d app -tAc "SELECT to_regclass('public.pgbench_accounts_pkey') IS NOT NULL" 2>/dev/null || true)
  sessions=$(pg_root "$n" -d app -tAc "SELECT count(*) FROM pg_stat_activity WHERE application_name = 'atc-nvr-fault'" 2>/dev/null || true)
  if [ "$nano" = 1000000000 ] && [ -z "$helpers" ] && [ "$pkey" = t ] && [ "$sessions" = 0 ]; then echo clean
  else echo "dirty cpus=$nano helpers=$(echo $helpers | wc -w) pkey=${pkey:-?} fault_sessions=${sessions:-?}"; fi
}

pg_broker_handle() {
  case "${1:-}" in
    load) pg_load_start "${2:-}" "${3:-}" ;;
    load_stop) valid_db "${2:-}" && rm_ours "atc-pgb$2" && echo stopped ;;
    cpus) pg_cpus_set "${2:-}" "${3:-}" ;;
    cpus_reset) pg_cpus_set "${2:-}" 1 ;;
    clean) pg_clean_check "${2:-}" ;;
    *) echo "unknown request" >&2; return 1 ;;
  esac
}

MOUNTS=(-v "$PWD/nvr:/work/nvr:ro" -v "$PWD/spike:/work/spike:ro" -v "$PWD/tests:/work/tests:ro"
        -v "$PWD/pytest.ini:/work/pytest.ini:ro" -v "$PWD/results:/work/results"
        -v "$PWD/../agent/agents/atc/engine/mysql/testdata/golden-round3.json.gz:/work/golden-mysql/golden-round3.json.gz:ro"
        -v "$PWD/../agent/agents/atc/engine/mysql/testdata/golden-gates.json.gz:/work/golden-mysql/golden-gates.json.gz:ro"
        -v "$PWD/../agent/agents/atc/engine/postgresql/testdata/golden-pg-gates.json.gz:/work/golden-pg/golden-pg-gates.json.gz:ro"
        -v "$PWD/../agent/agents/atc/engine/postgresql/testdata/golden-pg2.json.gz:/work/golden-pg/golden-pg2.json.gz:ro"
        -v "$PWD/../agent/agents/atc/engine/postgresql/classifier_postgresql_pg2.json:/work/golden-pg/classifier_postgresql_pg2.json:ro"
        -v "$PWD/../agent/agents/atc/engine/postgresql/sampler:/work/pg-sampler-go:ro"
        -v "$PWD/lab/pg:/work/lab-pg:ro")
# Design 15.8: one tool container at a time, capped CPUs, single-threaded numpy.
LIMITS=(--cpus "${NVR_TOOL_CPUS:-$DEFAULT_TOOL_CPUS}" -e OMP_NUM_THREADS=1 -e OPENBLAS_NUM_THREADS=1 -e MKL_NUM_THREADS=1)
TOOL_ENV=(-e MYSQL_ROOT_PASS -e MYSQL_OBS_PASS -e MYSQL_SBTEST_PASS)
[ "$PG" = 0 ] || TOOL_ENV=(-e PG_OBS_PASS -e PG_APP_PASS)
ensure_tool() { docker image inspect atc-tool:dev >/dev/null 2>&1 || docker build -q -t atc-tool:dev -f lab/tool.Dockerfile lab >/dev/null; }

tool() {
  load_env; ensure_tool; mkdir -p results; chmod 2775 results
  docker run --rm --label "$LABEL" --user "$(id -u):$(id -g)" --network atc "${MOUNTS[@]}" "${NVR_MOUNT[@]}" "${LIMITS[@]}" \
    "${TOOL_ENV[@]}" atc-tool:dev "$@"
}

unit() {
  ensure_tool; mkdir -p results; chmod 2775 results
  docker run --rm --label "$LABEL" --user "$(id -u):$(id -g)" "${MOUNTS[@]}" "${NVR_MOUNT[@]}" "${LIMITS[@]}" atc-tool:dev "$@"
}

pmm() {  # stop|start (ruling R3)
  local n id
  for n in atc-client atc-server; do
    id=$(ours "$n"); [ -z "$id" ] || docker "$1" "$id" >/dev/null
  done
}

cleanup_record() {
  local n
  for n in "${DBS[@]}"; do
    save_truth "$n"
    if [ "$PG" = 1 ]; then rm_ours "atc-pgb$n"; pg_cpus_set "$n" 1 >/dev/null 2>&1 || true
    else rm_ours "atc-sb$n"; cpus_set "$n" 2 >/dev/null 2>&1 || true; fi
  done
  TRUTH_DIR=
  for id in $(docker ps -aq --filter "label=$LABEL" --filter "name=^/atc-nvr-"); do docker rm -fv "$id" >/dev/null; done
  pmm start || true
}

record() {  # dev|test, hours
  local set=${1:-} hours=${2:-} stamp out out_c pid f status text n engine_args=()
  if [ "$PG" = 1 ]; then
    pg_set_ok "$set" && [[ "$hours" =~ ^[0-9]+(\.[0-9]+)?$ ]] || die "usage: record pg-dev|pg-test1 <hours>"
    engine_args=(--engine postgresql)
  else
  [[ "$set" =~ ^(dev|test|test2|test3|test4)$ ]] && [[ "$hours" =~ ^[0-9]+(\.[0-9]+)?$ ]] || die "usage: record dev|test|test2|test3|test4 <hours>"
  fi
  check_space
  check_load
  # design 15: the round-2 test set is recorded only after the freeze exists
  [[ ! "$set" =~ ^test[23]$ ]] || [ -f "$NVR_DIR/freeze.json" ] || die "no $NVR_DIR/freeze.json: freeze before recording $set"
  # round PG-1 failed on dev (ruling S13); pg-test1 is recorded only after round PG-2's freeze
  [ "$set" != pg-test1 ] || [ -f "$NVR_DIR/freeze-pg2.json" ] || die "no $NVR_DIR/freeze-pg2.json: freeze round PG-2 before recording pg-test1"
  # round 4 has its own pre-registration (python -m nvr.round4 freeze), committed before test4 is recorded
  [ "$set" != test4 ] || [ -f "$NVR_DIR/freeze-round4.json" ] || die "no $NVR_DIR/freeze-round4.json: freeze round 4 before recording test4"
  load_env
  [ "$(current_setup)" = "$set" ] || die "the databases are set up for '$(current_setup)', run 'lab/nvr.sh up $set'"
  stamp=$(date -u +%Y%m%dT%H%M%SZ); out="$NVR_DIR/$set/$stamp"; out_c="results/nvr/$set/$stamp"
  TRUTH_DIR=$out
  mkdir -p "$out" "$CTL"; chmod -R 2775 "$NVR_DIR"; rm -f "$CTL"/*.req "$CTL"/*.res "$CTL"/*.tmp
  trap cleanup_record EXIT
  pmm stop
  tool python -m nvr.run record "$set" "$hours" "${engine_args[@]}" --out "/work/$out_c" "${@:3}" &
  pid=$!
  while kill -0 "$pid" 2>/dev/null; do
    for f in "$CTL"/*.req; do
      [ -e "$f" ] || continue
      # shellcheck disable=SC2046
      if text=$(broker_handle $(cat "$f") 2>&1); then status=ok; else status=err; fi
      printf '%s %s\n' "$status" "$(echo "$text" | tail -3 | tr '\n' ' ')" > "$f.tmp"
      mv "$f.tmp" "${f%.req}.res"; rm -f "$f"
    done
    sleep 0.3
  done
  wait "$pid" || status=fail
  cleanup_record; trap - EXIT
  [ "${status:-}" != fail ] || die "recording failed; partial files kept in $out"
  echo "recorded: $out"
}

case "${1:-}" in
  up) shift; if [ "$PG" = 1 ]; then pg_up "$@"; else up "$@"; fi ;;
  down|status|max) if [ "$PG" = 1 ]; then "pg_$1"; else "$1"; fi ;;
  broker) shift; load_env; broker_handle "$@" ;;
  tool) shift; tool "$@" ;;
  unit) shift; unit "$@" ;;
  record) shift; record "$@" ;;
  score) shift; tool python -m nvr.score "$@" ;;
  *) die "usage: [NVR_ENGINE=postgresql] lab/nvr.sh up dev|pg-dev|pg-test1|test|test2|test3|test4|down|status|max|tool <cmd>|unit <cmd>|record dev|test|test2|test3|test4|pg-dev|pg-test1 <hours>|score" ;;
esac
