"""The owner's switch for new chats: what turns on at its first message, and what never does."""

import threading
import time
from collections.abc import Iterator
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.rows import dict_row
from test_proposal_writes_db import OWNER, Chat, database_url, migrated

__all__ = ["database_url", "migrated"]


@pytest.fixture
def chat(database_url: str) -> Chat:
    return Chat(database_url)


def rows(chat: Chat, external: str) -> list[dict[str, object]]:
    with psycopg.connect(chat.url, row_factory=dict_row) as connection:
        return connection.execute(
            "SELECT type, title, enabled, knowledge_enabled FROM ingest.conversations "
            "WHERE external_id = %s",
            (external,),
        ).fetchall()


def switch(chat: Chat, on: bool) -> None:
    with psycopg.connect(chat.url, row_factory=dict_row) as connection:
        chat.ingest.set_new_chats(on, transaction=connection)


def direct(chat: Chat, who: str, text: str = "hello", **extra: object) -> object:
    chat.clock += 1000
    message = {"timestamp": chat.clock, "message": text}
    return chat.ingest.ingest({"sourceUuid": who, "dataMessage": message, **extra})


def group(chat: Chat, who: str, identifier: str) -> object:
    chat.clock += 1000
    info = {"groupId": identifier, "groupName": "Fictional club", "type": "DELIVER"}
    message = {"timestamp": chat.clock, "message": "hi all", "groupInfo": info}
    return chat.ingest.ingest({"sourceUuid": who, "dataMessage": message})


def test_nothing_new_is_stored_while_the_switch_is_off(chat: Chat) -> None:
    other = str(uuid4())
    assert direct(chat, other) is None and group(chat, other, "club") is None
    assert rows(chat, other) == [] and not chat.ingest.new_chats_enabled()


def test_a_first_direct_message_either_way_switches_the_chat_on(chat: Chat) -> None:
    writer, written_to = str(uuid4()), str(uuid4())
    switch(chat, True)
    assert direct(chat, writer, sourceName="Robin Example") is not None
    assert rows(chat, writer) == [
        {"type": "direct", "title": "Robin Example", "enabled": True, "knowledge_enabled": False}
    ]
    chat.clock += 1000
    sent = {"timestamp": chat.clock, "message": "lunch?", "destinationUuid": written_to}
    envelope = {"sourceUuid": str(OWNER), "syncMessage": {"sentMessage": sent}}
    assert chat.ingest.ingest({**envelope, "sourceName": "The Owner"}) is not None
    assert rows(chat, written_to)[0]["title"] == "New chat"
    assert direct(chat, written_to, sourceName="Sam Example") is not None
    assert rows(chat, written_to)[0]["title"] == "Sam Example"


def test_a_group_switches_on_without_its_members(chat: Chat) -> None:
    member = str(uuid4())
    switch(chat, True)
    assert group(chat, member, "club") is not None
    assert rows(chat, "club")[0] | {} == {
        "type": "group",
        "title": "Fictional club",
        "enabled": True,
        "knowledge_enabled": False,
    }
    assert rows(chat, member) == []


def test_a_message_with_nothing_to_store_switches_nothing_on(chat: Chat) -> None:
    other = str(uuid4())
    switch(chat, True)
    assert direct(chat, other, text="", isEndSession=True) is None
    reaction = {
        "emoji": "👍",
        "targetAuthorUuid": str(OWNER),
        "targetSentTimestamp": 1,
        "isRemove": False,
    }
    chat.clock += 1000
    message = {"timestamp": chat.clock, "reaction": reaction}
    assert chat.ingest.ingest({"sourceUuid": other, "dataMessage": message}) is None
    assert rows(chat, other) == []


def test_a_disabled_or_purged_chat_stays_off(chat: Chat) -> None:
    disabled, purged = str(uuid4()), str(uuid4())
    switch(chat, True)
    assert direct(chat, disabled) is not None and direct(chat, purged) is not None
    with psycopg.connect(chat.url) as connection:
        connection.execute(
            "UPDATE ingest.conversations SET enabled = false WHERE external_id = %s", (disabled,)
        )
        # What a purge does to the row before it deletes it.
        connection.execute(
            "UPDATE ingest.conversations SET purging = true, enabled = false, "
            "external_id = 'purge:' || id WHERE external_id = %s",
            (purged,),
        )
        connection.execute("DELETE FROM ingest.conversations WHERE purging")
    assert direct(chat, disabled) is None and direct(chat, purged) is None
    assert rows(chat, disabled)[0]["enabled"] is False and rows(chat, purged) == []


def test_a_purge_that_commits_while_a_message_waits_wins(chat: Chat) -> None:
    other = str(uuid4())
    switch(chat, True)
    assert direct(chat, other) is not None
    purge = psycopg.connect(chat.url)
    purge.execute(
        "UPDATE ingest.conversations SET purging = true, enabled = false, "
        "external_id = 'purge:' || id WHERE external_id = %s",
        (other,),
    )
    found: list[object] = []
    # It cannot see the purge yet, and waits on the row the purge is changing.
    message = threading.Thread(target=lambda: found.append(direct(chat, other)))
    message.start()
    time.sleep(1)
    purge.commit()
    purge.close()
    message.join(timeout=30)
    assert found == [None] and rows(chat, other) == []


def test_switching_off_stops_new_chats_and_is_logged_once(chat: Chat) -> None:
    switch(chat, True)
    switch(chat, True)
    switch(chat, False)
    assert direct(chat, str(uuid4())) is None
    with psycopg.connect(chat.url, row_factory=dict_row) as connection:
        logged = connection.execute(
            "SELECT detail FROM core.audit_log WHERE action = 'settings.new_chats' ORDER BY id"
        ).fetchall()
    assert [row["detail"] for row in logged] == [{"enabled": True}, {"enabled": False}]


@pytest.fixture
def ingest_role(chat: Chat) -> Iterator[str]:
    name = f"ingest_{uuid4().hex}"
    with psycopg.connect(chat.url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(name)))
        try:
            yield name
        finally:
            admin.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(name)))
            admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(name)))


def test_only_a_role_granted_the_function_can_call_it(chat: Chat, ingest_role: str) -> None:
    with psycopg.connect(chat.url) as connection:
        connection.execute(
            sql.SQL("GRANT USAGE ON SCHEMA ingest TO {}").format(sql.Identifier(ingest_role))
        )
        connection.execute(sql.SQL("SET ROLE {}").format(sql.Identifier(ingest_role)))
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            connection.execute("SELECT ingest.auto_enable_chat('direct', 'x', 'y')")


def test_a_name_that_is_not_valid_text_still_switches_the_chat_on(chat: Chat) -> None:
    writer = str(uuid4())
    switch(chat, True)
    assert direct(chat, writer, sourceName="Robin \ud800") is not None
    assert rows(chat, writer)[0]["title"] == "Robin ?"
    chat.clock += 1000
    info = {"groupId": "odd club", "groupName": "Club \udfff", "type": "DELIVER"}
    message = {"timestamp": chat.clock, "message": "hi all", "groupInfo": info}
    assert chat.ingest.ingest({"sourceUuid": writer, "dataMessage": message}) is not None
    assert rows(chat, "odd club")[0]["title"] == "Club ?"
