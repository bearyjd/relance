"""Parser half of P3-01 and P3-02. All names and texts are fictional."""

import random
import string
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from relance.relay.commands import (
    MAX_COMMAND,
    MAX_NOTE,
    Command,
    Verb,
    parse,
    parse_when,
)

PARIS = ZoneInfo("Europe/Paris")
NEW_YORK = ZoneInfo("America/New_York")
UTC_ZONE = ZoneInfo("UTC")
NOW = datetime(2027, 2, 3, 10, tzinfo=UTC)  # A Wednesday.


def read(text: str, *, quoted: bool = False) -> Command | None:
    return parse(text, now=NOW, zone=UTC_ZONE, quoted=quoted)


def at(day: int, hour: int, month: int = 2) -> datetime:
    return datetime(2027, month, day, hour, tzinfo=UTC)


EXAMPLES = {
    "done 12": Command(Verb.DONE, ref=12),
    "snooze 12 tue": Command(Verb.SNOOZE, ref=12, until=at(9, 7)),
    "why 12": Command(Verb.WHY, ref=12),
    "who Dana Fictive": Command(Verb.WHO, text="Dana Fictive"),
    "open": Command(Verb.OPEN),
    "digest": Command(Verb.DIGEST),
    "approve 5": Command(Verb.APPROVE, ref=5),
    "reject 5": Command(Verb.REJECT, ref=5),
    "note Dana likes green tea": Command(Verb.NOTE, text="Dana likes green tea"),
    "find tea shop": Command(Verb.FIND, text="tea shop"),
    "ignore Dana": Command(Verb.IGNORE, text="Dana"),
    "draft 12": Command(Verb.DRAFT, ref=12),
    "people": Command(Verb.PEOPLE),
    "skip 2": Command(Verb.SKIP, ref=2),
    "key 2": Command(Verb.KEY, ref=2),
    "important 2": Command(Verb.IMPORTANT, ref=2),
    "casual 2": Command(Verb.CASUAL, ref=2),
    "talked 2": Command(Verb.TALKED, ref=2),
    "write 2": Command(Verb.WRITE, ref=2),
}


def test_every_verb_has_an_example() -> None:
    assert {command.verb for command in EXAMPLES.values()} == set(Verb)


@pytest.mark.parametrize("text", EXAMPLES)
def test_every_verb_parses_in_any_case_typed_or_quoted(text: str) -> None:
    verb, _, rest = text.partition(" ")
    for form in (verb.upper(), verb.capitalize()):
        spelled = f"{form} {rest}".rstrip()
        assert read(spelled) == EXAMPLES[text]
        assert read(spelled, quoted=True) == EXAMPLES[text]


def test_surrounding_and_repeated_spaces_are_allowed() -> None:
    assert read("  done   12  ") == Command(Verb.DONE, ref=12)
    assert read("snooze  12   tue ") == EXAMPLES["snooze 12 tue"]
    assert read(" who  Dana  Fictive ") == Command(Verb.WHO, text="Dana  Fictive")


def test_free_text_keeps_its_case_and_unicode() -> None:
    body = "Zoë prefers café ☕ 👩‍🌾 — done 12"
    assert read(f"NOTE {body}") == Command(Verb.NOTE, text=body)
    assert read("who Łukasz") == Command(Verb.WHO, text="Łukasz")


def test_free_text_is_not_in_the_representation() -> None:
    assert "tea" not in repr(read("note Dana likes green tea"))


@pytest.mark.parametrize("verb", ["done", "why", "approve", "reject", "draft"])
def test_only_a_quote_reply_may_omit_the_number(verb: str) -> None:
    assert read(verb) is None
    assert read(verb, quoted=True) == Command(Verb(verb))


def test_quoted_snooze_may_omit_the_number_but_not_the_time() -> None:
    assert read("snooze tue", quoted=True) == Command(Verb.SNOOZE, until=at(9, 7))
    assert read("snooze 2d", quoted=True) == Command(Verb.SNOOZE, until=at(5, 7))
    assert read("snooze tue") is None
    assert read("snooze", quoted=True) is None
    assert read("snooze 12", quoted=True) is None


@pytest.mark.parametrize("verb", ["who", "note", "find", "ignore", "snooze"])
def test_a_quote_reply_still_needs_other_arguments(verb: str) -> None:
    assert read(verb, quoted=True) is None


WHEN = {
    "today": at(3, 17),
    "tonight": at(3, 20),
    "tomorrow": at(4, 7),
    "thu": at(4, 7),
    "fri": at(5, 7),
    "sat": at(6, 7),
    "sun": at(7, 7),
    "mon": at(8, 7),
    "tue": at(9, 7),
    "wed": at(10, 7),  # Today's weekday is next week.
    "1d": at(4, 7),
    "10d": at(13, 7),
    "1w": at(10, 7),
    "3w": at(24, 7),
    "999d": datetime(2029, 10, 29, 7, tzinfo=UTC),
    "2027-03-01": at(1, 7, month=3),
    "2028-02-29": datetime(2028, 2, 29, 7, tzinfo=UTC),
    "2027-01-01": at(1, 7, month=1),  # Past: the caller refuses it.
}


@pytest.mark.parametrize("word", WHEN)
def test_every_when_form(word: str) -> None:
    for spelled in (word, word.upper()):
        expected = Command(Verb.SNOOZE, ref=4, until=WHEN[word])
        assert read(f"snooze 4 {spelled}") == expected


@pytest.mark.parametrize(
    "word",
    [
        *("yesterday", "monday", "tues", "noon", "next week", "tomorow", "1m", "1y", "3h"),
        *("0d", "0w", "01d", "1000d", "-1d", "+1d", "1.5d", "1 d", "d", "w"),
        *("2027-2-3", "20270203", "2027-02-30", "2027-13-01", "2027-00-10", "0000-01-01"),
        *("2027/02/03", "03-02-2027", "2027-W05-3", "2027-034", "2027-02-03T07:00"),
    ],
)
def test_other_when_words_match_nothing(word: str) -> None:
    assert read(f"snooze 4 {word}") is None


def test_days_are_counted_in_the_owners_zone() -> None:
    late = datetime(2027, 2, 3, 23, 30, tzinfo=UTC)  # Already Thursday in Paris.
    assert parse_when("today", now=late, zone=PARIS) == at(4, 16)
    assert parse_when("thu", now=late, zone=PARIS) == at(11, 6)
    assert parse_when("thu", now=late, zone=UTC_ZONE) == at(4, 7)
    early = datetime(2027, 2, 3, 2, tzinfo=UTC)  # Still Tuesday in New York.
    assert parse_when("tomorrow", now=early, zone=NEW_YORK) == at(3, 12)


def test_the_clock_offset_does_not_matter() -> None:
    elsewhere = NOW.astimezone(ZoneInfo("Pacific/Kiritimati"))
    assert parse_when("today", now=elsewhere, zone=UTC_ZONE) == at(3, 17)


@pytest.mark.parametrize(
    "zone,today,expected",
    [
        # Spring forward and autumn back, both sides of the change.
        (PARIS, date(2027, 3, 27), datetime(2027, 3, 28, 5, tzinfo=UTC)),
        (PARIS, date(2027, 3, 26), datetime(2027, 3, 27, 6, tzinfo=UTC)),
        (PARIS, date(2027, 10, 30), datetime(2027, 10, 31, 6, tzinfo=UTC)),
        (PARIS, date(2027, 10, 29), datetime(2027, 10, 30, 5, tzinfo=UTC)),
        (NEW_YORK, date(2027, 3, 13), datetime(2027, 3, 14, 11, tzinfo=UTC)),
        (NEW_YORK, date(2027, 11, 6), datetime(2027, 11, 7, 12, tzinfo=UTC)),
    ],
)
def test_a_wake_time_keeps_local_wall_time_across_dst(
    zone: ZoneInfo, today: date, expected: datetime
) -> None:
    now = datetime(today.year, today.month, today.day, 12, tzinfo=zone)
    for word in ("tomorrow", "1d", expected.date().isoformat()):
        until = parse_when(word, now=now, zone=zone)
        assert until == expected
        assert until is not None and until.astimezone(zone).hour == 7


@pytest.mark.parametrize(
    "now",
    [
        datetime(2027, 3, 27, 23, 30, tzinfo=PARIS),  # The night clocks skip an hour.
        datetime(2027, 3, 28, 3, 0, tzinfo=PARIS),
        datetime(2027, 10, 31, 2, 30, tzinfo=PARIS, fold=0),  # The repeated hour.
        datetime(2027, 10, 31, 2, 30, tzinfo=PARIS, fold=1),
    ],
)
def test_counts_are_calendar_days_around_the_change(now: datetime) -> None:
    for word, days in (("1d", 1), ("1w", 7), ("today", 0), ("tonight", 0)):
        until = parse_when(word, now=now, zone=PARIS)
        assert until is not None
        assert until.astimezone(PARIS).date() == now.date() + timedelta(days=days)


def test_a_date_before_the_calendar_in_utc_matches_nothing() -> None:
    ahead = ZoneInfo("Etc/GMT-14")  # UTC+14: morning there is the previous day in UTC.
    assert parse_when("0001-01-01", now=NOW, zone=ahead) is None


def test_counting_past_the_end_of_the_calendar_matches_nothing() -> None:
    assert parse_when("1d", now=datetime(9999, 12, 31, tzinfo=UTC), zone=UTC_ZONE) is None


def test_the_clock_must_be_aware() -> None:
    naive = NOW.replace(tzinfo=None)
    with pytest.raises(ValueError, match="aware clock"):
        parse("open", now=naive, zone=UTC_ZONE)
    with pytest.raises(ValueError, match="aware clock"):
        parse_when("today", now=naive, zone=UTC_ZONE)


def test_length_limits() -> None:
    longest = "find " + "a" * (MAX_COMMAND - 5)
    assert read(longest) == Command(Verb.FIND, text="a" * (MAX_COMMAND - 5))
    assert read(longest + "a") is None
    assert read(longest + " ") is None
    assert read("done 12" + " " * MAX_COMMAND) is None
    note = "b" * MAX_NOTE
    assert read(f"note {note}") == Command(Verb.NOTE, text=note)
    assert read(f"note {note}b") is None
    assert read("note " + " " * (MAX_NOTE + MAX_COMMAND)) is None


def test_reference_numbers_stay_within_bigint() -> None:
    assert read("done " + "9" * 18) == Command(Verb.DONE, ref=10**18 - 1)
    assert read("done " + "9" * 19) is None
    assert read("snooze " + "9" * 19 + " tue") is None


@pytest.mark.parametrize(
    "text",
    [
        *("", " ", "don 12", "donee 12", "done12", "done: 12", "done #12", "done 12.", "done 12!"),
        *("done 0", "done 012", "done -1", "done +1", "done 1 2", "done 1,2", "done twelve"),
        *("/done 12", ".done 12", '"done 12"', "> done 12", "please done 12", "done 12 please"),
        *("open 1", "open!", "digest now", "opens", "who", "who ", "note", "note   ", "find"),
        *("ignore", "snooze 12", "snooze tue 12", "snooze12 tue", "snooze 12tue", "approve five"),
        *("undo 12", "send Dana hello", "reply 12 ok", "whoDana", "note:buy tea"),
        "[1] Dana asks for the report. Reply: done 1",
        "1. done 1",
    ],
)
def test_near_misses_match_nothing(text: str) -> None:
    assert read(text) is None


LINE_BREAKS = ["\n", "\r", "\r\n", "\x0b", "\x0c", "\x1c", "\x85", "\u2028", "\u2029"]


@pytest.mark.parametrize("text", EXAMPLES)
@pytest.mark.parametrize("break_", [*LINE_BREAKS, "\t", "\x00"])
def test_more_than_one_line_matches_nothing(text: str, break_: str) -> None:
    middle = len(text) // 2
    for spelled in (
        break_ + text,
        text + break_,
        text[:middle] + break_ + text[middle:],
        f"{text}{break_}{text}",
    ):
        assert read(spelled) is None
        assert read(spelled, quoted=True) is None


@pytest.mark.parametrize(
    "text",
    [
        "d\u043ene 12",  # Cyrillic o
        "\u0455nooze 12 tue",  # Cyrillic s
        "\u017fnooze 12 tue",  # long s
        "snooze 12 \u017fun",
        "snooze 12 wee\u212a",
        "as\u212a 12",
        "\uff44\uff4f\uff4e\uff45 12",  # fullwidth verb
        "d\u00f3ne 12",
        "do\u0301ne 12",
        "D\u0130GEST",
        "d\u0131gest",
        "done \uff11\uff12",  # fullwidth digits
        "done \u0661\u0662",  # Arabic-Indic digits
        "done 1\u00b2",
        "done\u00a012",  # no-break space
        "done\u300012",
        "\u00a0done 12",
        "done 12\u00a0",
        "open\u00a0",
        "\u200bdone 12",
        "done 12\u200b",
        "do\u200bne 12",
        "\u202edone 12",
        "\ufeffopen",
        "snooze 12 2027\u201102\u201103",  # non-breaking hyphens
        "snooze 12 \uff12d",
        "snooze 12 t\u043emorrow",
        "who \u00a0",
        "note \ud800",
    ],
)
def test_unicode_look_alikes_match_nothing(text: str) -> None:
    assert read(text) is None
    assert read(text, quoted=True) is None


def test_a_non_ascii_when_word_matches_nothing() -> None:
    assert parse_when("\u017fun", now=NOW, zone=UTC_ZONE) is None


def test_fuzzed_strings_match_nothing() -> None:
    """Random text whose first word is not a verb never parses, and never raises."""
    source = random.Random(3)  # noqa: S311
    alphabet = string.printable + "\u00a0\u043e\u017f\u212a\u2028\u200b\uff11é☕"
    words = [*(verb.value for verb in Verb), "12", "tue", "3d", " ", " ", "\n"]
    for _ in range(20_000):
        pieces = source.choices([*words, *alphabet], k=source.randint(0, 12))
        text = "".join(pieces)
        first = text.strip(" ").split(" ", 1)[0].lower()
        result = read(text, quoted=source.random() < 0.5)
        if first not in set(Verb):
            assert result is None, repr(text)


def test_fuzzed_damage_to_a_command_matches_nothing() -> None:
    """One foreign character anywhere in a command without free text defeats it."""
    source = random.Random(4)  # noqa: S311
    commands = [text for text, command in EXAMPLES.items() if command.text is None]
    foreign = "!?.,;:'\"#*_()[]{}<>/\\|\n\t\u00a0\u043e\u200b\u2028é☕"
    for _ in range(5_000):
        text = source.choice(commands)
        position = source.randint(0, len(text))
        damaged = text[:position] + source.choice(foreign) + text[position:]
        assert read(damaged) is None, repr(damaged)
