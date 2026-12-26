#!/usr/bin/env bash
# Runs after check_signal.sh, which enables a conversation and restarts PostgreSQL.
set -euo pipefail
read -r -a engine <<<"${COMPOSE:-docker compose}"
stack=("${engine[@]}" -p relance-smoke -f compose.yaml)

"${stack[@]}" exec -T worker python - <<'PY'
import json
import os
import socket
import time
import urllib.request
from pathlib import Path
import psycopg
from psycopg.conninfo import make_conninfo

url = make_conninfo(host="postgres", dbname="relance", user="relance_worker",
                    password=Path("/run/relance/worker-db/value").read_text())
for _ in range(60):
    try:
        with urllib.request.urlopen("http://127.0.0.1:8000/healthz", timeout=5) as response:
            health = json.load(response)
    except OSError:
        health = {}
    if (health.get("status") == "ok" and health["extraction"]["pending"] > 0
            and all(job["last_success"] for job in health["jobs"].values())):
        break
    time.sleep(1)
else:
    raise SystemExit("The worker did not collect the synthetic replay")
assert health["extraction"]["dispatch"] == "disabled"
assert set(health["jobs"]) == {"collect", "wake_items", "age_out_items", "expire_candidates"}
with psycopg.connect(url) as connection:
    assert connection.execute("SELECT seq > 0 FROM core.extraction_cursor").fetchone() == (True,)
    assert connection.execute("SELECT count(*) FROM core.extraction_pending "
                              "WHERE lease_id IS NOT NULL OR attempts > 0").fetchone() == (0,)
    assert connection.execute(
        "SELECT has_any_column_privilege('crm.items', 'INSERT'), "
        "has_any_column_privilege('knowledge.candidates', 'INSERT'), "
        "has_any_column_privilege('knowledge.notes', 'INSERT'), "
        "has_any_column_privilege('ingest.conversations', 'SELECT')"
    ).fetchone() == (False, False, False, False)
# The worker holds two secrets, and neither the gateway nor the internet is on its network.
assert {path.name for path in Path("/run/relance").iterdir()} == {"ingest-read", "worker-db"}
assert "RELANCE_FIELD_KEY_FILE" not in os.environ
for target in (("gateway", 8000), ("1.1.1.1", 443)):
    try:
        socket.create_connection(target, timeout=2).close()
    except OSError:
        continue
    raise SystemExit("The worker reached a network it must not have")
PY
