"""`write N`: what the model is given, what is kept of its answer, and what the owner reads."""

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx2
import pytest

from relance.extraction.local import SUGGEST_PROMPT, LocalProvider
from relance.extraction.suggestions import MAX_SUGGESTION, Request, opener, situation, tidy
from relance.relay.commands import Command, Verb, parse
from relance.relay.drafts import suggestion_wording
from relance.relay.store import TakenSuggestion

REQUEST = Request(uuid4(), uuid4(), [], False, 2, "", "", "")


def test_write_needs_a_typed_person_number() -> None:
    now, zone = MagicMock(), MagicMock()
    assert parse("Write 3", now=now, zone=zone) == Command(Verb.WRITE, ref=3)
    for text in ("write", "write Dana", "write 3 letters", "write 0"):
        assert parse(text, now=now, zone=zone, quoted=True) is None


def test_the_situation_follows_the_wait_and_the_gap() -> None:
    assert situation(REQUEST) == "follow_up"
    assert situation(replace(REQUEST, quiet_days=30)) == "check_in"
    assert situation(replace(REQUEST, quiet_days=90, reply_owed=True)) == "reply_owed"
    assert opener(replace(REQUEST, quiet_days=90)) == "Hi, it has been a while. How are you doing?"


@pytest.mark.parametrize(
    "reply,kept",
    [
        ('"Hi Dana,\nhow are you?"', "Hi Dana, how are you?"),
        ("One. Two! Three? Four.", "One. Two! Three?"),
        ("Fine. " + "x" * MAX_SUGGESTION, "Fine."),
        ("x" * (MAX_SUGGESTION + 1), None),
        ("done 12", None),
        ("write 3", None),
        ("Relance: hello", None),
        ("  \x00 ", None),
        (None, None),
    ],
)
def test_an_answer_is_one_short_line_and_no_command(reply: object, kept: str | None) -> None:
    assert tidy(reply) == kept


def test_the_owner_reads_a_clean_line_to_copy_or_the_reason_there_is_none() -> None:
    taken = TakenSuggestion("Dana", "whatsapp", "See https://sketchy.example/x\nsoon")
    assert suggestion_wording(taken) == (
        "[WA] Suggested message for Dana, for you to edit and send yourself:\nSee [link] soon"
    )
    assert suggestion_wording(replace(taken, channel="signal", reply=None)) == (
        "No suggestion for Dana. Check the chat, then ask again."
    )
    assert "model calls are used up" in suggestion_wording(
        replace(taken, reply=None, over_budget=True)
    )


def test_the_local_model_gets_the_newest_messages_as_data() -> None:
    bodies: list[dict[str, Any]] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("show"):
            return httpx2.Response(200, json={"details": {}})
        bodies.append(json.loads(request.content))
        message = {"role": "assistant", "content": "Bonjour"}
        return httpx2.Response(200, json={"done": True, "message": message})

    model = LocalProvider(
        "ollama",
        "http://127.0.0.1:11434",
        "example",
        local=True,
        transport=httpx2.MockTransport(answer),
    )
    messages = [{"from": "them", "text": f"{number} é " + "x" * 590} for number in range(20)]
    facts: dict[str, object] = {"situation": "check_in", "my_notes": {}, "messages": messages}
    assert asyncio.run(model.suggest(facts)) == "Bonjour"
    [body] = bodies
    system, user = body["messages"]
    assert system == {"role": "system", "content": SUGGEST_PROMPT} and "tools" not in body
    sent = json.loads(user["content"])["messages"]
    assert sent == messages[-len(sent) :] and len(user["content"]) <= 8000


def test_nothing_to_go_on_makes_no_model_call() -> None:
    from relance.extraction.suggestions import Suggester

    model = MagicMock(suggest=AsyncMock())
    writer = Suggester("unused", MagicMock(), model)
    writer._budget = MagicMock()
    assert asyncio.run(writer._write(REQUEST)) == "Hi, how are you doing?"
    model.suggest.assert_not_awaited()
    writer._budget.take.assert_not_called()


def test_one_request_is_answered_each_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    from relance.extraction.suggestions import Suggester

    waiting = [replace(REQUEST, id=uuid4()) for _ in range(3)]
    writer = Suggester("unused", MagicMock(), MagicMock())
    finished = MagicMock()
    monkeypatch.setattr(writer, "_waiting", lambda: waiting)
    monkeypatch.setattr(writer, "_finish", finished)
    assert asyncio.run(writer.run()) == 1
    finished.assert_called_once_with(waiting[0].id, "Hi, how are you doing?")


@pytest.mark.parametrize("writes", [None, False, True])
def test_the_worker_records_whether_it_writes(
    monkeypatch: pytest.MonkeyPatch, writes: bool | None
) -> None:
    from relance import worker

    record = MagicMock()
    monkeypatch.setattr(worker, "record_writing", record)
    monkeypatch.setattr(worker, "prune_drafts", MagicMock(return_value=0))
    jobs = worker.build_jobs(
        "unused", MagicMock(), crm=False, knowledge=False, keep_days=90, writes=writes
    )
    [prune] = [job for job in jobs if job.name == "prune_drafts"]

    async def once() -> None:
        await prune.run(MagicMock())

    asyncio.run(once())
    assert [call.args for call in record.call_args_list] == (
        [] if writes is None else [("unused", writes)]
    )


@pytest.mark.parametrize("crm", ["true", "false"])
def test_without_the_crm_the_worker_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, crm: str
) -> None:
    from relance import worker

    built = MagicMock(return_value=[])
    for name, part in (("build_jobs", built), ("create_app", MagicMock()), ("Worker", MagicMock())):
        monkeypatch.setattr(worker, name, part)
    for name in ("IngestReader", "ExtractionQueue", "extraction_job", "draft_job"):
        monkeypatch.setattr(worker, name, MagicMock())
    token = tmp_path / "token"
    token.write_text("synthetic")
    for name, value in (
        ("DATABASE_URL", "unused"),
        ("RELANCE_INGEST_ORIGIN", "http://ingest:8000"),
        ("RELANCE_INGEST_READ_TOKEN_FILE", str(token)),
        ("RELANCE_DEPLOY_MODE", "simulator"),
        ("RELANCE_EXTRACTION", "simulator"),
        ("RELANCE_CRM_ENABLED", crm),
    ):
        monkeypatch.setenv(name, value)
    worker.from_env()
    assert built.call_args.kwargs["writes"] is (crm == "true")
