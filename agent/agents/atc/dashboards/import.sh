#!/usr/bin/env bash
# Imports the Incident Capture dashboards into the "Incident Capture" folder of PMM's Grafana.
#   GRAFANA_TOKEN=<service account token> ./import.sh https://pmm.example.com/graph
#   GRAFANA_USER=admin GRAFANA_PASSWORD=<password> ./import.sh https://pmm.example.com/graph
# The token or password is read from the environment and passed to curl on stdin, never on a command line.
# GRAFANA_INSECURE=1 accepts a self-signed certificate.
set -euo pipefail

url=${1:?usage: GRAFANA_TOKEN=... (or GRAFANA_USER=... GRAFANA_PASSWORD=...) import.sh <grafana url>}
url=${url%/}
if [ -n "${GRAFANA_TOKEN:-}" ]; then
  auth=$(printf 'header = "Authorization: Bearer %s"' "$GRAFANA_TOKEN")
elif [ -n "${GRAFANA_USER:-}" ] && [ -n "${GRAFANA_PASSWORD:-}" ]; then
  auth=$(printf 'user = "%s:%s"' "$GRAFANA_USER" "$GRAFANA_PASSWORD")
else
  echo "set GRAFANA_TOKEN, or GRAFANA_USER and GRAFANA_PASSWORD" >&2; exit 2
fi
here=$(cd "$(dirname "$0")" && pwd)
folder="Incident Capture"
insecure=()
[ "${GRAFANA_INSECURE:-}" = 1 ] && insecure=(-k)

api() {
  local method=$1 path=$2 body=${3:-}
  printf '%s\n' "$auth" |
    curl -sS --fail-with-body "${insecure[@]}" -K - -X "$method" -H 'Content-Type: application/json' \
      ${body:+--data-binary "$body"} "$url$path"
}

python3 "$here/check.py"

folder_uid=$(api GET /api/folders | python3 -c '
import json, sys
print(next((f["uid"] for f in json.load(sys.stdin) if f["title"] == sys.argv[1]), ""))' "$folder")
if [ -z "$folder_uid" ]; then
  folder_uid=$(api POST /api/folders "$(python3 -c 'import json, sys; print(json.dumps({"title": sys.argv[1]}))' "$folder")" |
    python3 -c 'import json, sys; print(json.load(sys.stdin)["uid"])')
fi

for f in "$here"/incident-detail.json "$here"/service-decision.json "$here"/cost-and-health.json "$here"/rules-and-perceptron.json; do
  body=$(python3 -c 'import json, sys; print(json.dumps({"dashboard": json.load(open(sys.argv[1])), "folderUid": sys.argv[2], "overwrite": True}))' "$f" "$folder_uid")
  api POST /api/dashboards/db "$body" | python3 -c 'import json, sys; r = json.load(sys.stdin); print(r["status"], r["url"])'
done
