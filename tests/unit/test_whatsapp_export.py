import random
import string
import subprocess
import sys
import time
from datetime import datetime
from itertools import product
from pathlib import Path

import pytest

from relance.ingest import whatsapp_export as subject
from relance.ingest.whatsapp_export import (
    AmbiguousDateOrder,
    DateOrder,
    Export,
    ExportError,
    Message,
    parse_export,
)
from scripts.generate_whatsapp_export import SEED, Variant, generate

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests/fixtures/whatsapp"
VARIANTS = [
    Variant(platform, day_first, twelve_hour, separator, long_year, marks)
    for platform, day_first, twelve_hour, separator, long_year, marks in product(
        ("ios", "android"), (True, False), (True, False), "/.-", (True, False), (True, False)
    )
]


def parsed(data: bytes, date_order: DateOrder | None = None) -> Export:
    result = parse_export(data, date_order=date_order)
    assert isinstance(result, Export)
    return result


def as_tuples(export: Export) -> list[tuple[datetime, str | None, str, str]]:
    return [(m.sent_at, m.sender, m.body, m.kind) for m in export.messages]


@pytest.mark.parametrize("variant", VARIANTS, ids=str)
def test_every_variant_round_trips(variant: Variant) -> None:
    for seed in (SEED, SEED + 1):
        data, truth = generate(seed, variant)
        export = parsed(data)
        assert export.platform == variant.platform
        assert export.date_order == ("dmy" if variant.day_first else "mdy")
        assert as_tuples(export) == [(t.sent_at, t.sender, t.body, t.kind) for t in truth]


@pytest.mark.parametrize(
    ("platform", "day_first"), list(product(("ios", "android"), (True, False)))
)
def test_ambiguous_order_is_reported_then_answered(platform: str, day_first: bool) -> None:
    data, truth = generate(SEED, Variant(platform, day_first), ambiguous=True)
    result = parse_export(data)
    assert isinstance(result, AmbiguousDateOrder)
    assert 1 <= len(result.samples) <= 3
    order: DateOrder = "dmy" if day_first else "mdy"
    assert [m.sent_at for m in parsed(data, order).messages] == [t.sent_at for t in truth]
    other: DateOrder = "mdy" if day_first else "dmy"
    assert [m.sent_at for m in parsed(data, other).messages] != [t.sent_at for t in truth]


def test_generator_is_deterministic_and_matches_the_fixtures() -> None:
    cases = {
        "ios-en-gb-24h-marks.txt": (Variant(), False),
        "android-en-us-12h-marks.txt": (Variant("android", False, True, long_year=False), False),
        "android-ambiguous.txt": (Variant("android", marks=False), True),
    }
    for name, (variant, ambiguous) in cases.items():
        data, _ = generate(SEED, variant, 12, ambiguous=ambiguous)
        assert (FIXTURES / name).read_bytes() == data
    assert isinstance(
        parse_export((FIXTURES / "android-ambiguous.txt").read_bytes()), AmbiguousDateOrder
    )


def test_generator_command_writes_an_export() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "scripts.generate_whatsapp_export", "--count", "5"],
        cwd=ROOT,
        check=True,
        capture_output=True,
    )
    assert len(parsed(result.stdout).messages) == 5


@pytest.mark.parametrize(
    ("name", "platform", "order", "media"),
    [
        ("android-en-gb.txt", "android", "dmy", "<Media omitted>"),
        ("ios-en-us.txt", "ios", "mdy", "image omitted"),
    ],
)
def test_handwritten_fixtures(name: str, platform: str, order: str, media: str) -> None:
    export = parsed((FIXTURES / name).read_bytes())
    assert (export.platform, export.date_order) == (platform, order)
    assert [(m.sender, m.kind) for m in export.messages] == [
        (None, "system"),
        ("Example Organizer", "text"),
        ("Example Owner", "text"),
        ("Example Organizer", "media"),
    ]
    assert export.messages[1].body.endswith("notes?\nUse the copy in the practice folder.")
    assert export.messages[1].sent_at == datetime(2026, 12, 20, 9, 15)
    assert export.messages[3].body == media


def one(line: str) -> Message:
    (message,) = parsed(line.encode()).messages
    return message


@pytest.mark.parametrize(
    ("clock", "hour"),
    [
        ("12:05 AM", 0),
        ("12:05 PM", 12),
        ("1:05 p.m.", 13),
        ("1:05\u00a0a.\u00a0m.", 1),
        ("1:05pm", 13),
        ("23:05", 23),
    ],
)
def test_clock_spellings(clock: str, hour: int) -> None:
    assert one(f"20/12/26, {clock} - Example Owner: hi").sent_at.hour == hour


@pytest.mark.parametrize(
    "line",
    [
        "20/12/2026, 24:00 - no such hour",
        "20/12/2026, 13:00 PM - no such hour",
        "20/12/2026, 09:60 - no such minute",
        "31/02/2026, 09:00 - no such date",
        "[20/12/2026, 09:00:00] Example Owner: the other platform's header",
    ],
)
def test_lines_that_are_not_headers_continue_the_message(line: str) -> None:
    message = one(f"20/12/2026, 09:00 - Example Owner: first\n{line}")
    assert message.body == f"first\n{line}"


def test_identical_lines_are_all_kept() -> None:
    line = "20/12/2026, 09:00 - Example Owner: ok\n"
    assert len(parsed((line * 3).encode()).messages) == 3


def test_equal_day_and_month_needs_no_answer() -> None:
    assert one("05/05/2026, 09:00 - Example Owner: hi").sent_at == datetime(2026, 5, 5, 9)


def test_unicode_line_separator_stays_inside_a_body() -> None:
    body = "one\u202820/12/2026, 09:01 - Example Owner: not a header"
    assert one(f"20/12/2026, 09:00 - Example Organizer: {body}").body == body


@pytest.mark.parametrize(
    ("line", "sender", "kind"),
    [
        ('- Example Owner changed the subject to "Re: lunch"', None, "system"),
        ('- Sam "Sample" Person: hello', 'Sam "Sample" Person', "text"),
        ("- Example Owner: \u200eimage omitted", "Example Owner", "text"),
    ],
)
def test_android_sender_split(line: str, sender: str | None, kind: str) -> None:
    message = one(f"20/12/2026, 09:00 {line}")
    assert (message.sender, message.kind) == (sender, kind)


@pytest.mark.parametrize(
    ("body", "kind"),
    [
        ("\u200eMessages and calls are end-to-end encrypted.", "system"),
        ("\u200eExample Owner added you", "system"),
        ("\u200eExample Owner created group \u201cSample\u201d", "system"),
        ("Example Owner added you", "text"),
        ("\u200eThis message was deleted.", "text"),
        ("The sample map \u200eimage omitted", "media"),
        ("sample.pdf \u2022 2 pages \u200edocument omitted", "media"),
        ("an image omitted by mistake", "text"),
    ],
)
def test_ios_notices_and_captions(body: str, kind: str) -> None:
    assert one(f"[20/12/2026, 09:00:00] Example Group: {body}").kind == kind


@pytest.mark.parametrize(
    ("data", "order", "reason"),
    [
        (b"", None, "no messages"),
        (b"\n \n", None, "no messages"),
        (b"Dear diary", None, "does not start"),
        (b"\xff\xfe", None, "UTF-8"),
        (b"20/12/2026, 09:00 - a\0", None, "not text"),
        (
            b"20/12/2026, 09:00 - a\n12/20/2026, 09:00 - b\n12/21/2026, 09:00 - c",
            "dmy",
            "that order",
        ),
        (b"20/12/2026, 09:00 - a", "mdy", "that order"),
    ],
)
def test_rejected_files(data: bytes, order: DateOrder | None, reason: str) -> None:
    with pytest.raises(ExportError, match=reason):
        parse_export(data, date_order=order)


AMBIGUOUS = "03/04/2024, 10:00 - Alice: hi\n04/05/2024, 10:00 - Bob: yo\n"


@pytest.mark.parametrize(
    ("pasted", "order", "months"),
    [("25/01/2024", "mdy", [3, 4]), ("01/25/2024", "dmy", [4, 5])],
)
def test_a_pasted_line_that_breaks_chronology_does_not_settle_the_order(
    pasted: str, order: DateOrder, months: list[int]
) -> None:
    line = f"{pasted}, 10:00 - X: q"
    data = f"{AMBIGUOUS}{line}\n".encode()
    result = parse_export(data)
    assert isinstance(result, AmbiguousDateOrder)
    assert pasted in result.samples
    export = parsed(data, order)
    assert [m.sent_at.month for m in export.messages] == months
    assert export.messages[1].body == f"yo\n{line}"
    assert export.folded == 1


def test_a_forced_order_names_the_dates_that_forced_it() -> None:
    # The documented limit: a later pasted date settles the order, so it is reported.
    export = parsed(f"{AMBIGUOUS}25/12/2024, 10:00 - X: q".encode())
    assert (export.date_order, export.decided_by, export.folded) == ("dmy", ("25/12/2024",), 0)


def test_dates_that_go_backwards_are_confirmed_not_rejected() -> None:
    data = b"25/04/2024, 10:00 - Alice: hi\n24/04/2024, 10:00 - Bob: yo"
    assert isinstance(parse_export(data), AmbiguousDateOrder)
    assert len(parsed(data, "dmy").messages) == 2


def test_a_line_in_the_other_order_does_not_block_the_import() -> None:
    data = b"25/04/2024, 10:00 - Alice: hi\n01/25/2024, 10:00 - X: q\nmore\n"
    assert isinstance(parse_export(data), AmbiguousDateOrder)
    export = parsed(data, "dmy")
    assert [m.body for m in export.messages] == ["hi\n01/25/2024, 10:00 - X: q\nmore"]
    assert (export.decided_by, export.folded) == (("25/04/2024",), 1)


def test_folded_lines_count_towards_the_body_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(subject, "MAX_BODY", 40)
    data = b"25/04/2024, 10:00 - a: hi\n01/25/2024, 10:00 - X: " + b"q" * 20
    with pytest.raises(ExportError, match="too long"):
        parse_export(data, date_order="dmy")


@pytest.mark.parametrize(
    "stamp",
    ["25.01.2024, 10:00", "25/01/24, 10:00", "25/01/2024, 10:00:00", "1/25/2024, 10:00 PM"],
)
def test_a_differently_written_stamp_is_body_text(stamp: str) -> None:
    data = f"{AMBIGUOUS}{stamp} - X: q".encode()
    assert isinstance(parse_export(data), AmbiguousDateOrder)
    assert parsed(data, "dmy").messages[1].body == f"yo\n{stamp} - X: q"


def test_size_bounds(monkeypatch: pytest.MonkeyPatch) -> None:
    header = "20/12/2026, 09:00 - Example Owner: "
    for name, value, data, reason in (
        ("MAX_BYTES", 10, header, "too large"),
        ("MAX_LINES", 2, f"{header}a\nb\nc", "too many lines"),
        ("MAX_MESSAGES", 1, f"{header}a\n{header}b", "too many messages"),
        ("MAX_BODY", 40, header + "x" * 40, "too long"),
        ("MAX_BODY", 40, header + "a\n" + "x" * 30, "too long"),
    ):
        with monkeypatch.context() as patch:
            patch.setattr(subject, name, value)
            with pytest.raises(ExportError, match=reason):
                parse_export(data.encode())


def test_errors_and_reprs_do_not_quote_the_file() -> None:
    message = one("20/12/2026, 09:00 - Example Owner: a private sample")
    assert "private" not in repr(message) and "Example" not in repr(message)
    with pytest.raises(ExportError) as caught:
        parse_export(b"a private sample")
    assert "private" not in str(caught.value)


def test_hostile_input_finishes_in_bounded_time() -> None:
    header = "20/12/2026, 09:00 - "
    near = ["1" * 60_000, "[" * 60_000, "1/1/11, 1:11 " * 4_000, "\u200e" * 60_000]
    near += [": " * 30_000, "20/12/2026, 09:00" + " " * 60_000]
    rng = random.Random(SEED)  # noqa: S311 - deterministic noise
    noise = "".join(rng.choice(string.digits + "/.-,: []APMapm\u200e\u202f") for _ in range(50_000))
    cases = [(header + "x\n" + line).encode() for line in [*near, noise]]
    cases += [
        (header + "Example Owner: x\n").encode() * subject.MAX_MESSAGES,
        header.encode() + b"\n" * (subject.MAX_LINES - 1),
        (header + "x\n").encode() + b"1/1/11, 1:1x\n" * 4_000,
        b"\n" * subject.MAX_BYTES,
        b"x" * subject.MAX_BYTES,
    ]
    for data in cases:
        # CPU time with a wide margin: this catches blowups, not a loaded machine.
        started = time.process_time()
        try:
            parse_export(data)
        except ExportError:
            pass
        assert time.process_time() - started < 120
