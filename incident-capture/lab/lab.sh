#!/usr/bin/env bash
# PMM lab with plain docker. Touches only objects labelled atc-lab.
set -euo pipefail
cd "$(dirname "$0")/.."
LABEL=atc-lab
SERVER_IMG=percona/pmm-server:3.11.0
CLIENT_IMG=percona/pmm-client:3.11.0
MYSQL_IMG=percona/percona-server:8.4.13
MIN_FREE_GB=${MIN_FREE_GB:-20}  # overridable only to demonstrate the guard
RUN=(docker run -d --label "$LABEL")

die() { echo "error: $*" >&2; exit 1; }
load_env() { [ -f .env ] || die "no .env; run 'lab/lab.sh up' first"; set -a; . ./.env; set +a; }

make_env() {
  [ -f .env ] && return
  ( umask 077
    for v in PMM_PASS MYSQL_ROOT_PASS MYSQL_PMM_PASS MYSQL_SBTEST_PASS; do
      echo "$v=$(openssl rand -hex 12)"
    done > .env )
}

wait_for() {  # description, seconds, command...
  local what=$1 limit=$2; shift 2
  for ((i = 0; i < limit; i += 2)); do "$@" >/dev/null 2>&1 && return 0; sleep 2; done
  die "timed out waiting for $what"
}

mysql_root() { docker exec -i -e MYSQL_PWD="$MYSQL_ROOT_PASS" atc-mysql mysql -uroot -h127.0.0.1 "$@"; }

# The fork's pmm-agent in the pmm-client image; ATC_BIN is the directory holding the static bin/pmm-agent.
client_image() {
  local bin=${ATC_BIN:-bin}
  [ -x "$bin/pmm-agent" ] || die "no $bin/pmm-agent; build it with ./build.sh build"
  docker build -q --label "$LABEL" -t atc-client:dev -f - "$bin" >/dev/null <<DOCKERFILE
FROM $CLIENT_IMG
COPY --chown=1002:1002 pmm-agent /usr/local/percona/pmm/bin/pmm-agent
DOCKERFILE
  echo atc-client:dev
}

# Starts atc-client (image, then extra docker run options) and registers MySQL with PMM.
start_client() {
  local img=$1; shift
  "${RUN[@]}" --name atc-client --network container:atc-net \
    -v atc-client-tmp:/usr/local/percona/pmm/tmp -v atc-client-cfg:/usr/local/percona/pmm/config \
    -e PMM_AGENT_SERVER_ADDRESS=atc-server:8443 -e PMM_AGENT_SERVER_USERNAME=admin \
    -e PMM_AGENT_SERVER_PASSWORD="$PMM_PASS" -e PMM_AGENT_SERVER_INSECURE_TLS=1 \
    -e PMM_AGENT_CONFIG_FILE=/usr/local/percona/pmm/config/pmm-agent.yaml \
    -e PMM_AGENT_SETUP=1 -e PMM_AGENT_SETUP_NODE_NAME=lab-client -e PMM_AGENT_SETUP_NODE_TYPE=container \
    -e PMM_AGENT_SIDECAR=1 "$@" "$img" >/dev/null
  wait_for "pmm-agent" 120 docker exec atc-client pmm-admin status
  # pmm-agent restarts once after setup, so the first status can pass before the restart; retry the add.
  wait_for "MySQL registration" 120 add_mysql
}

add_mysql() {
  docker exec atc-client pmm-admin list 2>/dev/null | grep -q ' lab-mysql ' && return 0
  docker exec atc-client pmm-admin add mysql --username=pmm --password="$MYSQL_PMM_PASS" \
    --query-source=perfschema lab-mysql 127.0.0.1:3306
}

# Replaces only the client, in another capture mode; PMM Server, MySQL and every other container and volume stay.
client() {
  [ "${1:-}" = --atc ] || die "usage: lab/lab.sh client --atc off|record|rules|shadow|assist"
  case "${2:-}" in off|record|rules|shadow|assist) ;; *) die "usage: lab/lab.sh client --atc off|record|rules|shadow|assist" ;; esac
  docker image inspect atc-client:dev >/dev/null 2>&1 || die "no atc-client:dev; run lab/lab.sh client-image"
  load_env
  docker container inspect atc-client >/dev/null 2>&1 && {
    docker exec atc-client pmm-admin unregister --force >/dev/null 2>&1 || true
    docker rm -fv atc-client >/dev/null
  }
  for v in atc-client-tmp atc-client-cfg; do
    docker volume rm "$v" >/dev/null 2>&1 || true
    docker volume create --label "$LABEL" "$v" >/dev/null
  done
  docker run --rm --label "$LABEL" -v atc-client-tmp:/a -v atc-client-cfg:/b alpine:3.22 chown 1002:1002 /a /b
  start_client atc-client:dev -e PMM_AGENT_ATC_MODE="$2"
  echo "client is up in mode $2; waiting 40 s for the first scrapes"; sleep 40
}

up() {
  local root free need=$((MIN_FREE_GB * 1024 * 1024 * 1024)) client_img=$CLIENT_IMG atc_env=()
  if [ "${1:-}" = --atc ]; then
    case "${2:-}" in off|record|rules|shadow|assist) ;; *) die "usage: lab/lab.sh up [--atc off|record|rules|shadow|assist]" ;; esac
    docker image inspect atc-client:dev >/dev/null 2>&1 || die "no atc-client:dev; run lab/lab.sh client-image"
    client_img=atc-client:dev atc_env=(-e PMM_AGENT_ATC_MODE="$2")
  fi
  root=$(docker info --format '{{.DockerRootDir}}'); free=$(df -B1 --output=avail "$root" | tail -1 | tr -dc 0-9)
  [ "$free" -ge "$need" ] || die "only $((free / 1024 / 1024 / 1024)) GiB free on $root, need $MIN_FREE_GB GiB"
  make_env; load_env
  if docker network inspect atc >/dev/null 2>&1; then
    [ -n "$(docker network ls -q --filter "label=$LABEL" --filter name='^atc$')" ] || die "a network named atc exists but is not ours"
  else
    docker network create --label "$LABEL" atc >/dev/null
  fi
  for v in atc-server-data atc-mysql-data atc-client-tmp atc-client-cfg; do
    docker volume create --label "$LABEL" "$v" >/dev/null
  done
  # Fresh named volumes are root-owned; pmm-agent runs as uid 1002 and must write to both.
  docker run --rm --label "$LABEL" -v atc-client-tmp:/a -v atc-client-cfg:/b alpine:3.22 \
    chown 1002:1002 /a /b
  "${RUN[@]}" --name atc-server --network atc --cpus 4 --memory 8g -p 127.0.0.1:18443:8443 \
    -e GF_SECURITY_ADMIN_PASSWORD="$PMM_PASS" -v atc-server-data:/srv "$SERVER_IMG" >/dev/null
  # Holds the network namespace so MySQL and the client can restart independently.
  "${RUN[@]}" --name atc-net --network atc --entrypoint sleep "$CLIENT_IMG" infinity >/dev/null
  "${RUN[@]}" --name atc-mysql --network container:atc-net --cpus 2 --memory 2g \
    -e MYSQL_ROOT_PASSWORD="$MYSQL_ROOT_PASS" -e MYSQL_ROOT_HOST=% -e MYSQL_DATABASE=sbtest \
    -v atc-mysql-data:/var/lib/mysql "$MYSQL_IMG" --innodb-buffer-pool-size=512M >/dev/null
  wait_for "PMM Server" 300 docker exec atc-server curl -fsk https://127.0.0.1:8443/v1/server/readyz
  wait_for "MySQL" 180 mysql_root -e "SELECT 1"
  sleep 5; wait_for "MySQL after its init restart" 60 mysql_root -e "SELECT 1"
  mysql_root <<SQL
CREATE USER IF NOT EXISTS 'pmm'@'%' IDENTIFIED BY '$MYSQL_PMM_PASS' WITH MAX_USER_CONNECTIONS 10;
GRANT SELECT, PROCESS, REPLICATION CLIENT, RELOAD, BACKUP_ADMIN ON *.* TO 'pmm'@'%';
CREATE USER IF NOT EXISTS 'sbtest'@'%' IDENTIFIED BY '$MYSQL_SBTEST_PASS';
GRANT ALL ON sbtest.* TO 'sbtest'@'%';
SQL
  start_client "$client_img" "${atc_env[@]}"
  build_tool
  echo "lab is up; waiting 40 s for the first scrapes"; sleep 40
}

down() {
  docker ps -aq --filter "label=$LABEL" | xargs -r docker rm -fv >/dev/null
  docker volume ls -q --filter "label=$LABEL" | xargs -r docker volume rm >/dev/null
  docker network ls -q --filter "label=$LABEL" | xargs -r docker network rm >/dev/null
  echo "lab removed"
}

# Imports the three Incident Capture dashboards into PMM's Grafana (folder "Incident Capture").
dashboards() {
  load_env
  command -v python3 >/dev/null || die "dashboards needs python3 on the host"
  GRAFANA_USER=admin GRAFANA_PASSWORD="$PMM_PASS" GRAFANA_INSECURE=1 \
    ../agent/agents/atc/dashboards/import.sh https://127.0.0.1:18443/graph
}

# Prints where to log in. The password stays in .env and is shown only on request (judges' own machine).
login() {
  load_env
  echo "PMM: https://127.0.0.1:18443  user: admin  password: in incident-capture/.env (PMM_PASS)"
  [ "${1:-}" = --show ] && echo "password: $PMM_PASS"
  return 0
}

status() { docker ps -a --filter "label=$LABEL" --format 'table {{.Names}}\t{{.Status}}'; }

build_tool() { docker build -q -t atc-tool:dev -f lab/tool.Dockerfile lab >/dev/null; }
ensure_tool() { docker image inspect atc-tool:dev >/dev/null 2>&1 || build_tool; }

# Only what the tool needs is mounted: no .env, no .git, no lab/.
MOUNTS=(-v "$PWD/nvr:/work/nvr:ro" -v "$PWD/spike:/work/spike:ro" -v "$PWD/tests:/work/tests:ro"
        -v "$PWD/pytest.ini:/work/pytest.ini:ro" -v "$PWD/results:/work/results"
        -v "$PWD/../agent/agents/atc/engine/mysql/testdata/golden-round3.json.gz:/work/golden-mysql/golden-round3.json.gz:ro"
        -v "$PWD/../agent/agents/atc/engine/mysql/testdata/golden-gates.json.gz:/work/golden-mysql/golden-gates.json.gz:ro"
        -v "$PWD/../agent/agents/atc/engine/postgresql/sampler:/work/pg-sampler-go:ro"
        -v "$PWD/lab/pg:/work/lab-pg:ro")  # round-3 goldens, read-only
prep_results() { mkdir -p results; chmod 2775 results; }

# No lab, no shared namespaces: for unit tests of the spike code. Runs as the host user.
unit() {
  ensure_tool; prep_results
  docker run --rm --label "$LABEL" --user "$(id -u):$(id -g)" "${MOUNTS[@]}" atc-tool:dev "$@"
}

# Runs as uid 1002 (owner of the 0600 scrape config) with the host gid, so no extra
# capability is needed. The repo is read-only except results/, which is a setgid,
# group-writable directory (files get the host gid and umask 002), so the host user
# can edit and delete what the tool writes.
tool() {
  load_env; ensure_tool; prep_results
  docker container inspect atc-client >/dev/null 2>&1 || die "no such container: atc-client"
  docker run --rm --label "$LABEL" --user "1002:$(id -g)" \
    --network container:atc-net --pid container:atc-client \
    "${MOUNTS[@]}" -v atc-client-tmp:/pmm-tmp:ro -v atc-client-cfg:/pmm-cfg:ro \
    -e PMM_URL=https://atc-server:8443 -e PMM_USER=admin -e PMM_PASS -e MYSQL_PMM_PASS -e MYSQL_ROOT_PASS \
    atc-tool:dev "$@"
}


# --- load and faults (sysbench and lock sessions run in labelled containers) ---

SYSBENCH_IMG=perconalab/sysbench@sha256:f45deecdad67dd55c759353e685fd202b0fb133cbc74fba86402979c5ae0beaf
SB_THREADS=32

ours() {  # name -> container id, only if it carries our label
  docker ps -aq --filter "label=$LABEL" --filter "name=^/$1\$"
}
rm_ours() { local id; id=$(ours "$1"); [ -z "$id" ] || docker rm -fv "$id" >/dev/null; }

# sysbench container; args: name ("" = foreground, auto-removed), then sysbench arguments.
# The password goes through a config file, not the command line.
sb() {
  local name=$1 run=(docker run --rm -i); shift
  [ -z "$name" ] || run=(docker run -d --name "$name")
  "${run[@]}" --label "$LABEL" --network container:atc-net --cpus 2 -e MYSQL_SBTEST_PASS "$SYSBENCH_IMG" \
    sh -c 'umask 077; printf "mysql-password=%s\n" "$MYSQL_SBTEST_PASS" > /tmp/sb.cnf; exec sysbench --config-file=/tmp/sb.cnf "$@"' -- \
    oltp_read_write --db-driver=mysql --mysql-host=127.0.0.1 --mysql-port=3306 --mysql-user=sbtest --mysql-db=sbtest --mysql-ssl=REQUIRED \
    --tables=10 --table-size=100000 "$@"
}

prepare_tables() {
  local have
  have=$(mysql_root -N -e "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema='sbtest' AND table_name LIKE 'sbtest%'" 2>/dev/null || echo 0)
  if [ "$have" -lt 10 ]; then
    sb "" --threads=4 prepare >&2
    mysql_root -N -e "ANALYZE TABLE sbtest.sbtest1" >/dev/null 2>&1 || true
  fi
}

measure_max_rate() {
  prepare_tables
  local out tps
  out=$(sb "" --threads="$SB_THREADS" --time=60 --report-interval=10 --percentile=99 run 2>&1) || { echo "$out" | tail -3 >&2; die "sysbench max-rate run failed"; }
  tps=$(echo "$out" | sed -nE 's/^ *transactions: +[0-9]+ +\(([0-9.]+) per sec.*/\1/p')
  [ -n "$tps" ] || die "could not read the sysbench rate"
  mkdir -p results
  printf '{"tps": %s, "threads": %s, "tables": 10, "table_size": 100000, "seconds": 60, "workload": "oltp_read_write", "measured_at": "%s", "host_load_at_measure": "%s", "note": "unrelated benchmarks share this host; indicative"}\n' \
    "$tps" "$SB_THREADS" "$(date -u +%FT%TZ)" "$(cut -d' ' -f1-3 /proc/loadavg)" > results/max_rate.json
}

load_start() {  # percent of measured max; detached in container atc-load until load_stop
  local pct=$1 tps rate
  [[ "$pct" =~ ^[0-9]+$ ]] && [ "$pct" -ge 1 ] && [ "$pct" -le 100 ] || { echo "load needs a percent between 1 and 100" >&2; return 1; }
  prepare_tables
  [ -f results/max_rate.json ] || measure_max_rate
  tps=$(sed -nE 's/.*"tps": ([0-9.]+).*/\1/p' results/max_rate.json)
  rate=$(awk -v t="$tps" -v p="$pct" 'BEGIN{r=int(t*p/100+0.5); print (r<1)?1:r}')
  rm_ours atc-load
  sb atc-load --rate="$rate" --threads="$SB_THREADS" --time=86400 --report-interval=1 --percentile=99 run >/dev/null
  sleep 3
  [ -n "$(docker ps -q --filter "label=$LABEL" --filter name='^/atc-load$')" ] || { docker logs atc-load 2>&1 | tail -3 >&2; return 1; }
  echo "load $pct percent = $rate tps"
}
load_stop() { rm_ours atc-load; echo stopped; }
load_rate_start() {  # absolute open-loop rate in tps (design spec section 17); detached in atc-load until load_stop
  local rate=$1
  [[ "$rate" =~ ^[0-9]+$ ]] && [ "$rate" -ge 1 ] || { echo "load_rate needs a positive whole tps" >&2; return 1; }
  prepare_tables
  rm_ours atc-load
  sb atc-load --rate="$rate" --threads="$SB_THREADS" --time=86400 --report-interval=1 --percentile=99 run >/dev/null
  sleep 3
  [ -n "$(docker ps -q --filter "label=$LABEL" --filter name='^/atc-load$')" ] || { docker logs atc-load 2>&1 | tail -3 >&2; return 1; }
  echo "load $rate tps"
}
# Median and p90 of the per-second p99 (ms) and the mean achieved tps of the running load; the first 10 reports are left out.
load_stats() {
  local id; id=$(ours atc-load); [ -n "$id" ] || { echo "no load container" >&2; return 1; }
  docker logs "$id" 2>&1 | sed -nE 's/.*tps: ([0-9.]+).*lat \(ms,99%\): ([0-9.]+).*/\1 \2/p' | tail -n +11 |
    awk '{t+=$1; p[NR]=$2} END{ if (!NR) exit 1; n=asort(p); printf "median=%s p90=%s tps=%.1f n=%d\n", p[int((n+1)/2)], p[int(n*0.9+0.5)], t/NR, NR }'
}
# Median of sysbench's per-second p99 (ms) over the reports of the running load; the first 10 (ramp-up) are left out.
load_p99() {
  local id; id=$(ours atc-load); [ -n "$id" ] || { echo "no load container" >&2; return 1; }
  docker logs "$id" 2>&1 | sed -nE 's/.*lat \(ms,99%\): ([0-9.]+).*/\1/p' | tail -n +11 | sort -n |
    awk '{a[NR]=$1} END{ if (!NR) exit 1; m=(NR%2)?a[(NR+1)/2]:(a[NR/2]+a[NR/2+1])/2; printf "median=%s n=%d\n", m, NR }'
}

load() {
  load_env
  case "${1:-}" in
    max) measure_max_rate; cat results/max_rate.json ;;
    stop) load_stop ;;
    *) load_start "${1:-}" ;;
  esac
}

# lock: many sbtest sessions waiting on one row; conn: many idle connections; plan: a few sessions looping an
# unindexed full scan. The number is capped by max_connections (never raised) inside the container; it prints what it used.
fault_count() { case "$1" in plan) echo "${2:-8}" ;; *) echo "${2:-200}" ;; esac; }  # kind, [sessions]
fault_start() {  # kind, count
  local kind=$1 n=$2
  rm_ours atc-fault
  ensure_tool
  docker run -d --name atc-fault --label "$LABEL" --network container:atc-net --user "$(id -u):$(id -g)" \
    -e MYSQL_SBTEST_PASS -v "$PWD/spike:/work/spike:ro" atc-tool:dev python -m spike.scenarios fault "$kind" "$n" >/dev/null
  sleep 4
  docker logs atc-fault 2>&1 | tail -2
  [ -n "$(docker ps -q --filter "label=$LABEL" --filter name='^/atc-fault$')" ] || return 1
}

fault() {
  load_env
  case "${1:-}" in
    lock|conn|plan) fault_start "$1" "$(fault_count "$1" "${2:-}")" ;;
    none) rm_ours atc-fault; echo stopped ;;
    *) die "usage: lab/lab.sh fault lock|conn|plan|none [sessions]" ;;
  esac
}

# Only containers that carry our label and whose main process is the expected one may be stopped.
verified() {  # container, required text in its main command; prints the id
  local id cmd pid
  id=$(ours "$1")
  [ -n "$id" ] || { echo "$1 is not one of our containers" >&2; return 1; }
  pid=$(docker inspect --format '{{.State.Pid}}' "$id") || return 1
  cmd=$(docker top "$id" -eo pid,args | awk -v p="$pid" '$1 == p') || return 1
  case "$cmd" in *"$2"*) ;; *) echo "$1 main process is '$cmd', expected $2" >&2; return 1 ;; esac
  echo "$id"
}

# Callers run this inside a condition, where set -e is off: every step must be chained with &&.
stop_container() {  # container, required command, then the docker command that stops it
  local id
  id=$(verified "$1" "$2") && shift 2 && "$@" "$id" >/dev/null &&
    [ "$(docker inspect --format '{{.State.Running}}' "$id")" = false ]
}
start_container() { local id; id=$(ours "$1") && [ -n "$id" ] && docker start "$id" >/dev/null; }

code_id() {  # what the tool container cannot see: lab.sh, the Dockerfile and the tool image
  local files image
  files=$(cat lab/lab.sh lab/tool.Dockerfile | sha256sum | cut -c1-16) &&
    image=$(docker image inspect --format '{{.Id}}' atc-tool:dev) && [ -n "$image" ] && echo "$files $image"
}

# Not the container: the tool container shares atc-client's PID namespace, and restarting the container would kill it.
# pmm-agent-entrypoint (sidecar mode) starts a new pmm-agent when this one ends; its exporters die with it and come back.
agent_pid() {  # container id; pid of `pmm-agent run`, matched at the start of its command line (never the searching shell)
  docker exec "$1" sh -c 'for d in /proc/[0-9]*; do c=$(tr "\0" " " <"$d/cmdline" 2>/dev/null); case "$c" in "pmm-agent run"*) echo "${d#/proc/}"; break;; esac; done'
}
agent_restart() {  # every step is chained: callers run this where set -e is off
  local id old new waited=0
  id=$(verified atc-client pmm-agent-entrypoint) || return 1
  old=$(agent_pid "$id") && [ -n "$old" ] || { echo "no pmm-agent process found" >&2; return 1; }
  # atc-client has no kill binary, only the shell builtin; the pid is an argument, never part of the script.
  docker exec "$id" sh -c 'kill -TERM "$0"' "$old" || return 1
  while [ "$waited" -lt "${AGENT_WAIT_S:-60}" ]; do
    new=$(agent_pid "$id") || new=
    [ -n "$new" ] && [ "$new" != "$old" ] && { echo restarted; return 0; }
    sleep "${AGENT_POLL_S:-2}"; waited=$((waited + ${AGENT_POLL_S:-2}))
  done
  echo "pmm-agent did not come back with a new pid" >&2; return 1
}

# Requests come from the tool container through files; only these words are accepted.
broker_handle() {  # words of one request
  case "${1:-}" in
    load) [[ "${2:-}" =~ ^[0-9]+$ ]] && load_start "$2" ;;
    load_stop) load_stop ;;
    loadp99) load_p99 ;;
    load_rate) load_rate_start "${2:-}" ;;
    loadstats) load_stats ;;
    load_running) [ -n "$(docker ps -q --filter "label=$LABEL" --filter name='^/atc-load$')" ] && echo running ;;
    fault) case "${2:-}" in lock|conn|plan) fault_start "$2" "$(fault_count "$2" "${3:-}")" ;; none) rm_ours atc-fault; echo stopped ;; *) return 1 ;; esac ;;
    context) echo $(( $(docker ps -q | wc -l) - $(docker ps -q --filter "label=$LABEL" | wc -l) )) ;;
    code) code_id ;;
    mysql) case "${2:-}" in kill) stop_container atc-mysql mysqld docker kill -s KILL && echo killed ;; start) start_container atc-mysql && echo started ;; *) return 1 ;; esac ;;
    server) case "${2:-}" in stop) stop_container atc-server supervisord docker stop -t 10 && echo stopped ;; start) start_container atc-server && echo started ;; *) return 1 ;; esac ;;
    agent) case "${2:-}" in restart) agent_restart ;; *) return 1 ;; esac ;;
    atcdir) docker exec atc-client sh -c 'test -e /usr/local/percona/pmm/data/atc && echo exists || echo absent' ;;
    pg) shift; pg_request "$@" ;;
    *) echo "unknown request" >&2; return 1 ;;
  esac
}

quick_cleanup() {
  rm_ours atc-load; rm_ours atc-fault
  local id
  for n in atc-mysql atc-server; do id=$(ours "$n"); [ -z "$id" ] || docker start "$id" >/dev/null || true; done
  # PostgreSQL only after a pg request in this run: a MySQL run leaves the PostgreSQL lab as it is.
  if [ -n "${PG_SERVED:-}" ]; then
    rm_ours atc-pg-load
    id=$(ours atc-pg); [ -z "$id" ] || docker start "$id" >/dev/null || true
    [ -z "$(ours atc-pg-fault)" ] || ( pg_fault_stop ) || true
  fi
  # PMM's own vmagent may have been stopped by db_time_estimate if the tool died in between.
  docker exec atc-client sh -c 'for d in /proc/[0-9]*; do c=$(tr "\0" " " <"$d/cmdline" 2>/dev/null); case "$c" in "/usr/local/percona/pmm/exporters/vmagent "*) kill -CONT "${d#/proc/}" 2>/dev/null;; esac; done' || true
}

# Answers one request file; a pg request sets PG_SERVED for quick_cleanup. Runs in with_broker's shell, not a subshell.
broker_serve() {  # request file
  local f=$1 words status text
  words=$(cat "$f")
  [ "${words%% *}" != pg ] || PG_SERVED=1
  # shellcheck disable=SC2086
  if text=$(broker_handle $words 2>&1); then status=ok; else status=err; fi
  printf '%s %s\n' "$status" "$(echo "$text" | tail -3 | tr '\n' ' ')" > "$f.tmp"
  mv "$f.tmp" "${f%.req}.res"; rm -f "$f"
}

# Runs a spike module (scenarios or stage2) in the tool container and answers its requests until it ends.
with_broker() {  # module, then its arguments
  local module=$1; shift
  load_env
  local root free need=$((20 * 1024 * 1024 * 1024)) dir=results/scratch/ctl pid f
  PG_SERVED=
  root=$(docker info --format '{{.DockerRootDir}}'); free=$(df -B1 --output=avail "$root" | tail -1 | tr -dc 0-9)
  [ "$free" -ge "$need" ] || die "less than 20 GiB free on $root"
  free=$(df -B1 --output=avail . | tail -1 | tr -dc 0-9); [ "$free" -ge "$need" ] || die "less than 20 GiB free here"
  mkdir -p "$dir"; rm -f "$dir"/*.req "$dir"/*.res "$dir"/*.tmp
  trap quick_cleanup EXIT
  tool python -m "spike.$module" "$@" &
  pid=$!
  while kill -0 "$pid" 2>/dev/null; do
    for f in "$dir"/*.req; do
      [ -e "$f" ] || continue
      broker_serve "$f"
    done
    sleep 0.3
  done
  wait "$pid"
}
quick() { with_broker scenarios quick "$@"; }
retest() { with_broker scenarios retest "$@"; }
overhead() { with_broker scenarios overhead "$@"; }
calibrate() { with_broker scenarios calibrate "$@"; }
stage2() { with_broker stage2 "$@"; }

# Round 4's 24 h check (ruling R6): starts of each policy over <from>..<to> (Unix seconds or ISO-8601 UTC).
starts() {
  [ $# -eq 2 ] || die "usage: lab/lab.sh starts <from> <to>"
  tool python -m spike.starts "$1" "$2"
}

# Dashboard demo (lab/demo.sh): light load, then MySQL (lock, plan, conn) or PostgreSQL (pg:<kind>) faults one at a time;
# its log feeds demo-report.
demo() { [ -f .env ] || die "no .env; run 'lab/lab.sh up' first"; exec lab/demo.sh "$@"; }
demo_report() {  # [log]; default: the newest results/demo/demo-*.log
  local log=${1:-}
  [ -n "$log" ] || log=$(ls -1t results/demo/demo-*.log 2>/dev/null | head -1)
  [ -n "$log" ] && [ -f "$log" ] || die "usage: lab/lab.sh demo-report [results/demo/demo-<stamp>.log]"
  [ "$(realpath "$(dirname "$log")")" = "$(realpath results/demo)" ] || die "the log must be in results/demo/"
  tool python -m spike.demo_report "results/demo/$(basename "$log")"
}

# --- PostgreSQL: primary atc-pg (5432) and streaming replica atc-pg-replica (5433) in atc-net's namespace, pgbench
# load in atc-pg-load and self-ending faults (lab/pg/fault.sh) in atc-pg-fault. Load and faults run as user app,
# because the sampler leaves out its own user's (pmm) sessions. Passwords reach containers only by environment name. ---

PG_IMG=percona/percona-distribution-postgresql:17@sha256:96ad7aafb3e3e231a6ba3bb33c4e4343442c82cee59b275ad8f21a3e0253aa1b  # 17.12.1
PG_FLAGS=(-c shared_preload_libraries=pg_stat_statements -c compute_query_id=on -c max_connections=100)
PG_CLIENTS=16
PG_SCALE=10
PG_FAULT_USAGE="usage: lab/lab.sh pg fault lock|conn|plan|idle_xact|temp|replica|none [n]"
PG_USAGE="usage: lab/lab.sh pg up|down|max|load <percent>|load stop|fault <kind> [n]"

usage2() { echo "$*" >&2; exit 2; }

add_env() {  # appends a generated value for each variable .env lacks; the others stay as they are
  ( umask 077
    for v in "$@"; do grep -q "^$v=" .env || echo "$v=$(openssl rand -hex 12)" >> .env; done )
}

pg_root() {  # container, port, then psql arguments; superuser over loopback; stdin is passed only for -f -
  local c=$1 port=$2 in=(); shift 2
  [ "${*: -2}" != "-f -" ] || in=(-i)
  PGPASSWORD=$PG_ROOT_PASS docker exec "${in[@]}" -e PGPASSWORD "$c" psql -X -q -v ON_ERROR_STOP=1 -U postgres -h 127.0.0.1 -p "$port" "$@"
}
pg_running() { docker ps -q --filter "label=$LABEL" --filter "name=^/$1\$"; }
pg_alive() {  # container that must still be running a few seconds after its start
  [ -n "$(pg_running "$1")" ] && return 0
  docker logs "$1" 2>&1 | tail -3 >&2
  echo "error: $1 is not running" >&2; return 1
}
pg_ready() { pg_root "$1" "$2" -tAc 'SELECT 1'; }
pg_streaming() { [ "$(pg_root atc-pg-replica 5433 -tAc 'SELECT status FROM pg_stat_wal_receiver')" = streaming ]; }

add_pg() {  # service name, port; the password goes to pmm-admin through the exec environment
  docker exec atc-client pmm-admin list 2>/dev/null | grep -q " $1 " && return 0
  docker exec -e PG_PMM_PASS atc-client sh -c \
    'exec pmm-admin add postgresql --username=pmm --password="$PG_PMM_PASS" --host=127.0.0.1 --port="$1" --service-name="$0"' "$1" "$2"
}

pg_up() {
  add_env PG_ROOT_PASS PG_PMM_PASS PG_APP_PASS PG_REPL_PASS; load_env
  [ -n "$(ours atc-net)" ] && [ -n "$(ours atc-client)" ] || die "the lab is not up; run 'lab/lab.sh up' first"
  for v in atc-pg-data atc-pg-replica-data; do docker volume create --label "$LABEL" "$v" >/dev/null; done
  [ -n "$(ours atc-pg)" ] ||
    POSTGRES_PASSWORD=$PG_ROOT_PASS "${RUN[@]}" --name atc-pg --network container:atc-net --cpus 2 --memory 2g \
      -e POSTGRES_PASSWORD -v atc-pg-data:/data/db "$PG_IMG" "${PG_FLAGS[@]}" >/dev/null
  # Ready over TCP only once the entrypoint's init server (socket only) has stopped.
  wait_for "PostgreSQL" 180 pg_ready atc-pg 5432
  PGPASSWORD=$PG_ROOT_PASS docker exec -i -e PGPASSWORD -e PG_PMM_PASS -e PG_APP_PASS -e PG_REPL_PASS atc-pg \
    psql -X -q -U postgres -h 127.0.0.1 -d postgres -f - < lab/pg/init.sql >/dev/null
  [ -n "$(ours atc-pg-replica)" ] ||
    PGPASSWORD=$PG_REPL_PASS "${RUN[@]}" --name atc-pg-replica --network container:atc-net --cpus 1 --memory 1g \
      -e PGPASSWORD -v atc-pg-replica-data:/data/db --entrypoint bash "$PG_IMG" -c \
      '[ -s "$PGDATA/PG_VERSION" ] || pg_basebackup -h 127.0.0.1 -p 5432 -U replicator -D "$PGDATA" -R -X stream || exit 1
       chmod 0700 "$PGDATA" && exec postgres "$@"' replica -c port=5433 "${PG_FLAGS[@]}" >/dev/null
  wait_for "the PostgreSQL replica to stream" 180 pg_streaming
  wait_for "PostgreSQL registration" 120 add_pg lab-pg-1 5432
  wait_for "PostgreSQL replica registration" 120 add_pg lab-pg-replica-1 5433
  echo "PostgreSQL is up; waiting 40 s for the first scrapes"; sleep 40
}

pg_down() {  # only the PostgreSQL containers and volumes; PMM keeps the rest of the lab
  local id
  load_env
  id=$(ours atc-client)
  if [ -n "$id" ]; then
    for s in lab-pg-replica-1 lab-pg-1; do
      docker exec "$id" pmm-admin remove postgresql "$s" >/dev/null 2>&1 || echo "note: $s was not registered" >&2
    done
  fi
  for c in atc-pg-fault atc-pg-load atc-pg-replica atc-pg; do rm_ours "$c"; done
  for v in atc-pg-replica-data atc-pg-data; do
    docker volume ls -q --filter "label=$LABEL" --filter "name=^$v\$" | xargs -r docker volume rm >/dev/null
  done
  echo "PostgreSQL removed"
}

# pgbench as app; args: name ("" = foreground, auto-removed), then pgbench arguments.
pgb() {
  local name=$1 run=(docker run --rm -i); shift
  [ -z "$name" ] || run=(docker run -d --name "$name")
  PGPASSWORD=$PG_APP_PASS "${run[@]}" --label "$LABEL" --network container:atc-net --cpus 2 \
    -e PGPASSWORD -e PGHOST=127.0.0.1 -e PGPORT=5432 -e PGUSER=app -e PGDATABASE=app \
    --entrypoint pgbench "$PG_IMG" "$@"
}

pg_prepare() {
  [ -n "$(ours atc-pg)" ] || die "no atc-pg; run 'lab/lab.sh pg up' first"
  [ "$(pg_root atc-pg 5432 -d app -tAc "SELECT to_regclass('public.pgbench_accounts') IS NOT NULL")" = t ] ||
    pgb "" -i -q -s "$PG_SCALE" >&2
}

pg_measure_max_rate() {
  pg_prepare
  local out tps
  out=$(pgb "" -n -c "$PG_CLIENTS" -j 4 -T 60 -P 10 2>&1) || { echo "$out" | tail -3 >&2; die "pgbench max-rate run failed"; }
  tps=$(echo "$out" | sed -nE 's/^tps = ([0-9.]+) .*/\1/p' | head -1)
  [ -n "$tps" ] || die "could not read the pgbench rate"
  mkdir -p results
  printf '{"tps": %s, "clients": %s, "scale": %s, "seconds": 60, "workload": "tpcb-like", "measured_at": "%s", "host_load_at_measure": "%s", "note": "unrelated benchmarks share this host; indicative"}\n' \
    "$tps" "$PG_CLIENTS" "$PG_SCALE" "$(date -u +%FT%TZ)" "$(cut -d' ' -f1-3 /proc/loadavg)" > results/pg_max_rate.json
}

pg_load_start() {  # percent of the measured max; detached in container atc-pg-load until pg load stop
  local pct=$1 tps rate
  [[ "$pct" =~ ^[0-9]+$ ]] && [ "$pct" -ge 1 ] && [ "$pct" -le 100 ] || usage2 "$PG_USAGE"
  pg_prepare
  [ -f results/pg_max_rate.json ] || pg_measure_max_rate
  tps=$(sed -nE 's/.*"tps": ([0-9.]+).*/\1/p' results/pg_max_rate.json)
  rate=$(awk -v t="$tps" -v p="$pct" 'BEGIN{r=int(t*p/100+0.5); print (r<1)?1:r}')
  rm_ours atc-pg-load
  pgb atc-pg-load -n -c "$PG_CLIENTS" -j 4 -R "$rate" -T 86400 -P 1 >/dev/null
  sleep 3
  pg_alive atc-pg-load || return 1
  echo "pg load $pct percent = $rate tps"
}

# A stopped plan fault has its pkey back and a stopped replica fault its replay running, even after a kill.
pg_repair_pkey() { pg_root atc-pg 5432 -d app -v lock_timeout=10s -f - < lab/pg/repair.sql; }
pg_repair() {
  [ -z "$(ours atc-pg)" ] || wait_for "pgbench_accounts_pkey" 60 pg_repair_pkey
  [ -z "$(ours atc-pg-replica)" ] || pg_root atc-pg-replica 5433 -d postgres -tAc 'SELECT pg_wal_replay_resume()' >/dev/null ||
    echo "warning: could not resume replay on atc-pg-replica" >&2
}

# docker stop first: fault.sh ends its sessions and undoes the fault on SIGTERM; pg_repair covers a kill.
pg_fault_stop() {
  local id; id=$(ours atc-pg-fault)
  [ -z "$id" ] || { docker stop -t 90 "$id" >/dev/null; docker rm -fv "$id" >/dev/null; }
  pg_repair
}

pg_fault_start() {  # kind, n (0 = the fault's default)
  local kind=$1 n=$2 root=()
  [ -n "$(ours atc-pg)" ] || die "no atc-pg; run 'lab/lab.sh pg up' first"
  pg_fault_stop
  [ "$kind" != plan ] || [ -n "$(pg_running atc-pg-load)" ] || echo "note: plan shows only with 'lab/lab.sh pg load' running" >&2
  [ "$kind" != replica ] || { [ -n "$(ours atc-pg-replica)" ] || die "no atc-pg-replica"; root=(-e PG_ROOT_PASS); }
  PGPASSWORD=$PG_APP_PASS docker run -d --name atc-pg-fault --label "$LABEL" --network container:atc-net --cpus 1 --memory 1g \
    -e PGPASSWORD -e PGHOST=127.0.0.1 -e PGPORT=5432 -e PGUSER=app -e PGDATABASE=app "${root[@]}" \
    -v "$PWD/lab/pg:/lab-pg:ro" --entrypoint bash "$PG_IMG" /lab-pg/fault.sh "$kind" "$n" >/dev/null
  sleep 4
  docker logs atc-pg-fault 2>&1 | tail -2
  pg_alive atc-pg-fault
}

pg_fault() {
  local kind=${1:-} n=${2:-0}
  case "$kind" in lock|conn|plan|idle_xact|temp|replica|none) ;; *) usage2 "$PG_FAULT_USAGE" ;; esac
  [ $# -le 2 ] && [[ "$n" =~ ^[0-9]+$ ]] && [ "$n" -le 200 ] && { [ -z "${2:-}" ] || [ "$n" -ge 1 ]; } || usage2 "$PG_FAULT_USAGE"
  load_env
  if [ "$kind" = none ]; then pg_fault_stop; echo stopped; else pg_fault_start "$kind" "$n"; fi
}

# The PostgreSQL words stage2 may send through the broker; creating or removing the services stays with the host user.
pg_request() {  # fault <kind> [n] | load <percent>|stop | kill | start
  case "${1:-}" in
    fault) case "${2:-}" in lock|conn|plan|idle_xact|temp|replica|none) shift; pg_fault "$@" ;; *) return 1 ;; esac ;;
    load) case "${2:-}" in stop) rm_ours atc-pg-load; echo stopped ;; *) [ $# -eq 2 ] && [[ "$2" =~ ^[0-9]+$ ]] && pg_load_start "$2" ;; esac ;;
    kill) [ $# -eq 1 ] && stop_container atc-pg postgres docker kill -s KILL && echo killed ;;
    start) [ $# -eq 1 ] && start_container atc-pg && echo started ;;
    *) return 1 ;;
  esac
}

pg() {
  case "${1:-}" in
    up) pg_up ;;
    down) pg_down ;;
    max) load_env; pg_measure_max_rate; cat results/pg_max_rate.json ;;
    load)
      case "${2:-}" in
        stop) load_env; rm_ours atc-pg-load; echo stopped ;;
        *) load_env; pg_load_start "${2:-}" ;;
      esac ;;
    fault) shift; pg_fault "$@" ;;
    *) usage2 "$PG_USAGE" ;;
  esac
}

case "${1:-}" in
  up) shift; up "$@" ;;
  down|status|dashboards) "$1" ;;
  login) shift; login "$@" ;;
  client-image) client_image ;;
  client) shift; client "$@" ;;
  tool) shift; tool "$@" ;;
  unit) shift; unit "$@" ;;
  load) shift; load "$@" ;;
  fault) shift; fault "$@" ;;
  pg) shift; pg "$@" ;;
  quick) shift; quick "$@" ;;
  stage2) shift; stage2 "$@" ;;
  starts) shift; starts "$@" ;;
  demo) shift; demo "$@" ;;
  demo-report) shift; demo_report "$@" ;;
  retest) shift; retest "$@" ;;
  overhead) shift; overhead "$@" ;;
  calibrate) shift; calibrate "$@" ;;
  *) die "usage: lab/lab.sh up [--atc MODE]|down|status|dashboards|login [--show]|client-image|client --atc MODE|tool <command>|unit <command>|load <percent>|max|stop|fault lock|conn|plan|none [sessions]|pg up|down|max|load <percent>|load stop|fault <kind> [n]|demo [lock|plan|conn|pg:<kind>...]|demo-report [log]|quick [scenario...]|stage2 [scenario...]|starts <from> <to>|retest [scenario...]|overhead [30|70|lock...] [--pairs N] [--minutes M]|calibrate --closed-loop-tps T" ;;
esac
