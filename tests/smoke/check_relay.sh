#!/usr/bin/env bash
set -euo pipefail
read -r -a engine <<<"${COMPOSE:-docker compose}"
stack=("${engine[@]}" -p relance-smoke -f compose.yaml)

"${stack[@]}" exec -T relay python - <<'PY'
import asyncio
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from uuid import UUID
import httpx2
import psycopg
from psycopg.conninfo import make_conninfo
from relance.relay.service import Message, Relay
from relance.relay.store import Ref, RelayStore

assert not Path("/run/relance/field").exists() and not Path("/run/relance/socket").exists()
for _ in range(30):
    try:
        urllib.request.urlopen("http://127.0.0.1:8000/healthz", timeout=5).close()
        break
    except urllib.error.URLError:
        time.sleep(1)
else:
    raise SystemExit("The relay did not become healthy")
url = make_conninfo(host="postgres", dbname="relance", user="relance_relay",
                    password=Path("/run/relance/relay-db/value").read_text())
with psycopg.connect(url) as connection:
    assert connection.execute(
        "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname IN ('ingest', 'crm', 'knowledge') AND c.relkind IN ('r', 'v') "
        "AND has_any_column_privilege(c.oid, 'SELECT, INSERT, UPDATE')").fetchone() == (0,)
store = RelayStore(url)

async def post():
    token = Path(os.environ["RELANCE_GATEWAY_SEND_TOKEN_FILE"]).read_text().strip()
    async with httpx2.AsyncClient(base_url=os.environ["RELANCE_GATEWAY_ORIGIN"], timeout=20) as client:
        relay = Relay(store, client, token, UUID(os.environ["RELANCE_SIGNAL_OWNER_ACI"]))
        await relay.post(Message("digest", "done 12", (Ref("item", 12),)))

asyncio.run(post())
with psycopg.connect(url) as connection:
    [(stamp,)] = connection.execute("SELECT sent_ts_ms FROM relay.outbound").fetchall()
assert store.sent_refs(stamp) == (Ref("item", 12),)
PY
# Every ingest subscription replays the fixtures, which hold one old Note to Self command.
# However often the relay sees it, it is recorded once and never run.
"${stack[@]}" stop ingest
sleep 5
"${stack[@]}" start ingest
"${stack[@]}" exec -T relay python - <<'PY'
import time
from pathlib import Path
import psycopg
from psycopg.conninfo import make_conninfo

url = make_conninfo(host="postgres", dbname="relance", user="relance_relay",
                    password=Path("/run/relance/relay-db/value").read_text())
for _ in range(30):
    with psycopg.connect(url) as connection:
        rows = connection.execute("SELECT verb, outcome FROM relay.commands").fetchall()
    if rows:
        break
    time.sleep(1)
assert rows == [("note", "expired")], "The relay did not see the replayed command"
PY
