#!/usr/bin/env bash
set -euo pipefail
read -r -a engine <<<"${COMPOSE:-docker compose}"
stack=("${engine[@]}" -p relance-smoke -f compose.yaml)

# The default relay writes no drafts, holds no field key, and cannot read or store one.
"${stack[@]}" exec -T relay python - <<'PY'
import os
from pathlib import Path
import psycopg
from psycopg.conninfo import make_conninfo
from relance.extraction.mode import simulated_extraction
from relance.relay.actions import CommandRunner
from relance.relay.commands import Command, Verb

url = make_conninfo(host="postgres", dbname="relance", user="relance_relay",
                    password=Path("/run/relance/relay-db/value").read_text())
runner = CommandRunner(url, os.environ["RELANCE_WEB_ORIGIN"], drafts=simulated_extraction())
assert runner.run(Command(Verb.DRAFT, ref=1), ()).text == "Drafts are unavailable."
assert "field" not in {path.name for path in Path("/run/relance").iterdir()}
with psycopg.connect(url) as connection:
    assert connection.execute(
        "SELECT has_any_column_privilege('relay.drafts', 'SELECT, INSERT, UPDATE'), "
        "has_function_privilege('relay.finish_draft(bigint, text)', 'EXECUTE')"
    ).fetchone() == (False, False)
PY

# The worker cleans up in every mode, but may write a draft only while it extracts.
"${stack[@]}" exec -T worker python - <<'PY'
import json
import time
import urllib.request
from pathlib import Path
import psycopg
from psycopg.conninfo import make_conninfo

for _ in range(60):
    with urllib.request.urlopen("http://127.0.0.1:8000/healthz", timeout=5) as response:
        health = json.load(response)
    if health["retention"]["prune_drafts"]["last_success"]:
        break
    time.sleep(1)
else:
    raise SystemExit("The draft cleanup did not run")
assert "write_drafts" not in health["jobs"]
url = make_conninfo(host="postgres", dbname="relance", user="relance_worker",
                    password=Path("/run/relance/worker-db/value").read_text())
with psycopg.connect(url) as connection:
    assert connection.execute(
        "SELECT has_function_privilege('relay.prune_drafts()', 'EXECUTE'), "
        "has_function_privilege('relay.finish_draft(bigint, text)', 'EXECUTE')"
    ).fetchone() == (True, False)
PY

# A live relay refuses the setting that turns drafts on.
if refusal="$("${stack[@]}" -f compose.extraction.yaml run --rm --no-deps -T \
  -e RELANCE_DEPLOY_MODE=live -e RELANCE_SIGNAL_OWNER_ACI=00000000-0000-4000-8000-000000000002 \
  relay 2>&1)"; then
  echo "a live relay accepted drafts" >&2
  exit 1
fi
[[ "$refusal" == *'"extraction/mode.py:'* ]] || { echo "live was refused elsewhere" >&2; exit 1; }
