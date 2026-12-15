"""Invariant 7: no real data in git."""

from pathlib import Path

import pytest

from ci import no_real_data

ROOT = Path(__file__).resolve().parents[2]
# Assembled at run time so that this file does not trip the check it tests.
REAL_LOOKING = ["+33" + "612345678", "+1 (212) " + "867-5309", "212-" + "867-5309"]
FICTIONAL = ["+1 555-555-0142", "+12125550199", "(212) 555-0100", "+447700900123"]


@pytest.mark.parametrize("number", REAL_LOOKING)
def test_real_looking_numbers_fail(number: str) -> None:
    assert no_real_data.findings("notes.md", f"call {number} today".encode())


@pytest.mark.parametrize("number", FICTIONAL)
def test_reserved_fictional_numbers_pass(number: str) -> None:
    assert no_real_data.findings("notes.md", f"call {number} today".encode()) == []


def test_the_report_does_not_repeat_the_number() -> None:
    (finding,) = no_real_data.findings("notes.md", REAL_LOOKING[0].encode())
    assert REAL_LOOKING[0] not in finding


@pytest.mark.parametrize(
    "path",
    [
        ".env",
        "deploy/.env.production",
        "data/eval/seg.jsonl",
        "signal-cli/data/1234",
        "x/accounts.json",
        "x/msg-cache/1",
    ],
)
def test_private_paths_fail(path: str) -> None:
    assert no_real_data.findings(path, b"")


def test_env_example_passes() -> None:
    assert no_real_data.findings(".env.example", b"KEY=\n") == []


def test_this_repository_is_clean() -> None:
    assert no_real_data.scan(str(ROOT), "HEAD") == []
