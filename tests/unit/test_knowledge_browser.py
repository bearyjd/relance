import secrets
from unittest.mock import MagicMock
from uuid import uuid4

from fastapi.testclient import TestClient

from relance.ingest.store import IngestStore
from relance.knowledge.candidates import (
    Action,
    CandidateNotFound,
    CandidateStore,
    CandidateText,
    InvalidDecision,
)
from relance.web.auth import Sessions
from relance.web.browser import SESSION, create_app
from relance.web.knowledge_views import KnowledgeViews


def test_knowledge_pages_are_owner_only_and_decide_in_the_session_transaction() -> None:
    sessions = MagicMock(spec=Sessions)
    views = MagicMock(spec=KnowledgeViews)
    candidates = MagicMock(spec=CandidateStore)
    txn = MagicMock()
    conversation, source = uuid4(), uuid4()
    token = secrets.token_urlsafe(32)
    csrf = "fixture-csrf"
    sessions.active.side_effect = lambda supplied: supplied == token
    sessions.csrf.return_value = csrf
    sessions.authorized_write.side_effect = lambda supplied, write: write(txn)
    sessions.authorized_read.side_effect = lambda supplied, read: read(txn)
    candidate = {
        "conversation_id": conversation,
        "ref": 1,
        "kind": "decision",
        "subject": "<synthetic subject>",
        "body": "<synthetic body>",
        "title": "Fixture",
        "confidence": 0.9,
        "status": "pending",
        "revision": 2,
        "current": True,
        "source_ids": [source],
        "created_us": 1_700_000_000_000_000,
    }
    note = uuid4()
    views.render_review.side_effect = lambda _tx, draw, status, after: draw([candidate], True)
    views.render_notes.side_effect = lambda _tx, draw, after: draw(
        [
            {
                "id": note,
                "created_us": 5,
                "subject": "<synthetic note>",
                "body": "Synthetic",
                "conversation_id": None,
            }
        ],
        True,
    )
    app = create_app(
        MagicMock(spec=IngestStore),
        sessions,
        MagicMock(),
        ["relance.example.test"],
        knowledge_views=views,
        candidates=candidates,
    )
    with TestClient(app, base_url="https://relance.example.test", follow_redirects=False) as web:
        decision = f"/knowledge/{conversation}/1/decision"
        edit = f"/knowledge/{conversation}/1/edit"
        approve = {"version": "2", "action": "approve", "csrf": csrf}
        assert web.get("/knowledge").headers["location"] == "/login"
        assert web.get("/notes").status_code == 303
        assert web.post(decision, data=approve).status_code == 401
        web.cookies.set(SESSION, token, domain="relance.example.test")
        page = web.get("/knowledge").text
        assert "&lt;synthetic subject&gt;" in page and "Approve" in page
        assert f"/conversations/{conversation}/messages/{source}" in page
        candidate.update(current=False, subject=None, body=None, source_ids=[])
        stale = web.get("/knowledge").text
        assert 'value="approve"' not in stale and "candidate-edit" not in stale
        assert "Its text is hidden" in stale and str(source) not in stale
        assert 'href="/knowledge?view=pending&amp;after=1700000000000000-1"' in stale
        rejected = web.get("/knowledge?view=rejected&after=0-7")
        assert rejected.status_code == 200
        assert "view=rejected&amp;after=1700000000000000-1" in rejected.text
        assert views.render_review.call_args.kwargs == {"status": "rejected", "after": (0, 7)}
        assert web.get("/knowledge?view=other").status_code == 404
        for cursor in ("7", "1-0", "1-07", "01-1", "-1-1", "1-x", f"1-{2**63}", f"{2**63}-1"):
            assert web.get(f"/knowledge?after={cursor}").status_code == 404
        notes_page = web.get("/notes").text
        assert "&lt;synthetic note&gt;" in notes_page and f"/notes?after=5-{note}" in notes_page
        assert web.get(f"/notes?after=5-{note}").status_code == 200
        assert views.render_notes.call_args.kwargs == {"after": (5, note)}
        for cursor in (str(note), "5-not-a-note", f"x-{note}", f"{2**63}-{note}"):
            assert web.get(f"/notes?after={cursor}").status_code == 404
        assert web.post(decision, data={**approve, "csrf": "wrong"}).status_code == 403
        assert web.post(decision, data={**approve, "action": "edit"}).status_code == 422
        for version in ("0", "01", "x", str(2**63)):
            assert web.post(decision, data={**approve, "version": version}).status_code == 422
        blank = {"version": "2", "subject": " ", "body": "Fixture", "csrf": csrf}
        assert web.post(edit, data=blank).status_code == 422
        candidates.decide.assert_not_called()
        body = "☀" * 3000
        changed = {"version": "2", "subject": " Fixture ", "body": body, "csrf": csrf}
        assert web.post(edit, data=changed).headers["location"] == "/knowledge"
        candidates.decide.assert_called_once_with(
            conversation,
            1,
            Action.EDIT,
            expected_revision=2,
            text=CandidateText("Fixture", body),
            transaction=txn,
        )
        assert web.post(decision, data=approve).status_code == 303
        candidates.decide.assert_called_with(
            conversation, 1, Action.APPROVE, expected_revision=2, text=None, transaction=txn
        )
        candidates.decide.side_effect = InvalidDecision("Synthetic", code="rejected_match")
        refused = web.post(decision, data=approve)
        assert refused.status_code == 409 and "Undo it under Rejected" in refused.text
        candidates.decide.side_effect = InvalidDecision("Synthetic", code="unknown")
        assert "Reload" in web.post(decision, data=approve).text
        candidates.decide.side_effect = CandidateNotFound
        assert web.post(decision, data={**approve, "action": "reject"}).status_code == 404


def test_knowledge_pages_are_absent_unless_configured() -> None:
    sessions = MagicMock(spec=Sessions)
    token = secrets.token_urlsafe(32)
    sessions.active.side_effect = lambda supplied: supplied == token
    sessions.csrf.return_value = "fixture-csrf"
    app = create_app(MagicMock(spec=IngestStore), sessions, MagicMock(), ["relance.example.test"])
    with TestClient(app, base_url="https://relance.example.test", follow_redirects=False) as web:
        web.cookies.set(SESSION, token, domain="relance.example.test")
        assert web.get("/knowledge").status_code == 404
        assert web.get("/notes").status_code == 404
        decision = {"version": "1", "action": "approve", "csrf": "fixture-csrf"}
        assert web.post(f"/knowledge/{uuid4()}/1/decision", data=decision).status_code == 404
