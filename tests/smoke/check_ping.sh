#!/usr/bin/env bash
# The deployed gateway takes a ping request from the relay. With the default settings it is off.
set -euo pipefail
read -r -a engine <<<"${COMPOSE:-docker compose}"
stack=("${engine[@]}" -p relance-smoke -f compose.yaml)

"${stack[@]}" exec -T gateway python - <<'PY'
import os
assert os.environ["RELANCE_NTFY_HIGHLIGHTS"] == "false"
assert os.environ["RELANCE_SIGNAL_NOTIFY_SELF"] == "false"
PY
"${stack[@]}" exec -T relay python - <<'PY'
import os
from pathlib import Path
import httpx2

token = Path(os.environ["RELANCE_GATEWAY_SEND_TOKEN_FILE"]).read_text().strip()
with httpx2.Client(base_url=os.environ["RELANCE_GATEWAY_ORIGIN"], timeout=20) as client:
    assert client.post("/ping").status_code == 401
    response = client.post("/ping", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 204 and not response.content
PY
