#!/usr/bin/env bash
# Back up the running stack, restore it into a second, empty project, and check that the copy
# answers, opens a message body, and stays isolated until it is released. The vault then removes a
# note file that the restored database does not know.
set -euo pipefail
read -r -a engine <<<"${COMPOSE:-docker compose}"
files=(-f compose.yaml -f compose.backup.yaml)
stack=("${engine[@]}" -p relance-smoke "${files[@]}")
copy=("${engine[@]}" -p relance-smoke-copy "${files[@]}")
port=18766
RELANCE_BACKUP_DIR="$(mktemp -d)"
export RELANCE_BACKUP_DIR
chmod 0777 "$RELANCE_BACKUP_DIR"
cleanup() {
  RELANCE_PORT=$port "${copy[@]}" down -v >/dev/null 2>&1 || true
  rm -rf "$RELANCE_BACKUP_DIR"
}
trap cleanup EXIT
fail() { echo "$1" >&2; exit 1; }

identity="$("${stack[@]}" exec -T web python -c \
  'from pyrage import x25519; print(x25519.Identity.generate())' | tr -d '\r')"
RELANCE_BACKUP_RECIPIENT="$("${stack[@]}" exec -T web python -c \
  'from pyrage import x25519; print(x25519.Identity.from_str(input()).to_public())' \
  <<<"$identity" | tr -d '\r')"
export RELANCE_BACKUP_RECIPIENT

"${stack[@]}" run --rm -T backup </dev/null
names=("$RELANCE_BACKUP_DIR"/relance-*.age)
[[ ${#names[@]} == 1 && -f "${names[0]}" ]] || fail "no backup was written"
name="$(basename "${names[0]}")"

export RELANCE_PORT=$port
"${copy[@]}" up -d postgres
for _ in $(seq 60); do
  "${copy[@]}" exec -T postgres pg_isready -q -h 127.0.0.1 -U relance && break
  sleep 1
done
"${stack[@]}" exec -T ingest cat /run/relance/field/value </dev/null |
  "${copy[@]}" run --rm -T --no-deps migrate python -m relance.deploy field-key
restore() { "${copy[@]}" run --rm -T recovery restore "$name"; }
if restore <<<"$RELANCE_BACKUP_RECIPIENT"; then fail "a restore ran without the identity"; fi
restore <<<"$identity"
if restore <<<"$identity"; then fail "a restore overwrote a database"; fi

"${copy[@]}" up -d web
body="$(curl -fsS --retry 60 --retry-delay 1 --retry-all-errors "http://127.0.0.1:$port/healthz")"
[[ "$body" == '{"status":"ok"}' ]] || fail "the restored web page does not answer"
"${copy[@]}" exec -T web python - <<'PY'
from pathlib import Path

import psycopg

from relance import deploy
from relance.db.fields import FieldProtector

protector = FieldProtector.from_file(Path("/run/relance/field/value"))
with psycopg.connect(deploy.database_url("web")) as connection:
    rows = connection.execute(
        "SELECT id, body_enc, key_version FROM ingest.messages WHERE body_enc IS NOT NULL"
    ).fetchall()
    enabled = connection.execute("SELECT count(*) FROM ingest.conversations WHERE enabled")
    assert enabled.fetchone() == (0,)
assert rows and all(protector.reveal("message", r[0], r[1], key_version=r[2]) for r in rows)
PY
relay() {
  "${copy[@]}" run --rm -T --no-deps relay python -c \
    'from relance import deploy; deploy.check_binding(deploy.database_url("relay"), keyed=False)' \
    </dev/null
}
if relay 2>/dev/null; then fail "the relay accepted an isolated copy"; fi
"${copy[@]}" run --rm -T --no-deps vault python - <<'PY'
from pathlib import Path

folder = Path("/run/relance/vault/people")
folder.mkdir(exist_ok=True)
key = "00000000-0000-4000-8000-0000000000bb"
(folder / f"late-note-{key}.md").write_text(f"---\nrelance_id: {key}\n---\n")
(folder / "My own page.md").write_text("Not a note")
PY
"${copy[@]}" run --rm -T recovery release --deletions-reapplied </dev/null
relay
"${copy[@]}" up -d --no-deps vault
"${copy[@]}" exec -T vault python - <<'PY'
import time
from pathlib import Path

folder = Path("/run/relance/vault/people")
for _ in range(60):
    if [path.name for path in folder.iterdir()] == ["My own page.md"]:
        break
    time.sleep(1)
else:
    raise SystemExit("The vault kept a note that the restored database does not know")
PY
