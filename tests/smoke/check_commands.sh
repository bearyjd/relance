#!/usr/bin/env bash
set -euo pipefail
read -r -a engine <<<"${COMPOSE:-docker compose}"
stack=("${engine[@]}" -p relance-smoke -f compose.yaml)

# Run one command of each kind with the relay's own database role. Nothing is sent.
"${stack[@]}" exec -T relay python - <<'PY'
import os
from datetime import UTC, datetime
from pathlib import Path
from psycopg.conninfo import make_conninfo
from relance.relay.actions import CommandRunner
from relance.relay.commands import Command, Verb

url = make_conninfo(host="postgres", dbname="relance", user="relance_relay",
                    password=Path("/run/relance/relay-db/value").read_text())
runner = CommandRunner(url, os.environ["RELANCE_WEB_ORIGIN"])
now = datetime.now(UTC)
for command, answer in (
    (Command(Verb.NOTE, text="Smoke example"), "Noted."),
    (Command(Verb.FIND, text="smoke"), "Found 0 items and 1 note, see http://localhost:8000/search"),
    (Command(Verb.OPEN), "0 open, 0 snoozed."),
    (Command(Verb.DIGEST), "Nothing is open."),
    (Command(Verb.DONE, ref=999999, written=now), "There is no item 999999."),
    (Command(Verb.WHY, ref=999999, written=now), "There is no item 999999."),
    (Command(Verb.APPROVE, ref=999999, written=now), "There is no candidate 999999 to review."),
    (Command(Verb.IGNORE, text="Nobody"), "No contact has that name."),
):
    reply = runner.run(command, ()).text
    assert reply == answer, (command.verb, reply)
PY
