#!/usr/bin/env bash
# The Matrix bridge adapter is off in the default stack.
set -euo pipefail
read -r -a engine <<<"${COMPOSE:-docker compose}"
stack=("${engine[@]}" -p relance-smoke -f compose.yaml)

"${stack[@]}" exec -T ingest python - <<'PY'
import os
from uuid import uuid4

from relance.ingest.app import bridge_from_env

assert "RELANCE_MATRIX_BRIDGE" not in os.environ
assert bridge_from_env("unused", None, uuid4()) is None
PY
"${stack[@]}" exec -T web python -c 'import os; assert "RELANCE_MATRIX_BRIDGE" not in os.environ'
