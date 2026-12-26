#!/usr/bin/env bash
# Import a fictional export over HTTP into the running stack, as the owner.
set -euo pipefail
read -r -a engine <<<"${COMPOSE:-docker compose}"
stack=("${engine[@]}" -p relance-smoke -f compose.yaml)

"${stack[@]}" exec -T web python - <<'PY'
import re
from pathlib import Path

import httpx2

BASE = "http://127.0.0.1:8000"
EXPORT = (
    b"20/12/2025, 09:15 - Dana: canary-smoke-body\n"
    b"20/12/2025, 09:15 - Robin: yes\n"
    b"20/12/2025, 09:15 - Robin: yes\n"
)


def find(pattern: str, source: str) -> str:
    found = re.search(pattern, source)
    assert found is not None, pattern
    return found[1]


cookies: dict[str, str] = {}


def call(method: str, path: str, **options):
    # The session cookie is Secure, so it is carried by hand over loopback HTTP.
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
               data={"csrf": csrf, "title": "Smoke chat", "kind": "direct", "knowledge": "no"})
assert created.status_code == 303, created.status_code
page = created.headers["location"]
for expected in ("3 added, 0 skipped", "0 added, 3 skipped"):
    upload = call("POST", page, data={"csrf": csrf}, files={"file": ("chat.txt", EXPORT)})
    assert upload.status_code == 200, upload.status_code
    action = find(r'action="(/conversations/[^"]+/import/[^"]+)"', upload.text)
    owner = find(r'value="(\d+)" required(?: checked)?> Robin', upload.text)
    stored = call("POST", action, data={"csrf": csrf, "order": "dmy", "owner": owner})
    assert stored.status_code == 303, stored.status_code
    assert expected in call("GET", page).text
messages = call("GET", page.removesuffix("/import")).text
assert messages.count("<p>yes</p>") == 2 and "canary-smoke-body" in messages
conversation = page.split("/")[2]
assert call("POST", f"/settings/{conversation}/disable", data={"csrf": csrf}).status_code == 303
refused = call("POST", page, data={"csrf": csrf}, files={"file": ("chat.txt", EXPORT)})
assert refused.status_code == 404, refused.status_code
assert not any(path.is_file() for path in Path("/tmp").rglob("*"))
PY
logs="$("${stack[@]}" logs 2>&1)"
[[ -n "$logs" ]] || { echo "no logs to check" >&2; exit 1; }
if [[ "$logs" == *canary-smoke-body* ]]; then
  echo "the upload reached a log" >&2
  exit 1
fi
