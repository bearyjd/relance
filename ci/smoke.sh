#!/usr/bin/env bash
# Bring the stack up, check it answers, tear it down.
set -euo pipefail
read -r -a compose <<<"${COMPOSE:-docker compose}"
export POSTGRES_PASSWORD="smoke-$RANDOM$RANDOM" RELANCE_PORT="${RELANCE_PORT:-18765}"
project=(-p relance-smoke)
cleanup() { "${compose[@]}" "${project[@]}" down -v >/dev/null 2>&1 || true; }
trap cleanup EXIT
"${compose[@]}" "${project[@]}" up -d --build
if ! curl -fsS --retry 60 --retry-delay 1 --retry-all-errors \
  "http://127.0.0.1:$RELANCE_PORT/healthz"; then
  "${compose[@]}" "${project[@]}" logs
  exit 1
fi
echo
echo "smoke: ok"
