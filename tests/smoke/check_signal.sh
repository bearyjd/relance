#!/usr/bin/env bash
set -euo pipefail
read -r -a engine <<<"${COMPOSE:-docker compose}"
stack=("${engine[@]}" -p relance-smoke -f compose.yaml)

"${stack[@]}" stop fake-signal
"${stack[@]}" exec -T web python - <<'PY'
import os
from pathlib import Path
from uuid import UUID
import psycopg
from psycopg.conninfo import make_conninfo
from relance.db.fields import FieldProtector
from relance.ingest.store import IngestStore

url = make_conninfo(host="postgres", dbname="relance", user="relance_web",
                    password=Path("/run/relance/web-db/value").read_text())
store = IngestStore(url, FieldProtector.from_file(Path(os.environ["RELANCE_FIELD_KEY_FILE"])),
                    UUID(os.environ["RELANCE_SIGNAL_OWNER_ACI"]))
assert not store.configured_conversations()
with psycopg.connect(url) as connection:
    assert connection.execute("SELECT count(*) FROM ingest.messages").fetchone() == (0,)
    assert connection.execute("SELECT has_schema_privilege('core', 'CREATE'), "
                              "has_table_privilege('core.settings', 'UPDATE')").fetchone() == (False, False)
store.enable("00000000-0000-4000-8000-000000000002", "direct", "Synthetic contact")
PY
"${stack[@]}" stop postgres
sleep 5
"${stack[@]}" start postgres
"${stack[@]}" start fake-signal
"${stack[@]}" exec -T ingest python - <<'PY'
import os
import time
from pathlib import Path
from uuid import UUID
import psycopg
from psycopg.conninfo import make_conninfo
from relance.db.fields import FieldProtector
from relance.ingest.store import IngestStore

url = make_conninfo(host="postgres", dbname="relance", user="relance_ingest",
                    password=Path("/run/relance/ingest-db/value").read_text())
store = IngestStore(url, FieldProtector.from_file(Path(os.environ["RELANCE_FIELD_KEY_FILE"])),
                    UUID(os.environ["RELANCE_SIGNAL_OWNER_ACI"]))
for _ in range(30):
    if not store.ready():
        time.sleep(1)
        continue
    conversations = store.configured_conversations()
    assert len(conversations) == 1 and conversations[0]["type"] == "direct"
    records = store.messages(conversations[0]["id"], 100)
    if records and any(row["text"] == "Example revised response" for row in records):
        with psycopg.connect(url) as connection:
            assert connection.execute("SELECT count(DISTINCT conversation_id) FROM ingest.messages").fetchone() == (1,)
        break
    time.sleep(1)
else:
    raise SystemExit("Synthetic replay did not reach the allowed conversation")
PY
