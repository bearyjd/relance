#!/usr/bin/env bash
# Runs last, once the replay and every other check have left their marks in the logs.
set -euo pipefail
read -r -a compose <<<"${COMPOSE:-docker compose}"
stack=("${compose[@]}" -p relance-smoke -f compose.yaml)
engine=podman
[[ "${compose[0]}" == docker ]] && engine=docker

# An error that quotes its value must leave no trace of it in PostgreSQL's log.
if "${stack[@]}" exec -T postgres psql -U relance -d relance -q -v ON_ERROR_STOP=1 \
  -c "SELECT 'Zanzibarcanary'::uuid" >/dev/null 2>&1; then
  echo "the forced database error did not happen" >&2
  exit 1
fi

for service in gateway ingest worker relay vault; do
  "${stack[@]}" exec -T "$service" python - "$service" <<'PY'
import re
import sys
import time
import urllib.request

line = re.compile(r'relance_[a-z_]+(\{(state|job|task)="[a-z_]+"\})? \d+(\.\d+)?')
expected = {
    "gateway": 'relance_signal_link{state="up"} 1',
    "ingest": "relance_ingest_last_event_age_seconds ",
    "worker": 'relance_extraction_segments{state="queued"} ',
    "relay": 'relance_task_running{task="scheduler"} 1',
    "vault": 'relance_vault_deliveries{state="pending"} ',
}[sys.argv[1]]
for _ in range(60):
    with urllib.request.urlopen("http://127.0.0.1:8000/metrics", timeout=5) as response:
        text = response.read().decode()
    if expected in text:
        break
    time.sleep(1)
else:
    raise SystemExit(f"{sys.argv[1]} metrics are missing a sample")
assert all(line.fullmatch(entry) for entry in text.splitlines())
PY
done

# The published port serves no metrics.
status="$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:$RELANCE_PORT/metrics")"
[[ "$status" == 404 ]] || { echo "the web service answered /metrics" >&2; exit 1; }

# Settings shows the extraction queue, read by the web service under its own database role.
"${stack[@]}" exec -T web python - <<'PY'
import re

import httpx2

BASE = "http://127.0.0.1:8000"
CSRF = r'name="csrf" value="([^"]+)"'
cookies: dict[str, str] = {}


def call(method: str, path: str, **options):
    # The session cookie is Secure, so it is carried by hand over loopback HTTP.
    header = "; ".join(f"{key}={value}" for key, value in cookies.items())
    response = httpx2.request(
        method, BASE + path, headers={"Cookie": header}, trust_env=False, timeout=20, **options
    )
    for entry in response.headers.get_list("set-cookie"):
        key, _, value = entry.partition(";")[0].partition("=")
        cookies[key] = value
    return response


token = re.search(CSRF, call("GET", "/login").text)
assert token is not None
login = {"csrf": token[1], "password": "relance-simulator"}
assert call("POST", "/login", data=login).status_code == 303
settings = call("GET", "/settings")
assert settings.status_code == 200, settings.status_code
assert "Waiting for extraction" in settings.text, "Settings does not show the queue"
PY

logs="$(mktemp -d)"
trap 'rm -rf "$logs"' EXIT
for service in initialize migrate gateway ingest worker relay vault web postgres; do
  id="$("$engine" ps -aq --filter label=com.docker.compose.project=relance-smoke \
    --filter "label=com.docker.compose.service=$service")"
  [[ -n "$id" ]] || { echo "no container for $service" >&2; exit 1; }
  "$engine" logs "$id" >"$logs/$service" 2>&1
done

# Nothing from the synthetic replay, and nothing quoted by the database.
for canary in Zanzibarcanary "Example contact" "Example owner" "Example planning" \
  "Synthetic contact" "Could you check the example" "Example answer" "Example reminder" \
  "Example revised response" "Example group message" "Smoke title"; do
  if grep -rqF "$canary" "$logs"; then
    echo "a log holds message or contact data" >&2
    exit 1
  fi
done

python3 -I - "$logs" <<'PY'
import json
import sys
from pathlib import Path

keys = {"time", "level", "service", "logger", "event", "error", "job", "at",
        "delay_seconds", "delivery"}
for path in Path(sys.argv[1]).iterdir():
    if path.name == "postgres":
        continue
    records = [json.loads(line) for line in path.read_text().splitlines()]
    assert all(record.keys() <= keys for record in records), path.name
    assert all(record["service"] == path.name for record in records), path.name
    if path.name not in {"initialize", "migrate"}:
        assert "service_started" in {record["event"] for record in records}, path.name
PY
