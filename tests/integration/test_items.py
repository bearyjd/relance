import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import psycopg
import pytest

from relance.crm.items import Action, InvalidTransition, ItemNotFound, ItemStore
from relance.db.migrate import migrate


def test_item_actions_commit_state_and_events_in_order() -> None:
    database = os.environ["DATABASE_URL"]
    migrate(database)
    item = uuid4()
    conversation = uuid4()
    store = ItemStore(database)
    with psycopg.connect(database) as connection:
        row = connection.execute(
            "INSERT INTO crm.items (id, kind, channel, conversation_id, summary, confidence) "
            "VALUES (%s, 'ask', 'signal', %s, 'Synthetic item', 0.9) RETURNING ref",
            (item, conversation),
        ).fetchone()
        assert row is not None
        ref = row[0]

    try:
        with pytest.raises(ItemNotFound):
            store.apply_owner_action(uuid4(), ref, Action.DONE)
        with pytest.raises(InvalidTransition, match="owner action set"):
            store.apply_owner_action(conversation, ref, Action.AUTO_DONE)
        until = (datetime.now(UTC) + timedelta(days=1)).replace(microsecond=0)
        assert (
            store.apply_owner_action(conversation, ref, Action.SNOOZE, until=until).snoozed_until
            == until
        )

        def finish(scope: UUID) -> bool:
            try:
                store.apply_owner_action(scope, ref, Action.DONE)
            except InvalidTransition:
                return False
            return True

        with ThreadPoolExecutor(max_workers=2) as pool:
            assert sorted(pool.map(finish, [conversation, conversation])) == [False, True]
        with psycopg.connect(database) as connection:
            record = connection.execute(
                "SELECT status, resolution, snoozed_until, closed_at FROM crm.items WHERE id = %s",
                (item,),
            ).fetchone()
            events = connection.execute(
                "SELECT actor, event, from_status, to_status FROM crm.item_events "
                "WHERE item_id = %s ORDER BY id",
                (item,),
            ).fetchall()
        assert record is not None and record[:3] == ("done", "user", None)
        assert record[3] is not None
        assert events == [
            ("user", "snooze", "open", "snoozed"),
            ("user", "done", "snoozed", "done"),
        ]
        reopened = store.apply_owner_action(conversation, ref, Action.UNDO)
        assert (
            reopened.status == "open" and reopened.closed_at is None and reopened.resolution is None
        )
    finally:
        with psycopg.connect(database) as connection:
            connection.execute("DELETE FROM crm.items WHERE id = %s", (item,))
