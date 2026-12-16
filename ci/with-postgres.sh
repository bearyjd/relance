#!/usr/bin/env bash
# Run a command with DATABASE_URL pointing at Postgres: the one given, or a throwaway container.
set -euo pipefail
if [[ -n "${DATABASE_URL:-}" ]]; then exec "$@"; fi
engine="${ENGINE:-podman}"
name="relance-test-pg-$$"
"$engine" run -d --rm --name "$name" -p 127.0.0.1::5432 \
  -e POSTGRES_HOST_AUTH_METHOD=trust docker.io/library/postgres:16-alpine@sha256:5d522d0586817f1c679d9ae2c1952fc2989fefe65d48738982b48501c558f6ee >/dev/null
trap '"$engine" stop "$name" >/dev/null' EXIT
ready=
for _ in $(seq 60); do
  if "$engine" exec "$name" pg_isready -q -h 127.0.0.1 -U postgres; then ready=1; break; fi
  sleep 1
done
[[ -n "$ready" ]] || { echo "Postgres did not start" >&2; exit 1; }
port="$("$engine" port "$name" 5432/tcp | head -1 | sed 's/.*://')"
DATABASE_URL="postgresql://postgres@127.0.0.1:$port/postgres" "$@"
