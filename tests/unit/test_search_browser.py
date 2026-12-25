import secrets
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from relance.ingest.store import IngestStore
from relance.web.auth import Sessions
from relance.web.browser import SESSION, create_app
from relance.web.search import Matches, SearchStore, SearchTimedOut, SearchUnavailable


def test_search_requires_owner_and_csrf_and_does_not_redirect_the_query() -> None:
    store = MagicMock(spec=IngestStore)
    sessions = MagicMock(spec=Sessions)
    search = MagicMock(spec=SearchStore)
    token = secrets.token_urlsafe(32)
    scope = uuid4()
    sessions.active.side_effect = lambda value: value == token
    sessions.csrf.return_value = "fixture"
    store.configured_conversations.return_value = [
        {"id": scope, "enabled": True, "title": "Synthetic visible"},
        {"id": uuid4(), "enabled": False, "title": "Synthetic hidden"},
    ]
    matches = Matches(
        [
            {
                "kind": "ask",
                "summary": "<synthetic result>",
                "conversation_id": scope,
                "title": "Fixture",
            }
        ],
        [],
        [],
    )
    search.render.side_effect = lambda term, selected, draw: draw(
        matches, store.configured_conversations.return_value[:1]
    )
    app = create_app(store, sessions, MagicMock(), ["relance.example.test"], search=search)
    with TestClient(app, base_url="https://relance.example.test", follow_redirects=False) as web:
        form = {"csrf": "fixture", "term": "synthetic request", "conversation": str(scope)}
        assert web.get("/search").headers["location"] == "/login"
        assert web.post("/search", data=form).status_code == 401
        web.cookies.set(SESSION, token, domain="relance.example.test")
        page = web.get("/search")
        assert page.status_code == 200 and "Synthetic hidden" not in page.text
        assert web.post("/search", data={**form, "csrf": "invalid"}).status_code == 403
        assert web.post("/search", data={**form, "term": "x"}).status_code == 422
        search.render.assert_not_called()
        result = web.post("/search", data=form)
        assert result.status_code == 200 and "location" not in result.headers
        assert "&lt;synthetic result&gt;" in result.text
        assert result.headers["cache-control"] == "no-store"
        assert search.render.call_args.args[:2] == ("synthetic request", scope)
        search.render.side_effect = SearchUnavailable
        assert web.post("/search", data=form).status_code == 404

        search.render.side_effect = SearchTimedOut
        assert web.post("/search", data=form).json() == {"detail": "Search timed out"}


@pytest.mark.parametrize(("ref", "cursor"), [(7, "1000000-6"), (1, "999999-1")])
def test_a_candidate_result_is_inert_and_its_review_link_starts_at_it(
    ref: int, cursor: str
) -> None:
    store = MagicMock(spec=IngestStore)
    sessions = MagicMock(spec=Sessions)
    search = MagicMock(spec=SearchStore)
    token = secrets.token_urlsafe(32)
    sessions.active.side_effect = lambda value: value == token
    sessions.csrf.return_value = "fixture"
    candidate = {
        "subject": "<synthetic subject>",
        "body": "<synthetic body>",
        "conversation_id": uuid4(),
        "title": "Fixture",
        "channel": "signal",
        "ref": ref,
        "created_us": 1000000,
    }
    search.render.side_effect = lambda term, selected, draw: draw(
        Matches([], [], [], candidates=[candidate]), []
    )
    app = create_app(
        store,
        sessions,
        MagicMock(),
        ["relance.example.test"],
        search=search,
        knowledge_views=MagicMock(),
    )
    with TestClient(app, base_url="https://relance.example.test") as web:
        web.cookies.set(SESSION, token, domain="relance.example.test")
        page = web.post(
            "/search", data={"csrf": "fixture", "term": "synthetic", "conversation": ""}
        )
    assert "Pending candidates" in page.text and "No matches" not in page.text
    assert "&lt;synthetic subject&gt;" in page.text and "<synthetic" not in page.text
    assert f'href="/knowledge?after={cursor}"' in page.text
