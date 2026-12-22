"""Labelling through the web app under the web role, against real consent and erasure."""

import json
import os
import re
import secrets
from pathlib import Path
from uuid import UUID, uuid4

import psycopg
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from psycopg.conninfo import make_conninfo

from relance.db.fields import FieldProtector
from relance.db.migrate import migrate
from relance.deploy import GRANTS
from relance.ingest.store import IngestStore
from relance.web.auth import Sessions
from relance.web.browser import create_app
from relance.web.label_file import LabelFile
from relance.web.labelling import FIELDS, Labelling

ROLE = "relance_label_fixture"


def hidden(page: str, name: str) -> str:
    match = re.search(rf'name="{name}" value="([^"]+)"', page)
    assert match is not None
    return match[1]


def test_labelling_with_web_grants_follows_consent_and_erasure(tmp_path: Path) -> None:
    url = os.environ["DATABASE_URL"]
    migrate(url)
    protector = FieldProtector(secrets.token_bytes(32))
    ingest = IngestStore(url, protector, UUID("00000000-0000-4000-8000-000000000001"))
    password = secrets.token_urlsafe(16)
    sender, other = str(uuid4()), str(uuid4())
    scope = ingest.enable(sender, "direct", "Synthetic labelled", knowledge=True)
    disabled = ingest.enable(other, "direct", "Synthetic withheld", knowledge=True)

    def send(author: str, stamp: int, text: str) -> UUID:
        saved = ingest.ingest(
            {"sourceUuid": author, "dataMessage": {"timestamp": stamp, "message": text}}
        )
        assert saved is not None
        return saved

    first = send(sender, 1760000000000, "Can you send the fixture list")
    erased = send(sender, 1760000000001, "Withdrawn fixture sentence")
    last = send(sender, 1760000000002, "Fixture thanks")
    hidden_message = send(other, 1760000000000, "Withheld fixture sentence")
    assert ingest.disable(disabled)

    def delete(stamp: int) -> None:
        assert ingest.ingest(
            {
                "sourceUuid": sender,
                "dataMessage": {
                    "timestamp": stamp + 100,
                    "remoteDelete": {"timestamp": stamp + 100, "targetTimestamp": stamp},
                },
            }
        )

    delete(1760000000001)
    with psycopg.connect(url) as connection:
        connection.execute(f"DROP ROLE IF EXISTS {ROLE}")
        connection.execute(f"CREATE ROLE {ROLE} LOGIN PASSWORD '{ROLE}'")
        connection.execute(
            "CREATE OR REPLACE VIEW core.compose_deployment AS SELECT '{}'::jsonb AS value"
        )
        for grant in GRANTS:
            if "relance_web" in grant:
                connection.execute(
                    grant.replace("relance_ingest, relance_web", ROLE).replace("relance_web", ROLE)
                )
    restricted = make_conninfo(url, user=ROLE, password=ROLE)
    labelling = Labelling(restricted, protector, LabelFile(tmp_path))
    sessions = Sessions(restricted, PasswordHasher().hash(password))
    target = tmp_path / "data" / "eval" / "labelled.jsonl"
    store = IngestStore(restricted, protector, UUID("00000000-0000-4000-8000-000000000001"))
    try:
        app = create_app(store, sessions, None, ["testserver"], labelling=labelling)  # type: ignore[arg-type]
        client = TestClient(app, base_url="https://testserver", follow_redirects=False)
        segment = f"/label/{scope}/segment?start={first}&end={last}"
        for path in ("/label", f"/label/{scope}", segment):
            assert client.get(path).headers["location"] == "/login"
        assert client.post(segment, data={}).status_code == 401
        challenge = hidden(client.get("/login").text, "csrf")
        assert (
            client.post("/login", data={"csrf": challenge, "password": password}).status_code == 303
        )

        index = client.get("/label")
        assert "Synthetic labelled" in index.text and "Synthetic withheld" not in index.text
        offered = client.get(f"/label/{scope}").text
        assert str(first) in offered and str(last) in offered
        assert str(erased) not in offered and "Withdrawn fixture" not in offered
        assert client.get(f"/label/{disabled}").status_code == 404
        for start, end in ((hidden_message, hidden_message), (first, erased), (first, uuid4())):
            assert client.get(f"/label/{scope}/segment?start={start}&end={end}").status_code == 404
        assert (
            client.get(
                f"/label/{disabled}/segment?start={hidden_message}&end={hidden_message}"
            ).status_code
            == 404
        )

        page = client.get(segment).text
        assert "Withdrawn fixture" not in page
        values = {name: "" for name in FIELDS} | {
            "csrf": hidden(page, "csrf"),
            "digest": hidden(page, "digest"),
            "item_0_kind": "ask",
            "item_0_who": "p1",
            "item_0_src": "m1",
        }
        assert client.post(segment, data=values | {"csrf": "forged"}).status_code == 403
        assert client.post(segment, data=values | {"item_0_src": "m7"}).status_code == 422
        assert not target.exists()
        assert client.post(segment, data=values).status_code == 303
        (line,) = target.read_text().splitlines()
        saved = json.loads(line)
        assert [row["mid"] for row in saved["messages"]] == ["m1", "m2"]
        assert saved["source"] == {"m1": str(first), "m2": str(last)}
        assert "Withdrawn" not in line and sender not in line
        assert "1 labelled segment " in client.get("/label").text

        # A deletion after the page was shown refuses the save and removes the stored copy.
        delete(1760000000002)
        assert client.post(segment, data=values).status_code == 404
        labelling.reconcile()
        assert target.read_text() == ""

        single = f"/label/{scope}/segment?start={first}&end={first}"
        page = client.get(single).text
        values |= {"digest": hidden(page, "digest")}
        assert ingest.disable(scope)
        assert client.post(single, data=values).status_code == 404
        assert client.get(single).status_code == 404
        assert target.read_text() == ""
    finally:
        with psycopg.connect(url) as connection:
            connection.execute("DELETE FROM core.web_sessions")
            connection.execute(f"DROP OWNED BY {ROLE}")
            connection.execute(f"DROP ROLE {ROLE}")
