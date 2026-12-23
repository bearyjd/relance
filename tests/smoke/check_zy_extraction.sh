#!/usr/bin/env bash
# Runs after check_worker.sh, which checks the default stack: there the worker cannot extract.
# Turns on the simulated extraction, ingests part of the synthetic corpus, compares the stored
# items and candidates with its labels, and turns extraction off again.
set -euo pipefail
read -r -a engine <<<"${COMPOSE:-docker compose}"
stack=("${engine[@]}" -p relance-smoke -f compose.yaml)
overlay=("${stack[@]}" -f compose.extraction.yaml)
runtime=podman
[[ "${engine[0]}" == docker ]] && runtime=docker
extractor=relance-smoke-extractor
trap '"$runtime" rm -f "$extractor" >/dev/null 2>&1 || true' EXIT
sql() { "${stack[@]}" exec -T postgres psql -q -v ON_ERROR_STOP=1 -U relance -d relance; }
corpus="$(head -n 40 eval/synthetic/corpus.jsonl)"  # One segment for each contact and group.

"${stack[@]}" exec -T web python -c '
import json, os, sys
from pathlib import Path
from uuid import NAMESPACE_URL, UUID, uuid5
from psycopg.conninfo import make_conninfo
from relance.db.fields import FieldProtector
from relance.ingest.store import IngestStore

url = make_conninfo(host="postgres", dbname="relance", user="relance_web",
                    password=Path("/run/relance/web-db/value").read_text())
store = IngestStore(url, FieldProtector.from_file(Path(os.environ["RELANCE_FIELD_KEY_FILE"])),
                    UUID(os.environ["RELANCE_SIGNAL_OWNER_ACI"]))
for line in sys.stdin:
    row = json.loads(line)
    name = str(uuid5(NAMESPACE_URL, row["conversation_id"]))
    store.enable(name, row["conversation"]["type"], "Synthetic corpus",
                 knowledge=row["conversation"]["knowledge"])
' <<<"$corpus"

labels="$("${stack[@]}" exec -T ingest python -c '
import json, os, sys
from datetime import datetime
from pathlib import Path
from uuid import NAMESPACE_URL, UUID, uuid5
from psycopg.conninfo import make_conninfo
from relance.db.fields import FieldProtector
from relance.ingest.store import IngestStore

owner = os.environ["RELANCE_SIGNAL_OWNER_ACI"]
url = make_conninfo(host="postgres", dbname="relance", user="relance_ingest",
                    password=Path("/run/relance/ingest-db/value").read_text())
store = IngestStore(url, FieldProtector.from_file(Path(os.environ["RELANCE_FIELD_KEY_FILE"])),
                    UUID(owner))
expected = []
for line in sys.stdin:
    row, sent = json.loads(line), {}
    group = row["conversation"]["type"] == "group"
    scope = str(uuid5(NAMESPACE_URL, row["conversation_id"]))
    for message in row["messages"]:
        mine = message["from"] == "me"
        author = owner if mine else str(uuid5(NAMESPACE_URL, message["from"]))
        body = {"timestamp": int(datetime.fromisoformat(message["ts"]).timestamp() * 1000),
                "message": message["text"]}
        if group:
            body["groupInfo"] = {"groupId": scope, "type": "DELIVER"}
        elif mine:
            body["destinationUuid"] = scope
        if message.get("mentions_me"):
            body["mentions"] = [{"uuid": owner, "start": 0, "length": 1}]
        if "quote" in message:
            quoted = sent[message["quote"]]
            body["quote"] = {"authorUuid": quoted[0], "id": quoted[1]}
        part = {"syncMessage": {"sentMessage": body}} if mine else {"dataMessage": body}
        stored = store.ingest({"sourceUuid": author, **part})
        assert stored is not None, "A corpus message was not stored"
        sent[message["mid"]] = (author, body["timestamp"], str(stored))
    for table in ("items", "knowledge"):
        expected += [[table, label["kind"], sent[source][2]]
                     for label in row["expected"][table] for source in label["sources"]]
assert {row[1] for row in expected} >= {"ask", "commitment", "question", "decision"}
print(json.dumps(sorted(expected)))
' <<<"$corpus")"

waiting() {
  sql <<<"\\t on
SELECT count(*) FROM core.extraction_pending job JOIN ingest.conversations scope
  ON scope.id = job.conversation_id WHERE scope.title = 'Synthetic corpus'" | tr -d '[:space:]'
}
for _ in $(seq 60); do
  [[ "$(waiting)" == 320 ]] && break
  sleep 1
done
[[ "$(waiting)" == 320 ]] || { echo "the corpus was not queued" >&2; exit 1; }
# Only the corpus conversations look idle, so the replay stays queued for the last check.
sql <<'SQL'
UPDATE core.extraction_pending job
   SET last_activity_at = now() - CASE WHEN scope.title = 'Synthetic corpus'
                                       THEN interval '1 hour' ELSE interval '0' END
  FROM ingest.conversations scope WHERE scope.id = job.conversation_id;
SQL

# One-off containers of the overlay's services, so nothing else is recreated.
"${stack[@]}" stop worker
"${overlay[@]}" run --rm --no-deps -T migrate
"${overlay[@]}" run -d --rm --no-deps --name "$extractor" worker
"$runtime" exec -i "$extractor" python -c '
import json, sys, time, urllib.request
from pathlib import Path
import psycopg
from psycopg.conninfo import make_conninfo

expected = [tuple(row) for row in json.load(sys.stdin)]
url = make_conninfo(host="postgres", dbname="relance", user="relance_worker",
                    password=Path("/run/relance/worker-db/value").read_text())
found = []
for _ in range(90):
    try:
        with psycopg.connect(url) as connection:
            found = connection.execute(
                "SELECT table_name, kind, source FROM ("
                " SELECT $$items$$ AS table_name, item.kind, link.message_id::text AS source"
                " FROM crm.items item JOIN crm.item_sources link ON link.item_id = item.id"
                " UNION ALL SELECT $$knowledge$$, candidate.kind, link.message_id::text"
                " FROM knowledge.candidates candidate JOIN knowledge.candidate_sources link"
                " ON link.candidate_id = candidate.id) stored ORDER BY 1, 2, 3").fetchall()
    except psycopg.Error:
        pass
    if len(found) >= len(expected):
        break
    time.sleep(1)
assert sorted(found) == expected, (len(found), len(expected))
with urllib.request.urlopen("http://127.0.0.1:8000/healthz", timeout=5) as response:
    health = json.load(response)
assert health["extraction"]["dispatch"] == "simulated" and health["jobs"]["extract"]
' <<<"$labels"
[[ "$(waiting)" == 0 ]] || { echo "corpus work was left behind" >&2; exit 1; }

# A live deployment refuses the setting, for that reason, before it starts any other service.
if refusal="$("${overlay[@]}" run --rm --no-deps -T \
  -e RELANCE_DEPLOY_MODE=live -e RELANCE_SIGNAL_OWNER_ACI=00000000-0000-4000-8000-000000000002 \
  initialize 2>&1)"; then
  echo "a live deployment accepted extraction" >&2
  exit 1
fi
[[ "$refusal" == *'"extraction/mode.py:'* ]] || { echo "live was refused elsewhere" >&2; exit 1; }

# Without the overlay the worker loses the key and the rights again.
"$runtime" rm -f "$extractor" >/dev/null
"${stack[@]}" run --rm --no-deps -T migrate
"${stack[@]}" start worker
"${stack[@]}" exec -T worker python - <<'PY'
import json
import time
import urllib.request
from pathlib import Path
import psycopg
from psycopg.conninfo import make_conninfo

# The next check expects the restarted worker to answer.
for _ in range(60):
    try:
        with urllib.request.urlopen("http://127.0.0.1:8000/healthz", timeout=5) as response:
            health = json.load(response)
        break
    except OSError:
        time.sleep(1)
assert health["extraction"]["dispatch"] == "disabled" and "extract" not in health["jobs"]
assert {path.name for path in Path("/run/relance").iterdir()} == {"ingest-read", "worker-db"}
url = make_conninfo(host="postgres", dbname="relance", user="relance_worker",
                    password=Path("/run/relance/worker-db/value").read_text())
with psycopg.connect(url) as connection:
    assert connection.execute(
        "SELECT has_any_column_privilege('crm.items', 'INSERT'), "
        "has_column_privilege('crm.items', 'summary', 'SELECT'), "
        "has_column_privilege('crm.corrections', 'input_enc', 'SELECT'), "
        "has_any_column_privilege('ingest.conversations', 'SELECT'), "
        "has_column_privilege('crm.items', 'status', 'SELECT')"
    ).fetchone() == (False, False, False, False, True)
PY
