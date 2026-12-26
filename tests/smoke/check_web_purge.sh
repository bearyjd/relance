#!/usr/bin/env bash
# Purge a fictional conversation over HTTP. The deployed worker removes it, after a restart too.
set -euo pipefail
read -r -a engine <<<"${COMPOSE:-docker compose}"
stack=("${engine[@]}" -p relance-smoke -f compose.yaml)
sql() { "${stack[@]}" exec -T postgres psql -U relance -d relance -qAt -v ON_ERROR_STOP=1 -c "$1"; }

# With the worker stopped, the request must survive on its own.
"${stack[@]}" stop worker >/dev/null
"${stack[@]}" exec -T web python - <<'PY'
import re

import httpx2

BASE = "http://127.0.0.1:8000"
EXPORT = b"20/12/2025, 09:15 - Quillon: canary-purge-body\n"


def find(pattern: str, source: str) -> str:
    found = re.search(pattern, source)
    assert found is not None, pattern
    return found[1]


cookies: dict[str, str] = {}


def call(method: str, path: str, **options):
    header = "; ".join(f"{key}={value}" for key, value in cookies.items())
    response = httpx2.request(
        method, BASE + path, headers={"Cookie": header}, trust_env=False, timeout=20, **options
    )
    for line in response.headers.get_list("set-cookie"):
        key, _, value = line.partition(";")[0].partition("=")
        cookies[key] = value
    return response


CSRF = r'name="csrf" value="([^"]+)"'
login = {"csrf": find(CSRF, call("GET", "/login").text), "password": "relance-simulator"}
assert call("POST", "/login", data=login).status_code == 303
csrf = find(CSRF, call("GET", "/settings").text)
created = call("POST", "/settings/whatsapp",
               data={"csrf": csrf, "title": "Purge chat", "kind": "direct", "knowledge": "no"})
page = created.headers["location"]
upload = call("POST", page, data={"csrf": csrf}, files={"file": ("chat.txt", EXPORT)})
action = find(r'action="(/conversations/[^"]+/import/[^"]+)"', upload.text)
stored = call("POST", action, data={"csrf": csrf, "order": "dmy", "owner": "none"})
assert stored.status_code == 303, stored.status_code

purge = f"/purge/conversation/{page.split('/')[2]}"
shown = call("GET", purge)
assert shown.status_code == 200 and "Quillon" in shown.text
seen = {"csrf": csrf, "seen": find(r'name="seen" value="(\w+)"', shown.text)}
assert call("POST", purge, data=seen).status_code == 422
assert call("POST", purge, data={**seen, "confirm": "purge"}).status_code == 303
assert call("GET", purge).status_code == 404
assert "Purges in progress" in call("GET", "/settings").text
PY
[[ "$(sql "SELECT count(*) FROM core.purges WHERE cleared_at IS NULL")" == 1 ]]
"${stack[@]}" start worker >/dev/null
for _ in $(seq 60); do
  left="$(sql "SELECT (SELECT count(*) FROM core.purges)
                    + (SELECT count(*) FROM ingest.conversations WHERE purging OR title = 'Purge chat')
                    + (SELECT count(*) FROM ingest.contacts WHERE display_name = 'Quillon')")"
  [[ "$left" == 0 ]] && exit 0
  sleep 1
done
echo "the purge did not finish" >&2
exit 1
