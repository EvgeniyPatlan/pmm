#!/usr/bin/env bash
# Renders the scene cards with the Playwright container. Run from anywhere.
set -euo pipefail
root=$(cd "$(dirname "$0")/.." && pwd)
docker run --rm --user "$(id -u):$(id -g)" -e HOME=/tmp -v "$root:/w" -v /usr/share/fonts/truetype/noto:/usr/share/fonts/truetype/noto:ro \
  -w /w/build mcr.microsoft.com/playwright:v1.49.1-noble sh -c '[ -d node_modules ] || npm ci --silent; node render.js'
