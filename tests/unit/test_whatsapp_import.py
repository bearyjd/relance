import secrets
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest

from relance.db.fields import FieldProtector
from relance.ingest.whatsapp_export import Export, parse_export
from relance.ingest.whatsapp_import import (
    ImportRefused,
    ImportUnavailable,
    Line,
    Stored,
    _content,
    _message_id,
    import_export,
    plan,
)

NOW = 1_760_000_040_000


def text(body: str | None, *, author: str = "a", stamp: int = NOW) -> Line:
    return Line(author, stamp, "text", body)


class Conversation:
    """Applies plans the way the database does."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, int], list[Stored]] = {}

    def load(self, lines: list[Line]) -> list[str | None]:
        decided = plan(lines, self.rows)
        for key, rows in self.rows.items():
            self.rows[key] = [
                Stored(row.id, row.ordinal, row.kind, None if row.id in decided.erase else row.body)
                for row in rows
            ]
        for line, ordinal in decided.new:
            self.rows.setdefault((line.author, line.stamp), []).append(
                Stored(uuid4(), ordinal, line.kind, line.body)
            )
        for rows in self.rows.values():
            assert len({row.ordinal for row in rows}) == len(rows)
        return [line.body for line, _ in decided.new]

    def bodies(self) -> list[str]:
        return sorted(row.body for rows in self.rows.values() for row in rows if row.body)


def test_repeats_are_kept_and_a_second_import_adds_nothing() -> None:
    conversation = Conversation()
    lines = [text("yes"), text("yes"), text("no"), text("yes", author="b"), text("yes")]
    assert conversation.load(lines) == ["yes", "yes", "no", "yes", "yes"]
    assert conversation.load(lines) == []
    assert conversation.load(lines[2:]) == []


def test_a_longer_export_adds_only_its_new_lines_in_order() -> None:
    conversation = Conversation()
    conversation.load([text("one"), text("yes")])
    longer = [text("one"), text("yes"), text("yes"), text("two"), text("later", stamp=NOW + 1000)]
    assert conversation.load(longer) == ["yes", "two", "later"]
    assert conversation.load(longer) == []


def test_a_deletion_erases_the_stored_message_and_an_older_file_cannot_restore_it() -> None:
    conversation = Conversation()
    before = [text("kept"), text("withdrawn"), text("other", author="b")]
    conversation.load(before)
    after = [text("kept"), text(None), text("other", author="b")]
    assert conversation.load(after) == []
    assert conversation.bodies() == ["kept", "other"]
    for lines in (after, before, after):
        assert conversation.load(lines) == []
        assert conversation.bodies() == ["kept", "other"]
    assert conversation.load([*after, text("new")]) == ["new"]


def test_a_deletion_seen_first_blocks_the_older_text() -> None:
    conversation = Conversation()
    assert conversation.load([text(None), text("kept")]) == [None, "kept"]
    assert conversation.load([text("withdrawn"), text("kept")]) == []
    assert conversation.bodies() == ["kept"]


@pytest.mark.parametrize(
    ("line", "platform", "expected"),
    [
        ("20/12/2026, 09:21 - Dana: <Media omitted>", "android", "[attachment]"),
        ("20/12/2026, 09:21 - Dana: private.pdf (file attached)", "android", "[attachment]"),
        ("20/12/2026, 09:21 - Dana: private.jpg (file attached)\nLook", "android", "Look"),
        ("[20/12/2026, 09:21:00] Dana: \u200eimage omitted", "ios", "[attachment]"),
        ("[20/12/2026, 09:21:00] Dana: Look \u200eimage omitted", "ios", "Look"),
        ("[20/12/2026, 09:21:00] Dana: image omitted\nLook", "ios", "Look"),
        ("[20/12/2026, 09:21:00] Dana: \u200e<attached: private.pdf>", "ios", "[attachment]"),
        (
            "[20/12/2026, 09:21:00] Dana: private.pdf \u200e3 pages \u200edocument omitted",
            "ios",
            "[attachment]",
        ),
    ],
)
def test_media_keeps_its_caption_but_not_its_file_name(
    line: str, platform: str, expected: str
) -> None:
    export = parse_export(line.encode())
    assert isinstance(export, Export) and export.platform == platform
    assert _content(export.platform, export.messages[0]) == ("attachment", expected)


def test_message_ids_sort_in_file_order() -> None:
    ids = [_message_id(NOW, position) for position in (0, 1, 16383, 16384, 99_999)]
    assert ids == sorted(ids) and len(set(ids)) == 5
    assert {identifier.version for identifier in ids} == {7}


def export(data: str) -> Export:
    result = parse_export(data.encode(), date_order="dmy")
    assert isinstance(result, Export)
    return result


def connection(*answers: object) -> MagicMock:
    """Answer each query in turn. Lists answer fetchall and iteration, the rest fetchone."""
    fake = MagicMock()
    results = []
    for answer in answers:
        result = MagicMock()
        result.fetchone.return_value = answer
        result.fetchall.return_value = answer
        result.__iter__.return_value = iter(answer if isinstance(answer, list) else [])
        results.append(result)
    fake.execute.side_effect = results
    return fake


def test_import_sends_only_ciphertext_and_ids() -> None:
    protector = FieldProtector(secrets.token_bytes(32))
    scope, dana = uuid4(), uuid4()
    known = uuid4()
    stamp = int(datetime(2025, 12, 20, 9, 14, tzinfo=UTC).timestamp()) * 1000
    fake = connection(
        {"?": 1},
        [],
        None,
        [{"label": "Dana", "identity_id": dana}],
        [
            {
                "id": known,
                "author_key": str(dana),
                "sent_ts_ms": stamp,
                "dedupe_ordinal": 0,
                "kind": "text",
                "body_enc": protector.protect("message", known, "stored"),
                "key_version": 1,
            }
        ],
        None,
    )
    import_export(
        fake,
        protector,
        scope,
        export(
            "20/12/2025, 09:14 - Dana added Robin\n"
            "20/12/2025, 09:14 - Dana: stored\n"
            "20/12/2025, 09:14 - Dana: fresh\n"
            "20/12/2025, 09:15 - Dana: \n"
            "20/12/2025, 09:15 - Robin: mine\n"
        ),
        digest="0" * 64,
        owner="Robin",
    )
    sent = fake.execute.call_args.args[1]
    assert sent[:5] == (scope, "0" * 64, "Robin", "dmy", 3)
    ids, authors, stamps, ordinals, kinds, bodies, version, erase = sent[5:]
    assert authors == [dana, None] and stamps == [stamp, stamp + 60_000]
    assert ordinals == [1, 0] and kinds == ["text", "text"] and version == 1 and erase == []
    assert [
        protector.reveal("message", key, body, key_version=1)
        for key, body in zip(ids, bodies, strict=True)
    ] == ["fresh", "mine"]
    assert "fresh" not in repr(fake.execute.call_args_list)


PLAIN = "20/12/2025, 09:14 - Dana: hello\n20/12/2025, 09:15 - Robin: hi\n"


def test_the_same_file_is_not_read_again() -> None:
    fake = connection({"?": 1}, [], {"?": 1}, None)
    import_export(
        fake,
        FieldProtector(secrets.token_bytes(32)),
        UUID(int=1),
        export(PLAIN),
        digest="same",
        owner=None,
    )
    assert fake.execute.call_args.args[1][4:6] == (2, [])


def refused(fake: MagicMock, owner: str | None, data: str = PLAIN) -> str:
    with pytest.raises(ImportRefused) as error:
        import_export(
            fake,
            FieldProtector(secrets.token_bytes(32)),
            UUID(int=1),
            export(data),
            digest="d",
            owner=owner,
        )
    assert "web_import_messages" not in repr(fake.execute.call_args_list)
    assert "Dana" not in str(error.value) and "Robin" not in str(error.value)
    return str(error.value)


def test_unsafe_imports_are_refused_before_any_write(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ImportUnavailable):
        import_export(
            connection(None),
            FieldProtector(secrets.token_bytes(32)),
            UUID(int=1),
            export(PLAIN),
            digest="d",
            owner=None,
        )
    assert "Choose one" in refused(connection({"?": 1}), "Sam")
    # The owner's answer must not flip between imports: every message would be added twice.
    earlier = [{"owner_name": "Robin"}]
    assert "another participant" in refused(connection({"?": 1}, earlier), "Dana")
    assert "another participant" in refused(connection({"?": 1}, earlier), None)
    known = [{"label": "Dana", "identity_id": uuid4()}]
    assert "someone else" in refused(connection({"?": 1}, [], None, known), "Dana")
    later = (datetime.now(UTC) + timedelta(days=3)).strftime("%d/%m/%Y")
    assert "future" in refused(connection({"?": 1}), None, f"{later}, 09:14 - Dana: hello\n")
    monkeypatch.setattr("relance.ingest.whatsapp_import.MAX_PARTICIPANTS", 1)
    assert "too many" in refused(connection({"?": 1}), None)
