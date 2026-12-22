#!/usr/bin/env bash
# Send one digest from the deployed relay to the simulated Signal account, at a simulated time.
set -euo pipefail
read -r -a engine <<<"${COMPOSE:-docker compose}"
stack=("${engine[@]}" -p relance-smoke -f compose.yaml)
sql() { "${stack[@]}" exec -T postgres psql -q -v ON_ERROR_STOP=1 -U relance -d relance; }

sql <<'SQL'
INSERT INTO ingest.conversations (id, channel, external_id, type, title, enabled)
VALUES ('00000000-0000-4000-8000-00000000d1e5', 'signal', 'smoke-scheduler', 'direct',
        'Example contact', true);
INSERT INTO crm.items (kind, channel, conversation_id, summary, confidence, created_at, updated_at)
VALUES ('ask', 'signal', '00000000-0000-4000-8000-00000000d1e5', 'Read https://leak.test/a', 0.9,
        '2026-03-03', '2026-03-03');
SQL
"${stack[@]}" exec -T relay python - <<'PY'
import asyncio
import os
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID
import httpx2
import psycopg
from psycopg.conninfo import make_conninfo
from relance.relay.highlights import Rules, web_origin
from relance.relay.scheduler import Scheduler
from relance.relay.service import ZONE, Relay
from relance.relay.store import RelayStore

urllib.request.urlopen("http://127.0.0.1:8000/healthz", timeout=5).close()
url = make_conninfo(host="postgres", dbname="relance", user="relance_relay",
                    password=Path("/run/relance/relay-db/value").read_text())
sent = []

class Seen(Relay):
    async def transmit(self, outbound, text):
        sent.append(text)
        await super().transmit(outbound, text)

async def ticks():
    token = Path(os.environ["RELANCE_GATEWAY_SEND_TOKEN_FILE"]).read_text().strip()
    origin = web_origin(os.environ["RELANCE_WEB_ORIGIN"])
    async with httpx2.AsyncClient(base_url=os.environ["RELANCE_GATEWAY_ORIGIN"], timeout=20) as client:
        relay = Seen(RelayStore(url), client, token, UUID(os.environ["RELANCE_SIGNAL_OWNER_ACI"]))
        for minute in (0, 30, 31):
            clock = datetime(2026, 3, 4, 6 if minute == 0 else 7, minute, tzinfo=UTC)
            await Scheduler(relay, RelayStore(url), Rules(ZONE), origin, clock=lambda: clock).tick()

asyncio.run(ticks())
digests = [text for text in sent if text.startswith("Digest: ")]
assert len(digests) == 1, "The digest was not sent exactly once"
assert "Example contact: Read [link]" in digests[0] and "leak" not in digests[0]
with psycopg.connect(url) as connection:
    assert connection.execute(
        "SELECT o.sent_ts_ms IS NOT NULL FROM relay.highlights h "
        "JOIN relay.outbound o ON o.id = h.outbound_id "
        "WHERE h.kind = 'digest' AND h.key = '2026-03-04'").fetchall() == [(True,)]
PY
sql <<'SQL'
DELETE FROM crm.items WHERE conversation_id = '00000000-0000-4000-8000-00000000d1e5';
DELETE FROM ingest.conversations WHERE id = '00000000-0000-4000-8000-00000000d1e5';
SQL
