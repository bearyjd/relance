#!/usr/bin/env bash
# Runs after check_signal.sh, which stores the messages. Retention leaves recent bodies alone.
set -euo pipefail
read -r -a engine <<<"${COMPOSE:-docker compose}"
stack=("${engine[@]}" -p relance-smoke -f compose.yaml)

"${stack[@]}" exec -T worker python - <<'PY'
import json
import os
import time
import urllib.request
from pathlib import Path

import psycopg
from psycopg.conninfo import make_conninfo

assert os.environ["RELANCE_RETENTION_DAYS"] == "90"
for _ in range(60):
    with urllib.request.urlopen("http://127.0.0.1:8000/healthz", timeout=5) as response:
        job = json.load(response)["retention"]["expire_bodies"]
    if job["last_success"] and not job["failures"]:
        break
    time.sleep(1)
else:
    raise SystemExit("The retention job did not run")
url = make_conninfo(host="postgres", dbname="relance", user="relance_worker",
                    password=Path("/run/relance/worker-db/value").read_text())
with psycopg.connect(url) as connection:
    assert connection.execute(
        "SELECT count(body_enc) > 0, has_any_column_privilege('ingest.messages', 'UPDATE') "
        "FROM ingest.messages"
    ).fetchone() == (True, False)
PY
