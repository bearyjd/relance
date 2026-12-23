#!/usr/bin/env bash
# The end-to-end demo, on the simulator stack and fictional data only. Start the stack first
# (`podman compose up -d --build`), then run this. Arguments are passed to compose before
# `-f compose.yaml`, such as `-p NAME`. COMPOSE names the engine, such as "podman compose".
# It sits here because every file under scripts/ and tools/ must be one the send-path
# invariant can read.
#
# Fictional people write to the simulated Signal account, the simulated extraction turns their
# messages into items and note candidates, and the owner's commands typed in Note to Self act on
# them. If the worker does not already extract, extraction is switched on for the demo only.
set -euo pipefail
cd "$(dirname "$0")"
default=podman-compose
command -v docker >/dev/null 2>&1 && default="docker compose"
read -r -a engine <<<"${COMPOSE:-$default}"
runtime=podman
[[ "${engine[0]}" == docker ]] && runtime=docker
stack=("${engine[@]}" "$@" -f compose.yaml)
overlay=("${stack[@]}" -f compose.extraction.yaml)
corpus="$(head -n 40 eval/synthetic/corpus.jsonl)"  # One segment for each contact and group.
extractor="relance-demo-extractor-$$"
stopped=false

phone() { "${stack[@]}" exec -T fake-signal python phone.py "$@"; }
sql() { "${stack[@]}" exec -T postgres psql -qAt -v ON_ERROR_STOP=1 -U relance -d relance <<<"$1"; }
fail() { echo "demo: $1" >&2; exit 1; }

# Without the overlay the worker loses the field key and the right to create anything again.
restore() {
  [[ "$stopped" == true ]] || return 0
  "$runtime" rm -f "$extractor" >/dev/null 2>&1 || true
  "${stack[@]}" run --rm --no-deps -T migrate >/dev/null
  "${stack[@]}" start worker >/dev/null
  stopped=false
}
trap restore EXIT

# Refuse anything but a running simulator, before changing it.
"${stack[@]}" exec -T fake-signal python -c 'import phone' ||
  fail "the simulator is not running; start the stack first"
"${stack[@]}" exec -T web python - <<'PY' || fail "this is not a healthy simulator stack"
import os
import time
import urllib.request

assert os.environ["RELANCE_DEPLOY_MODE"] == "simulator"
for _ in range(60):
    try:
        urllib.request.urlopen("http://127.0.0.1:8000/healthz", timeout=5).close()
        break
    except OSError:
        time.sleep(1)
else:
    raise SystemExit(1)
PY

echo "demo: enabling the fictional conversations"
conversations="$(phone conversations <<<"$corpus")"
"${stack[@]}" exec -T web python -c '
import json, os, sys
from pathlib import Path
from uuid import UUID
from psycopg.conninfo import make_conninfo
from relance.db.fields import FieldProtector
from relance.ingest.store import IngestStore

url = make_conninfo(host="postgres", dbname="relance", user="relance_web",
                    password=Path("/run/relance/web-db/value").read_text())
store = IngestStore(url, FieldProtector.from_file(Path(os.environ["RELANCE_FIELD_KEY_FILE"])),
                    UUID(os.environ["RELANCE_SIGNAL_OWNER_ACI"]))
for row in json.load(sys.stdin):
    store.enable(row["id"], row["type"], row["title"], knowledge=row["knowledge"])
' <<<"$conversations"

echo "demo: the fictional people write to the simulated account"
messages="$(phone receive <<<"$corpus")"
demo="(SELECT id FROM ingest.conversations WHERE title LIKE 'Demo %')"
for _ in $(seq 90); do
  stored="$(sql "SELECT count(*) FROM ingest.messages WHERE conversation_id IN $demo")"
  [[ "$stored" == "$messages" ]] && break
  sleep 1
done
[[ "$stored" == "$messages" ]] || fail "$stored of $messages messages were stored"

echo "demo: extracting with the simulated model"
expected="$(phone labels <<<"$corpus")"
# A worker started with compose.extraction.yaml is left as it is.
# shellcheck disable=SC2016
if ! "${stack[@]}" exec -T worker sh -c '[ "${RELANCE_EXTRACTION:-}" = simulator ]'; then
  stopped=true
  "${stack[@]}" stop worker >/dev/null
  "${overlay[@]}" run --rm --no-deps -T migrate >/dev/null
  "${overlay[@]}" run -d --rm --no-deps --name "$extractor" worker >/dev/null
fi
for _ in $(seq 90); do
  # Stands in for the ten quiet minutes a conversation needs before it is read.
  sql "UPDATE core.extraction_pending SET last_activity_at = now() - interval '1 hour'
        WHERE conversation_id IN $demo"
  found="$(sql "SELECT 'items', kind, count(*) FROM crm.items
                 WHERE conversation_id IN $demo GROUP BY kind
                UNION ALL SELECT 'knowledge', kind, count(*) FROM knowledge.candidates
                 WHERE conversation_id IN $demo GROUP BY kind ORDER BY 1, 2")"
  [[ "$found" == "$expected" ]] && break
  sleep 1
done
[[ "$found" == "$expected" ]] || fail "extraction found: ${found//$'\n'/ }"
restore
echo "demo: found ${found//$'\n'/ }"

echo "demo: reading the items and the review queue in the web UI"
candidate="$(sql "SELECT 'items', conversation_id, ref FROM crm.items
                  WHERE conversation_id IN $demo AND status = 'open'
                  UNION ALL SELECT 'knowledge', conversation_id, ref FROM knowledge.candidates
                  WHERE conversation_id IN $demo AND status = 'pending'" |
  "${stack[@]}" exec -T web python -c '
import re, sys
import httpx2

rows = [line.strip().split("|") for line in sys.stdin if line.strip()]
cookies = {}


def call(method, path, **options):
    # The session cookie is Secure, so it is carried by hand over loopback HTTP.
    header = "; ".join(f"{key}={value}" for key, value in cookies.items())
    response = httpx2.request(method, "http://127.0.0.1:8000" + path, headers={"Cookie": header},
                              trust_env=False, timeout=20, **options)
    for entry in response.headers.get_list("set-cookie"):
        key, _, value = entry.partition(";")[0].partition("=")
        cookies[key] = value
    return response


token = re.search(r"name=\"csrf\" value=\"([^\"]+)\"", call("GET", "/login").text)[1]
login = {"csrf": token, "password": "relance-simulator"}
assert call("POST", "/login", data=login).status_code == 303
items, review = call("GET", "/items"), call("GET", "/knowledge")
assert items.status_code == review.status_code == 200
assert any(f"action=\"/items/{scope}/{ref}\"" in items.text
           for table, scope, ref in rows if table == "items"), "no demo item is shown"
shown = [ref for table, scope, ref in rows
         if table == "knowledge" and f"/knowledge/{scope}/{ref}/decision" in review.text]
assert shown, "no demo candidate is shown"
print(shown[0])
')"

echo "demo: typing commands in Note to Self"
digest="$(phone ask digest "Digest, ")"
echo "  $digest" | cut -c1-200
mapfile -t refs < <(grep -oE '(open:|;) [0-9]+ ' <<<"$digest" | grep -oE '[0-9]+')
(( ${#refs[@]} >= 2 )) || fail "the digest lists fewer than two items"
first="${refs[0]}" second="${refs[1]}"
phone ask "done $first" "Done: $first " | cut -c1-200
phone ask "snooze $second 2d" "Snoozed until " | cut -c1-200
phone ask "approve $candidate" "Approved candidate $candidate."

state="$(sql "SELECT
  (SELECT status || ' ' || resolution FROM crm.items WHERE ref = $first),
  (SELECT status || ' ' || (snoozed_until > now()) FROM crm.items WHERE ref = $second),
  (SELECT candidate.status || ' ' || count(note.id) FROM knowledge.candidates candidate
     LEFT JOIN knowledge.notes note ON note.candidate_id = candidate.id
    WHERE candidate.ref = $candidate GROUP BY candidate.status)")"
[[ "$state" == "done user|snoozed true|approved 1" ]] || fail "the commands left: $state"

phone audit
echo "demo: ok"
