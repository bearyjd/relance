"""P3-09: `draft N` from the command to the self chat, under the deployed relay and worker grants.

Replies go through the real gateway to the simulated Signal account. All data is fictional.
"""

import asyncio
import os
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from secrets import token_hex
from typing import Any

import httpx2
import psycopg
import pytest
from psycopg.conninfo import make_conninfo
from test_command_exec_db import (
    ORIGIN,
    OWNER,
    TOKENS,
    World,
    db,
    held_before_commit,
    note_to_self,
    sent,
    signal_socket,
    wait_for_blocked,
    world,
)

from relance.crm.items import Action, ItemStore
from relance.deploy import worker_grants
from relance.extraction import drafts
from relance.extraction.drafts import simulated as simulated_drafter
from relance.extraction.fake import FakeLLM
from relance.extraction.reader import IngestReader
from relance.ingest.app import create_app as create_ingest
from relance.ingest.retention import expire_bodies, prune_drafts
from relance.relay.actions import CommandRunner
from relance.relay.drafts import deliver_draft
from relance.relay.gateway.app import create_app
from relance.relay.gateway.signal import SignalAdapter
from relance.relay.service import TAG, Relay
from relance.relay.store import Ref

__all__ = ["sent", "signal_socket", "world"]
NOW = datetime(2026, 2, 3, tzinfo=UTC)
ASK = "Could you send the cardboard survey?"
REPLY = "Yes, I can send the cardboard survey."
ROLE = "relance_draft_worker_fixture"


class Desk:
    """The world of the command tests, with drafts on and a worker that writes them."""

    def __init__(self, world: World, worker: str) -> None:
        self.world, self.worker, self.calls = world, worker, 1000
        world.runner = CommandRunner(world.store._database_url, ORIGIN, drafts=True)
        world.source = world.receive(ASK)
        self.ref = world.item("Send the survey")

    def ask(self) -> None:
        # Dated a moment ahead, which the relay caps at its own clock: a command has whole
        # milliseconds and could otherwise look older than a change just before it.
        self.world.say(f"draft {self.ref}", ago=-0.05)

    def write(self) -> int:
        """Start a new worker, let it answer what is waiting, and stop it."""

        async def once() -> int:
            token = token_hex(24)
            transport = httpx2.ASGITransport(app=create_ingest(self.world.ingest, token))
            reader = IngestReader("http://ingest", token, transport=transport)
            try:
                return await simulated_drafter(self.worker, reader, calls=self.calls).run(NOW)
            finally:
                await reader.aclose()

        return asyncio.run(once())

    def deliver(self) -> int:
        """Start a new relay and let it send every answer there is."""

        async def once() -> int:
            gateway = create_app(SignalAdapter(self.world.socket, OWNER), TOKENS)
            async with httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=gateway), base_url="http://gateway"
            ) as client:
                relay = Relay(self.world.store, client, TOKENS.send, OWNER)
                count = 0
                while await deliver_draft(relay, self.world.store):
                    count += 1
                return count

        return asyncio.run(once())

    def close(self) -> None:
        ItemStore(os.environ["DATABASE_URL"]).apply_owner_action(
            self.world.scope, self.ref, Action.DONE
        )

    def disable(self) -> None:
        self.world.ingest.disable(self.world.scope)

    def toggle(self) -> None:
        self.disable()
        self.world.ingest.enable(self.world.contact, "direct", "Dana Fictive", knowledge=True)

    def expire(self) -> None:
        db("UPDATE ingest.messages SET stored_at = now() - interval '91 days'")
        assert expire_bodies(self.worker, days=90, now=datetime.now(UTC)) == 2

    def run_out(self) -> None:
        db("UPDATE relay.drafts SET expires_at = now()")

    def forget(self) -> None:
        db("DELETE FROM crm.items")


CHANGES: dict[str, Callable[[Desk], None]] = {
    "edited": lambda desk: desk.world.edit(),
    "erased": lambda desk: desk.world.erase(),
    "closed": Desk.close,
    "disabled": Desk.disable,
    "disabled and enabled again": Desk.toggle,
    "body expired": Desk.expire,
    "timed out": Desk.run_out,
    "item gone": Desk.forget,
}


@pytest.fixture
def desk(world: World) -> Iterator[Desk]:
    url, password = os.environ["DATABASE_URL"], token_hex(24)
    db("TRUNCATE relay.drafts")
    db(f"CREATE ROLE {ROLE} LOGIN PASSWORD '{password}'")
    grant(extraction=True)
    try:
        yield Desk(world, make_conninfo(url, user=ROLE, password=password))
    finally:
        db("TRUNCATE relay.drafts")
        db(f"DROP OWNED BY {ROLE}")
        db(f"DROP ROLE {ROLE}")


def grant(*, extraction: bool) -> None:
    with psycopg.connect(os.environ["DATABASE_URL"]) as connection:
        for statement in worker_grants(extraction=extraction):
            if "relance_worker" in statement:
                connection.execute(statement.replace("relance_worker", ROLE).encode())


def notice(ref: int) -> str:
    return f"{TAG}No draft for item {ref}. Check the item, then ask again."


def rows() -> list[tuple[Any, ...]]:
    return db("SELECT done, body FROM relay.drafts ORDER BY created_at")


@pytest.mark.parametrize("quoted", [False, True])
def test_a_draft_goes_to_the_self_chat_once_and_is_not_kept(
    desk: Desk, sent: list[str], quoted: bool
) -> None:
    # The `sent` fixture checks that every send names the self chat and nothing else.
    if quoted:
        desk.world.say("draft", desk.world.highlight(Ref("item", desk.ref)))
    else:
        desk.ask()
    assert sent[-1] == f"{TAG}Writing a draft for: {desk.ref} Dana Fictive: Send the survey"
    assert rows() == [(False, None)] and desk.deliver() == 0
    sent.clear()
    assert desk.write() == 1 and desk.write() == 0
    assert rows() == [(True, REPLY)]
    assert desk.deliver() == 1 and desk.deliver() == 0
    assert sent == [f"{TAG}Draft for item {desk.ref}: {REPLY}"]
    assert rows() == []
    [(stamp, kind)] = db("SELECT sent_ts_ms, type FROM relay.outbound ORDER BY id DESC LIMIT 1")
    assert kind == "draft"
    # It can be quoted like any other relay message.
    desk.world.say("done", stamp)
    assert db("SELECT status FROM crm.items") == [("done",)]


def test_a_whatsapp_draft_is_tagged_and_carries_no_link(desk: Desk, sent: list[str]) -> None:
    db("UPDATE crm.items SET channel = 'whatsapp'")
    desk.world.source = desk.world.receive("Could you open https://sketchy.example/x\nand reply")
    db("UPDATE crm.item_sources SET message_id = %s", desk.world.source)
    desk.ask()
    desk.write()
    assert desk.deliver() == 1
    assert sent[-1] == f"{TAG}[WA] Draft for item {desk.ref}: Yes, I can open [link] and reply."


@pytest.mark.parametrize("change", CHANGES)
@pytest.mark.parametrize("written", [False, True])
def test_a_change_after_the_request_yields_no_draft(
    desk: Desk, sent: list[str], change: str, written: bool
) -> None:
    desk.ask()
    if written:
        assert desk.write() == 1 and rows() == [(True, REPLY)]
    CHANGES[change](desk)
    sent.clear()
    assert desk.write() == 0  # The worker is not even told about it.
    assert desk.deliver() == 1 and desk.deliver() == 0
    assert [text.replace("[WA] ", "") for text in sent] == [notice(desk.ref)]
    assert rows() == []


@pytest.mark.parametrize("change", CHANGES)
def test_a_change_while_the_model_runs_stores_nothing(
    desk: Desk, sent: list[str], change: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    answers: list[object] = []

    async def draft(self: FakeLLM, kind: str, texts: list[str]) -> object:
        answers.append(await original(self, kind, texts))
        CHANGES[change](desk)
        return answers[-1]

    original = FakeLLM.draft
    monkeypatch.setattr(FakeLLM, "draft", draft)
    desk.ask()
    assert desk.write() == 1 and answers == [REPLY]
    assert rows() == [(True, None)]
    assert desk.deliver() == 1 and sent[-1] == notice(desk.ref)


@pytest.mark.parametrize(
    "change,typed",
    [
        ("erased", "The messages behind item {} have no text left to answer."),
        ("body expired", "The messages behind item {} have no text left to answer."),
        ("closed", "Item {} is already done."),
        ("disabled", "There is no item {}."),
        ("item gone", "There is no item {}."),
    ],
)
@pytest.mark.parametrize("quoted", [False, True])
def test_a_request_about_a_gone_or_closed_item_is_refused(
    desk: Desk, sent: list[str], change: str, typed: str, quoted: bool
) -> None:
    quoting = desk.world.highlight(Ref("item", desk.ref)) if quoted else None
    CHANGES[change](desk)
    desk.world.say("draft" if quoted else f"draft {desk.ref}", quoting, ago=-0.05)
    if quoted and not typed.startswith("There"):
        typed = (
            "Item {} changed after that message. Check it, then send the command without quoting."
        )
    assert sent[-1] == TAG + typed.format(desk.ref) and rows() == []


def test_only_a_new_request_covers_an_edited_message(desk: Desk, sent: list[str]) -> None:
    quoting = desk.world.highlight(Ref("item", desk.ref))
    desk.world.edit()
    desk.world.say("draft", quoting)
    assert "changed after that message" in sent[-1] and rows() == []
    desk.ask()
    desk.write()
    assert desk.deliver() == 1
    assert sent[-1] == (
        f"{TAG}Draft for item {desk.ref}: Thanks, let me check and get back to you."
    )


def test_a_command_older_than_the_last_change_is_refused(desk: Desk, sent: list[str]) -> None:
    desk.world.edit()
    desk.world.say(f"draft {desk.ref}", ago=30)
    assert "changed after you wrote that" in sent[-1] and rows() == []


def test_a_restart_at_any_point_neither_repeats_nor_keeps_a_draft(
    desk: Desk, sent: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    stamp = int(datetime.now(UTC).timestamp() * 1000)
    frame = note_to_self(f"draft {desk.ref}", stamp)
    # The relay stops after the request is stored, and the command arrives again.
    with monkeypatch.context() as patch:
        patch.setattr(type(desk.world.store), "finish", stop)
        with pytest.raises(Stopped):
            desk.world.handle(frame)
    desk.world.handle(frame)
    assert rows() == [(False, None)] and sent == []
    # The worker stops before it stores the text, and does the work again.
    with monkeypatch.context() as patch:
        patch.setattr(drafts.Drafter, "_finish", stop)
        with pytest.raises(Stopped):
            desk.write()
    assert rows() == [(False, None)]
    assert desk.write() == 1
    # The relay stops between taking the text and sending it.
    with monkeypatch.context() as patch:
        patch.setattr(Relay, "transmit", stop)
        with pytest.raises(Stopped):
            desk.deliver()
    assert rows() == [] and desk.write() == 0 and desk.deliver() == 0 and sent == []
    # Or after it was sent, before the timestamp is recorded.
    desk.ask()
    desk.write()
    sent.clear()
    with monkeypatch.context() as patch:
        patch.setattr(type(desk.world.store), "confirm", stop)
        with pytest.raises(Stopped):
            desk.deliver()
    assert desk.write() == 0 and desk.deliver() == 0
    assert sent == [f"{TAG}Draft for item {desk.ref}: {REPLY}"] and rows() == []


class Stopped(BaseException):
    """The process ends here."""


def stop(*_: object) -> None:
    raise Stopped


def test_a_second_worker_cannot_replace_a_written_draft(desk: Desk) -> None:
    desk.ask()
    [(number,)] = db("SELECT id FROM relay.drafts")
    desk.write()
    with psycopg.connect(desk.worker) as connection:
        for late in (None, "Another reply"):
            connection.execute("SELECT relay.finish_draft(%s, %s)", (number, late))
    assert rows() == [(True, REPLY)]


def test_a_late_reply_never_reaches_a_newer_request(
    desk: Desk, sent: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A database crash empties the table and restarts its sequences, as TRUNCATE does here."""

    async def draft(*_: object) -> object:
        db("TRUNCATE relay.drafts RESTART IDENTITY")
        await asyncio.to_thread(desk.ask)
        return "Text from the lost request"

    db("TRUNCATE relay.drafts RESTART IDENTITY")  # So that a counter would repeat its first number.
    with monkeypatch.context() as patch:
        patch.setattr(FakeLLM, "draft", draft)
        desk.ask()
        assert desk.write() == 1
    assert rows() == [(False, None)]
    assert desk.write() == 1 and desk.deliver() == 1
    assert sent[-1] == f"{TAG}Draft for item {desk.ref}: {REPLY}"


def stored() -> tuple[str, int]:
    """The file that holds the table, and its size."""
    [(path, size)] = db(
        "SELECT pg_relation_filepath('relay.drafts'), pg_relation_size('relay.drafts')"
    )
    return path, size


def test_the_cleanup_leaves_no_old_text_in_the_table_file(desk: Desk) -> None:
    desk.ask()
    desk.write()
    assert desk.deliver() == 1 and rows() == []
    # The sent row is gone, but its text is still in the file until the cleanup.
    before, size = stored()
    assert size > 0
    # One request is still waiting, which must not keep the text of the other.
    desk.ask()
    waiting = db("SELECT * FROM relay.drafts")
    assert prune_drafts(desk.worker) == 0 and db("SELECT * FROM relay.drafts") == waiting
    after, size = stored()
    assert after != before and size == 8192
    assert desk.write() == 1 and desk.deliver() == 1
    assert prune_drafts(desk.worker) == 0
    empty, size = stored()
    assert size == 0
    assert prune_drafts(desk.worker) == 0 and stored() == (empty, 0)


def test_the_cleanup_does_not_wait_for_a_table_in_use(desk: Desk) -> None:
    desk.ask()
    desk.write()
    desk.run_out()
    with psycopg.connect(os.environ["DATABASE_URL"]) as reader:  # Such as pg_dump.
        reader.execute("SELECT 1 FROM relay.drafts")
        assert prune_drafts(desk.worker) == 1 and rows() == [(True, None)]
        assert stored()[1] > 0
        desk.world.store.take_draft()
    prune_drafts(desk.worker)
    assert stored()[1] == 0


@pytest.mark.parametrize("step", ["finish", "take"])
def test_a_step_that_waited_for_the_cleanup_still_finds_its_request(desk: Desk, step: str) -> None:
    desk.ask()
    [(request,)] = db("SELECT id FROM relay.drafts")
    if step == "take":
        desk.write()

    def finish() -> None:
        with psycopg.connect(desk.worker) as connection:
            connection.execute("SELECT relay.finish_draft(%s, %s)", (request, REPLY))

    before = stored()
    with (
        psycopg.connect(os.environ["DATABASE_URL"]) as cleanup,
        ThreadPoolExecutor(1) as pool,
    ):
        cleanup.execute("SELECT relay.prune_drafts()")
        waiting = pool.submit(finish if step == "finish" else desk.world.store.take_draft)
        wait_for_blocked("relation")
        cleanup.commit()
        taken = waiting.result(timeout=5)
    assert stored() != before
    if step == "finish":
        assert rows() == [(True, REPLY)]
    else:
        assert taken is not None and taken[1].reply == REPLY and rows() == []


def test_two_relays_send_a_draft_once(desk: Desk) -> None:
    desk.ask()
    desk.write()
    with ThreadPoolExecutor(4) as pool:
        taken = list(pool.map(lambda _: desk.world.store.take_draft(), range(4)))
    assert [draft[1].reply for draft in taken if draft] == [REPLY]


@pytest.mark.parametrize("step", ["finish", "take"])
def test_an_erasure_in_progress_wins(desk: Desk, sent: list[str], step: str) -> None:
    desk.ask()
    if step == "take":
        desk.write()
    with (
        held_before_commit(desk.world.erase) as release,
        ThreadPoolExecutor(1) as pool,
    ):
        waiting = pool.submit(desk.write if step == "finish" else desk.deliver)
        wait_for_blocked("transactionid")
        assert not waiting.done()
        release()
        assert waiting.result(timeout=5) == 1
    assert rows() == ([(True, None)] if step == "finish" else [])
    desk.deliver()
    assert sent[-1] == notice(desk.ref)


@pytest.mark.parametrize("change", CHANGES)
def test_the_worker_erases_text_that_a_stopped_relay_left(desk: Desk, change: str) -> None:
    desk.ask()
    desk.write()
    grant(extraction=False)  # Also once extraction is off again.
    assert prune_drafts(desk.worker) == 0 and rows() == [(True, REPLY)]
    CHANGES[change](desk)
    assert prune_drafts(desk.worker) == 1 and rows() == [(True, None)]
    db("UPDATE relay.drafts SET expires_at = now() - interval '61 seconds'")
    assert prune_drafts(desk.worker) == 1 and rows() == []


def test_a_failed_model_is_answered_without_a_draft(
    desk: Desk, sent: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def draft(*_: object) -> object:
        raise RuntimeError("Synthetic provider failure")

    monkeypatch.setattr(FakeLLM, "draft", draft)
    desk.ask()
    assert desk.write() == 1 and desk.write() == 0
    assert desk.deliver() == 1 and sent[-1] == notice(desk.ref)


def test_a_draft_over_the_daily_limit_is_answered_with_the_reason(
    desk: Desk, sent: list[str]
) -> None:
    db("UPDATE core.model_calls SET day = '2000-01-01', calls = 0")
    desk.calls = 1
    refusal = (
        f"{TAG}No draft for item {desk.ref}: today's model calls are used up. Ask again tomorrow."
    )
    for answer in (f"{TAG}Draft for item {desk.ref}: {REPLY}", refusal, refusal):
        desk.ask()
        assert desk.write() == 1 and desk.write() == 0
        assert desk.deliver() == 1 and desk.deliver() == 0
        assert sent[-1] == answer and rows() == []
    assert db("SELECT calls FROM core.model_calls") == [(1,)]
    # A day later the same command works again.
    db("UPDATE core.model_calls SET day = day - 1")
    desk.ask()
    assert desk.write() == 1 and desk.deliver() == 1
    assert sent[-1] == f"{TAG}Draft for item {desk.ref}: {REPLY}"


def test_a_refusal_never_replaces_a_written_draft(desk: Desk) -> None:
    desk.ask()
    [(request,)] = db("SELECT id FROM relay.drafts")
    desk.write()
    with psycopg.connect(desk.worker) as connection:
        connection.execute("SELECT relay.refuse_draft(%s)", (request,))
    assert rows() == [(True, REPLY)]


def test_without_extraction_the_worker_role_can_store_no_draft(desk: Desk) -> None:
    desk.ask()
    grant(extraction=False)
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        desk.write()
    for url in (desk.worker, desk.world.store._database_url):
        for statement in (
            "SELECT body FROM relay.drafts",
            "INSERT INTO relay.drafts (done) VALUES (true)",
            "SELECT relay.finish_draft(gen_random_uuid(), 'Example')",
            "SELECT relay.refuse_draft(gen_random_uuid())",
            "SELECT * FROM relay.waiting_drafts()",
        ):
            with (
                psycopg.connect(url) as connection,
                pytest.raises(psycopg.errors.InsufficientPrivilege),
            ):
                connection.execute(statement.encode())
    assert rows() == [(False, None)]


def test_drafts_stay_unavailable_by_default(desk: Desk, sent: list[str]) -> None:
    desk.world.runner = CommandRunner(desk.world.store._database_url, ORIGIN)
    desk.ask()
    assert sent == [f"{TAG}Drafts are unavailable."] and rows() == []
