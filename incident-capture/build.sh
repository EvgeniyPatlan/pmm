#!/bin/bash
# Build and test the Incident Capture pmm-agent in a Go 1.27.4 container (no local Go needed).
#   build.sh test [pkg...] [-- go test flags]   go test -race -p 1 (default ./agent/agents/atc/...)
#   build.sh build                               bin/pmm-agent (linux/amd64)
#   build.sh mysql up|down                       Percona Server 8.4 for tests on 127.0.0.1:33306
#   build.sh vmagent                             bin/vmagent from the pmm-client 3.11.0 image (ATC_TEST_VMAGENT)
# Every container is labelled atc-lab; the docker socket is never mounted.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
repo=$(cd "$here/.." && pwd)   # the pmm repository this folder lives in
label=atc-lab
go_img=golang:1.27.4
mysql_img=percona/percona-server:8.4
envfile=$here/.build.env

secret() {
  if [ ! -f "$envfile" ]; then
    umask 077
    printf 'ATC_TEST_MYSQL_PASS=%s\n' "$(head -c 18 /dev/urandom | base64 | tr -dc 'A-Za-z0-9')" > "$envfile"
  fi
  # shellcheck disable=SC1090
  . "$envfile"
}

gorun() {
  mkdir -p "$here/bin"
  secret
  docker volume create --label "$label" atc-gomod >/dev/null
  docker volume create --label "$label" atc-gocache >/dev/null
  docker run --rm --label "$label" --network host --user "$(id -u):$(id -g)" \
    -e HOME=/tmp -e GOMODCACHE=/gomod -e GOCACHE=/gocache -e GOFLAGS=-mod=mod -e GOTOOLCHAIN=local \
    -e ATC_TEST_MYSQL_DSN="root:${ATC_TEST_MYSQL_PASS}@tcp(127.0.0.1:33306)/" \
    -v "$here/bin:/bin-atc:ro" -e ATC_TEST_VMAGENT=/bin-atc/vmagent \
    -v atc-gomod:/gomod -v atc-gocache:/gocache -v "$repo:/src" -w /src "$go_img" "$@"
}

fix_volumes() {  # fresh named volumes are root-owned
  docker volume create --label "$label" atc-gomod >/dev/null
  docker volume create --label "$label" atc-gocache >/dev/null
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
  vmagent)
    mkdir -p "$here/bin"
    id=$(docker create percona/pmm-client:3.11.0)
    docker cp "$id:/usr/local/percona/pmm/exporters/vmagent" "$here/bin/vmagent"; docker rm "$id" >/dev/null
    "$here/bin/vmagent" -version ;;
  shell) fix_volumes; gorun "$@" ;;
  *) echo "usage: build.sh test [pkg...] [-- flags] | build | mysql up|down | vmagent | shell <cmd>" >&2; exit 2 ;;
esac
