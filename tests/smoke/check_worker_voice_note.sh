#!/usr/bin/env bash
# Runs after check_signal.sh, whose replay holds one voice note for the enabled direct chat. The
# default stack has no extraction, so only the rule can have made an item of it.
set -euo pipefail
read -r -a engine <<<"${COMPOSE:-docker compose}"
stack=("${engine[@]}" -p relance-smoke -f compose.yaml)
sql() { "${stack[@]}" exec -T postgres psql -qtA -v ON_ERROR_STOP=1 -U relance -d relance; }

raised="$(sql <<'SQL'
SELECT item.kind, item.status, item.summary LIKE 'Voice note from _%', message.kind
  FROM crm.items item JOIN crm.item_sources link ON link.item_id = item.id
  JOIN ingest.messages message ON message.id = link.message_id;
SQL
)"
[[ "$raised" == "fyi|open|t|voice_note" ]] || { echo "unexpected items: $raised" >&2; exit 1; }
# Later checks compare the stored items with the corpus. The event was collected, so it stays gone.
sql <<'SQL'
DELETE FROM crm.items WHERE kind = 'fyi';
SQL
