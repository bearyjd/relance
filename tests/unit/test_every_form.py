"""Every route that changes something needs a session, the form token and a known Host.

The table must name each route of the application, so a new form cannot be left out.
"""

import re
import secrets
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.responses import Response
from starlette.routing import Mount, Route

from relance.crm.corrections import CorrectionStore
from relance.crm.items import ItemStore
from relance.crm.people import FIELDS as PROFILE_FIELDS
from relance.db.fields import FieldProtector
from relance.ingest.store import IngestStore
from relance.knowledge.candidates import CandidateStore
from relance.web.auth import Sessions
from relance.web.browser import SESSION, create_app
from relance.web.contacts import Contacts
from relance.web.item_views import ItemViews
from relance.web.knowledge_views import KnowledgeViews
from relance.web.labelling import FIELDS, Labelling
from relance.web.merges import Merges
from relance.web.purges import Purges
from relance.web.search import SearchStore

HOST = "https://relance.example.test"
CSRF = "fixture-csrf"
SCOPE = uuid4()
VERSION = {"version": "2026-02-03T00:00:00+00:00", "evidence": "0" * 64}
# Each form with answers that are valid apart from the token.
FORMS: dict[str, dict[str, str]] = {
    "/logout": {},
    "/items/{conversation}/{ref}": {"action": "done", **VERSION},
    "/search": {"term": "example", "conversation": ""},
    "/contacts/suggestions/{decision}": {"whatsapp": str(SCOPE), "signal": str(SCOPE)},
    "/contacts/merges/{merge_id}/undo": {},
    "/contacts/{contact}/vip": {"vip": "on"},
    "/contacts/{contact}/circle": {"circle": "work"},
    "/contacts/{contact}/talked": {"seen": ""},
    "/contacts/{contact}/later": {"seen": ""},
    "/contacts/{contact}/suggest": {},
    "/contacts/{contact}/dismiss-reconnect": {},
    "/contacts/{contact}/profile": dict.fromkeys(PROFILE_FIELDS, ""),
    "/contacts/{contact}/notes": {"subject": "A", "body": "B", "conversation": str(SCOPE)},
    "/knowledge/{conversation}/{ref}/decision": {"action": "approve", "version": "1"},
    "/knowledge/{conversation}/{ref}/edit": {"version": "1", "subject": "A", "body": "B"},
    "/label/{conversation}/segment": dict.fromkeys(FIELDS, ""),
    "/settings/enable": {"id": "example", "kind": "group", "knowledge": "no"},
    "/settings/{conversation}/knowledge": {"knowledge": "yes"},
    "/settings/{conversation}/disable": {},
    "/settings/new-chats": {"enable": "yes"},
    "/settings/whatsapp": {"title": "Example", "kind": "direct", "knowledge": "no"},
    "/settings/{conversation}/enable": {"knowledge": "no"},
    "/settings/bridge": {
        "room": "!example:example.test",
        "title": "Example",
        "kind": "direct",
        "knowledge": "no",
    },
    "/purge/{kind}/{target}": {"seen": "0", "confirm": "purge"},
    "/conversations/{conversation}/import": {},
    "/conversations/{conversation}/import/{identifier}/dates": {"order": "dmy"},
    "/conversations/{conversation}/import/{identifier}": {"order": "dmy", "owner": "none"},
}
UPLOAD = "/conversations/{conversation}/import"
PATH = {
    "ref": "1",
    "merge_id": "1",
    "decision": "confirm",
    "kind": "contact",
    "identifier": "example",
}
# What a refused request may call: the checks themselves, and the list of conversations, which
# the upload form reads before it accepts any bytes.
READS = {"active", "csrf", "configured_conversations"}


class Site:
    """The whole application with every optional part switched on, over recording stand-ins."""

    def __init__(self) -> None:
        self.calls = MagicMock()
        self.token = secrets.token_urlsafe(32)
        parts = {
            name: MagicMock(spec=kind)
            for name, kind in {
                "store": IngestStore,
                "sessions": Sessions,
                "item_views": ItemViews,
                "items": ItemStore,
                "search": SearchStore,
                "contacts": Contacts,
                "corrections": CorrectionStore,
                "knowledge_views": KnowledgeViews,
                "candidates": CandidateStore,
                "labelling": Labelling,
                "merges": Merges,
                "purges": Purges,
            }.items()
        }
        parts["discovery"] = MagicMock()
        for name, part in parts.items():
            self.calls.attach_mock(part, name)
        store, sessions, discovery = (parts.pop(n) for n in ("store", "sessions", "discovery"))
        store.configured_conversations.return_value = [
            {"id": SCOPE, "channel": "whatsapp", "external_id": "example", "enabled": True}
            | {"type": "direct", "title": "Example", "knowledge_enabled": False}
        ]
        sessions.active.side_effect = lambda token: token == self.token
        sessions.csrf.return_value = CSRF
        sessions.device_token.return_value = "fixture-device"
        sessions.authorized_read.side_effect = lambda _token, read: read(MagicMock())
        sessions.authorized_write.side_effect = lambda _token, write: write(MagicMock())
        parts["search"].render.side_effect = lambda _term, _scope, _draw: Response("Example")
        discovery.list_conversations = AsyncMock(
            return_value=[{"id": "example", "type": "group", "name": "Example"}]
        )
        self.app: FastAPI = create_app(
            store,
            sessions,
            discovery,
            ["relance.example.test"],
            protector=FieldProtector(secrets.token_bytes(32)),
            bridge=True,
            **parts,
        )

    def send(
        self, method: str, route: str, *, token: str = "", csrf: str = CSRF, host: str = HOST
    ) -> tuple[int, set[str]]:
        """Return the status and the names of the methods the request called."""
        self.calls.reset_mock()
        path = re.sub(r"{(\w+)}", lambda found: PATH.get(found[1], str(SCOPE)), route)
        params = {"start": str(SCOPE), "end": str(SCOPE)} if route.startswith("/label/") else None
        client = TestClient(self.app, base_url=host, follow_redirects=False)
        client.cookies.set(SESSION, token, domain="relance.example.test")
        response: httpx2.Response = client.request(
            method,
            path,
            params=params,
            data={"csrf": csrf, **FORMS.get(route, {})} if method == "POST" else None,
            files={"file": ("a.txt", b"Example", "text/plain")} if route == UPLOAD else None,
        )
        called = {name.split(".")[1] for name, _, _ in self.calls.mock_calls if "." in name}
        return response.status_code, called


@pytest.fixture(scope="module")
def site() -> Site:
    return Site()


def test_the_table_names_every_route_that_changes_something(site: Site) -> None:
    writers = set()
    for route in site.app.routes:
        if isinstance(route, Mount):
            assert route.path == "/assets"
            continue
        assert isinstance(route, Route) and route.methods is not None
        assert route.methods <= {"GET", "HEAD", "POST"}
        if "POST" in route.methods:
            writers.add(route.path)
    # Signing in has no session yet, so it has its own token: see test_web_browser.py.
    assert writers == FORMS.keys() | {"/login"}


@pytest.mark.parametrize("route", FORMS)
def test_a_form_needs_a_session_and_its_token(site: Site, route: str) -> None:
    for token in ("", secrets.token_urlsafe(32)):
        status, called = site.send("POST", route, token=token)
        assert status == 401 and called <= READS
    for csrf in ("", "wrong", site.token):
        status, called = site.send("POST", route, token=site.token, csrf=csrf)
        assert status == 403 and called <= READS
    # The same answers get past both checks with the right token, so it is what was missing.
    status, called = site.send("POST", route, token=site.token)
    if "{identifier}" in route:
        assert status == 409  # No upload is held under this name.
    else:
        assert status in {200, 303, 422} and (called - READS or route == UPLOAD)


def test_an_unknown_host_reaches_no_route(site: Site) -> None:
    routes = [route for route in site.app.routes if isinstance(route, Route)]
    assert len(routes) > len(FORMS)
    for route in routes:
        method = "POST" if "POST" in (route.methods or ()) else "GET"
        for host in ("https://unexpected.example.test", "https://relance.example.test.invalid"):
            status, called = site.send(method, route.path, token=site.token, host=host)
            assert status == 400 and called == set()
