#!/bin/bash
# Build and test the Incident Capture pmm-agent in a Go 1.27.4 container (no local Go needed).
#   build.sh test [pkg...] [-- go test flags]   go test -race -p 1 (default ./agent/agents/atc/...)
#   build.sh build                               bin/pmm-agent (linux/amd64)
#   build.sh mysql up|down                       Percona Server 8.4 for tests on 127.0.0.1:33306
#   build.sh postgres up [--replica]|down        Percona Distribution for PostgreSQL 17 for tests on 127.0.0.1:35432,
#                                                with --replica a streaming standby on 127.0.0.1:35433
#   build.sh download                            the prebuilt bin/pmm-agent from the fork's release, checked by sha256
#   build.sh package                             dist/ tarball of bin/pmm-agent, dashboards and INSTALL.md for a release
#   build.sh vmagent                             bin/vmagent from the pmm-client 3.11.0 image (ATC_TEST_VMAGENT)
# Every container is labelled atc-lab; the docker socket is never mounted.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
repo=$(cd "$here/.." && pwd)   # the pmm repository this folder lives in
label=atc-lab
go_img=golang:1.27.4
mysql_img=percona/percona-server:8.4
pg_img=percona/percona-distribution-postgresql:17
envfile=$here/.build.env

secret() {
  if [ ! -f "$envfile" ]; then
    umask 077
    printf 'ATC_TEST_MYSQL_PASS=%s\n' "$(head -c 18 /dev/urandom | base64 | tr -dc 'A-Za-z0-9')" > "$envfile"
  fi
  if ! grep -q '^ATC_TEST_PG_PASS=' "$envfile"; then
    printf 'ATC_TEST_PG_PASS=%s\n' "$(head -c 18 /dev/urandom | base64 | tr -dc 'A-Za-z0-9')" >> "$envfile"
  fi
  # shellcheck disable=SC1090
  . "$envfile"
}

gorun() {
  mkdir -p "$here/bin"
  secret
  docker volume create --label "$label" atc-gomod >/dev/null
  docker volume create --label "$label" atc-gocache >/dev/null
  local replica_dsn=
  if [ -n "$(docker ps -q -f name='^atc-gotest-pg-replica$')" ]; then
    replica_dsn="postgres://pmm:${ATC_TEST_PG_PASS}@127.0.0.1:35433/postgres?sslmode=disable"
  fi
  docker run --rm --label "$label" --network host --user "$(id -u):$(id -g)" \
    -e HOME=/tmp -e GOMODCACHE=/gomod -e GOCACHE=/gocache -e GOFLAGS=-mod=mod -e GOTOOLCHAIN=local \
    -e ATC_TEST_MYSQL_DSN="root:${ATC_TEST_MYSQL_PASS}@tcp(127.0.0.1:33306)/" \
    -e ATC_TEST_PG_DSN="postgres://pmm:${ATC_TEST_PG_PASS}@127.0.0.1:35432/postgres?sslmode=disable" \
    -e ATC_TEST_PG_REPLICA_DSN="$replica_dsn" \
    -v "$here/bin:/bin-atc:ro" -e ATC_TEST_VMAGENT=/bin-atc/vmagent \
    -v atc-gomod:/gomod -v atc-gocache:/gocache -v "$repo:/src" -w /src "$go_img" "$@"
}

fix_volumes() {  # fresh named volumes are root-owned
  docker volume create --label "$label" atc-gomod >/dev/null
  docker volume create --label "$label" atc-gocache >/dev/null
  local replica_dsn=
  if [ -n "$(docker ps -q -f name='^atc-gotest-pg-replica$')" ]; then
    replica_dsn="postgres://pmm:${ATC_TEST_PG_PASS}@127.0.0.1:35433/postgres?sslmode=disable"
  fi
  docker run --rm --label "$label" -v atc-gomod:/a -v atc-gocache:/b alpine:3.22 chown "$(id -u):$(id -g)" /a /b
}

cmd=${1:-}; shift || true
case "$cmd" in
  test)
    fix_volumes
    pkgs=(); flags=()
    while [ $# -gt 0 ]; do [ "$1" = "--" ] && { shift; flags=("$@"); break; }; pkgs+=("$1"); shift; done
    [ ${#pkgs[@]} -gt 0 ] || pkgs=(./agent/agents/atc/...)
    gorun go test -race -p 1 "${flags[@]}" "${pkgs[@]}" ;;
  build)
    fix_volumes
    mkdir -p "$here/bin"
    commit=$(git -C "$repo" rev-parse HEAD)
    branch=$(git -C "$repo" rev-parse --abbrev-ref HEAD)
    gorun sh -c "cd agent && CGO_ENABLED=1 GOOS=linux GOARCH=amd64 go build -buildvcs=false \
      -ldflags \"-extldflags '-static' -X 'github.com/percona/pmm/version.ProjectName=pmm-agent' \
      -X 'github.com/percona/pmm/version.Version=3.11.0-atc' -X 'github.com/percona/pmm/version.PMMVersion=3.11.0' \
      -X 'github.com/percona/pmm/version.FullCommit=$commit' -X 'github.com/percona/pmm/version.Branch=$branch'\" \
      -tags 'osusergo netgo static_build' -o /src/incident-capture/bin/pmm-agent ."
    echo "built $here/bin/pmm-agent" ;;
  mysql)
    secret
    case "${1:-}" in
      up)
        docker rm -f atc-gotest-mysql >/dev/null 2>&1 || true
        docker run -d --name atc-gotest-mysql --label "$label" -p 127.0.0.1:33306:3306 \
          -e MYSQL_ROOT_PASSWORD="$ATC_TEST_MYSQL_PASS" -e MYSQL_ROOT_HOST=% "$mysql_img" \
          --performance-schema=ON >/dev/null
        for _ in $(seq 1 60); do
          docker exec atc-gotest-mysql mysql -uroot -p"$ATC_TEST_MYSQL_PASS" -e 'SELECT 1' >/dev/null 2>&1 && { echo up; exit 0; }
          sleep 3
        done
        echo "mysql did not come up" >&2; exit 1 ;;
      down) docker rm -f atc-gotest-mysql >/dev/null; echo down ;;
      *) echo "usage: build.sh mysql up|down" >&2; exit 2 ;;
    esac ;;
  postgres)
    secret
    pg_flags=(-c shared_preload_libraries=pg_stat_statements -c compute_query_id=on)
    pg_dsn() { echo "export $1=\"postgres://pmm:\$(sed -n 's/^ATC_TEST_PG_PASS=//p' $envfile)@127.0.0.1:$2/postgres?sslmode=disable\""; }
    pg_ready() { docker exec "$1" psql -U postgres -h 127.0.0.1 -tAc 'SELECT 1' >/dev/null 2>&1; }
    case "${1:-}" in
      up)
        replica=${2:-}
        [ -z "$replica" ] || [ "$replica" = --replica ] || { echo "usage: build.sh postgres up [--replica]|down" >&2; exit 2; }
        docker rm -f atc-gotest-pg-replica atc-gotest-pg >/dev/null 2>&1 || true
        docker network inspect atc-gotest-pg-net >/dev/null 2>&1 || docker network create --label "$label" atc-gotest-pg-net >/dev/null
        docker run -d --name atc-gotest-pg --label "$label" --network atc-gotest-pg-net -p 127.0.0.1:35432:5432 \
          -e POSTGRES_PASSWORD="$ATC_TEST_PG_PASS" "$pg_img" "${pg_flags[@]}" >/dev/null
        up=
        for _ in $(seq 1 60); do pg_ready atc-gotest-pg && { up=1; break; }; sleep 3; done
        [ -n "$up" ] || { echo "postgres did not come up" >&2; exit 1; }
        docker exec -i atc-gotest-pg psql -U postgres -v ON_ERROR_STOP=1 -q -v pass="$ATC_TEST_PG_PASS" >/dev/null <<'SQL'
SELECT format('CREATE USER pmm PASSWORD %L', :'pass') WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'pmm') \gexec
GRANT pg_monitor TO pmm;
CREATE EXTENSION IF NOT EXISTS pg_stat_statements;
SQL
        echo up
        pg_dsn ATC_TEST_PG_DSN 35432
        [ -n "$replica" ] || exit 0
        docker exec -i atc-gotest-pg psql -U postgres -v ON_ERROR_STOP=1 -q -v pass="$ATC_TEST_PG_PASS" >/dev/null <<'SQL'
SELECT format('CREATE USER replicator REPLICATION PASSWORD %L', :'pass') WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'replicator') \gexec
SQL
        docker exec atc-gotest-pg bash -c 'echo "host replication replicator all scram-sha-256" >> "$PGDATA/pg_hba.conf"'
        docker exec atc-gotest-pg psql -U postgres -tAc 'SELECT pg_reload_conf()' >/dev/null
        docker run -d --name atc-gotest-pg-replica --label "$label" --network atc-gotest-pg-net -p 127.0.0.1:35433:5432 \
          -e PGPASSWORD="$ATC_TEST_PG_PASS" --entrypoint bash "$pg_img" -c \
          '[ -s "$PGDATA/PG_VERSION" ] || pg_basebackup -h atc-gotest-pg -U replicator -D "$PGDATA" -R -X stream || exit 1
           chmod 0700 "$PGDATA" && exec postgres "$@"' replica "${pg_flags[@]}" >/dev/null
        for _ in $(seq 1 60); do
          [ -n "$(docker ps -q -f name='^atc-gotest-pg-replica$')" ] || { echo "postgres replica exited" >&2; exit 1; }
          if pg_ready atc-gotest-pg-replica && [ "$(docker exec atc-gotest-pg-replica psql -U postgres -h 127.0.0.1 -tAc \
              'SELECT status FROM pg_stat_wal_receiver' 2>/dev/null)" = streaming ]; then
            echo replica up
            pg_dsn ATC_TEST_PG_REPLICA_DSN 35433
            exit 0
          fi
          sleep 3
        done
        echo "postgres replica did not come up" >&2; exit 1 ;;
      down)
        docker rm -f atc-gotest-pg-replica atc-gotest-pg >/dev/null 2>&1 || true
        docker network rm atc-gotest-pg-net >/dev/null 2>&1 || true
        echo down ;;
      *) echo "usage: build.sh postgres up [--replica]|down" >&2; exit 2 ;;
    esac ;;
  vmagent)
    mkdir -p "$here/bin"
    id=$(docker create percona/pmm-client:3.11.0)
    docker cp "$id:/usr/local/percona/pmm/exporters/vmagent" "$here/bin/vmagent"; docker rm "$id" >/dev/null
    "$here/bin/vmagent" -version ;;
  download)
    rel=${ATC_RELEASE_URL:-https://github.com/EvgeniyPatlan/pmm/releases/download/incident-capture-demo}
    tgz=pmm-incident-capture-3.11.0-linux-amd64.tar.gz
    tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
    curl -fsSL -o "$tmp/$tgz" "$rel/$tgz"
    curl -fsSL -o "$tmp/$tgz.sha256" "$rel/$tgz.sha256"
    (cd "$tmp" && sha256sum -c "$tgz.sha256")
    mkdir -p "$here/bin"
    tar -xzf "$tmp/$tgz" -C "$tmp"
    install -m 0755 "$tmp/pmm-incident-capture/pmm-agent" "$here/bin/pmm-agent"
    echo "downloaded $here/bin/pmm-agent" ;;
  package)
    [ -x "$here/bin/pmm-agent" ] || { echo "no bin/pmm-agent; run build.sh build first" >&2; exit 1; }
    tgz=pmm-incident-capture-3.11.0-linux-amd64.tar.gz
    stage=$(mktemp -d); trap 'rm -rf "$stage"' EXIT
    d=$stage/pmm-incident-capture
    mkdir -p "$d/dashboards" "$here/dist"
    install -m 0755 "$here/bin/pmm-agent" "$d/pmm-agent"
    dash=$repo/agent/agents/atc/dashboards
    cp "$dash"/{incident-detail,service-decision,cost-and-health}.json "$dash/import.sh" "$dash/check.py" "$d/dashboards/"
    cp "$here/INSTALL.md" "$d/"
    git -C "$repo" rev-parse HEAD > "$d/COMMIT"
    tar -czf "$here/dist/$tgz" -C "$stage" pmm-incident-capture
    (cd "$here/dist" && sha256sum "$tgz" > "$tgz.sha256" && cat "$tgz.sha256") ;;
  shell) fix_volumes; gorun "$@" ;;
  *) echo "usage: build.sh test [pkg...] [-- flags] | build | download | package | mysql up|down | postgres up [--replica]|down | vmagent | shell <cmd>" >&2; exit 2 ;;
esac
