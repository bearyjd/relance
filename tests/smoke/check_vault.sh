#!/usr/bin/env bash
# Runs after check_signal.sh, which enables one conversation.
set -euo pipefail
read -r -a engine <<<"${COMPOSE:-docker compose}"
stack=("${engine[@]}" -p relance-smoke -f compose.yaml)
sql() { "${stack[@]}" exec -T postgres psql -U relance -d relance -q -v ON_ERROR_STOP=1 -c "$1"; }

sql "WITH note AS (
       INSERT INTO knowledge.notes (id, conversation_id, origin, subject, body)
       SELECT '00000000-0000-4000-8000-0000000000aa', id, 'web', '../../Smoke title',
              '![[Private]] <script>x</script>'
         FROM ingest.conversations WHERE enabled RETURNING id)
     INSERT INTO knowledge.sink_deliveries (note_id, sink, op) SELECT id, 'vault', 'upsert' FROM note"
"${stack[@]}" exec -T vault python - <<'PY'
import json
import os
import socket
import time
import urllib.request
from pathlib import Path
import psycopg
from psycopg.conninfo import make_conninfo

root = Path(os.environ["RELANCE_VAULT_DIR"])
path = root / "topics" / "smoke-title-00000000-0000-4000-8000-0000000000aa.md"
for _ in range(60):
    if path.exists():
        break
    time.sleep(1)
else:
    raise SystemExit("The vault did not receive the synthetic note")
assert root.resolve() in path.resolve().parents
assert not set("[]<!") & set(path.read_text())
with urllib.request.urlopen("http://127.0.0.1:8000/healthz", timeout=5) as response:
    health = json.load(response)
assert health["status"] == "ok" and health["vault"]["retrying"] == 0
# The vault holds one secret and reaches only the database network.
assert {entry.name for entry in Path("/run/relance").iterdir()} == {"vault", "vault-db"}
assert not any("KEY" in name or "TOKEN" in name for name in os.environ if name.startswith("RELANCE"))
for target in (("gateway", 8000), ("1.1.1.1", 443)):
    try:
        socket.create_connection(target, timeout=2).close()
    except OSError:
        continue
    raise SystemExit("The vault reached a network it must not have")
url = make_conninfo(host="postgres", dbname="relance", user="relance_vault",
                    password=Path("/run/relance/vault-db/value").read_text())
with psycopg.connect(url) as connection:
    assert connection.execute(
        "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname IN ('ingest', 'crm', 'knowledge', 'relay') AND c.relkind IN ('r', 'v') "
        "AND has_any_column_privilege(c.oid, 'SELECT, INSERT, UPDATE') "
        "AND c.relname <> 'sink_deliveries'").fetchone() == (0,)
path.rename(root / "Renamed by the owner.md")
PY
sql "INSERT INTO knowledge.sink_deliveries (note_id, sink, op)
     VALUES ('00000000-0000-4000-8000-0000000000aa', 'vault', 'retract')"
"${stack[@]}" exec -T vault python - <<'PY'
import os
import time
from pathlib import Path

for _ in range(60):
    if not (Path(os.environ["RELANCE_VAULT_DIR"]) / "Renamed by the owner.md").exists():
        break
    time.sleep(1)
else:
    raise SystemExit("The vault did not remove the retracted note")
PY
