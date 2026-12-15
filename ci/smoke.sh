#!/usr/bin/env bash
# Bring the stack up, check it answers, tear it down.
set -euo pipefail
read -r -a compose <<<"${COMPOSE:-docker compose}"
export POSTGRES_PASSWORD="smoke-$RANDOM$RANDOM" RELANCE_PORT="${RELANCE_PORT:-18765}"
# This file is a gate and frozen. Later phases add settings to tests/smoke/smoke.env,
# which is read as data, and assertions as tests/smoke/check_*.sh.
if [[ -f tests/smoke/smoke.env ]]; then
  while IFS= read -r line; do
    if [[ "$line" =~ ^RELANCE_[A-Z0-9_]+=[A-Za-z0-9_./:-]*$ ]]; then export "${line?}"; fi
  done <tests/smoke/smoke.env
fi
# Named explicitly, so that no override file is picked up.
project=(-p relance-smoke -f compose.yaml)
cleanup() { "${compose[@]}" "${project[@]}" down -v >/dev/null 2>&1 || true; }
trap cleanup EXIT
"${compose[@]}" "${project[@]}" up -d --build
body="$(curl -fsS --retry 60 --retry-delay 1 --retry-all-errors \
  "http://127.0.0.1:$RELANCE_PORT/healthz" || true)"
if [[ "$body" != '{"status":"ok"}' ]]; then
  echo "unexpected health response" >&2
  "${compose[@]}" "${project[@]}" logs
  exit 1
fi
for check in tests/smoke/check_*.sh; do
  [[ -e "$check" ]] && bash "$check"
done
echo "smoke: ok"
