"""The owner's time zone is one setting, read when a service starts."""

import os
import subprocess
import sys

import pytest

SHOW = (
    "from relance.extraction.schedule import TIMEZONE\n"
    "from relance.relay.service import ZONE as relay\n"
    "from relance.web.item_views import ZONE as web\n"
    "print(TIMEZONE, relay.key, web.key)"
)


def start(zone: str | None) -> subprocess.CompletedProcess[str]:
    env = {key: value for key, value in os.environ.items() if key != "RELANCE_TIMEZONE"}
    if zone is not None:
        env["RELANCE_TIMEZONE"] = zone
    return subprocess.run(  # noqa: S603 - this interpreter and a fixed program
        [sys.executable, "-c", SHOW], env=env, capture_output=True, text=True, check=False
    )


@pytest.mark.parametrize(("zone", "used"), [(None, "UTC"), ("", "UTC"), ("Europe/Zurich",) * 2])
def test_every_part_uses_the_configured_zone(zone: str | None, used: str) -> None:
    assert start(zone).stdout.split() == [used] * 3


def test_an_unknown_zone_stops_the_service() -> None:
    assert start("Europe/Nowhere").returncode != 0


def test_a_due_date_keeps_its_day_east_of_utc() -> None:
    program = (
        "from datetime import datetime\n"
        "from relance.web.item_views import ZONE\n"
        "stored = datetime.fromisoformat('2027-01-09T23:00:00+00:00')\n"
        "print(stored.astimezone(ZONE).date())"
    )
    env = {**os.environ, "RELANCE_TIMEZONE": "Europe/Zurich"}
    result = subprocess.run(  # noqa: S603 - this interpreter and a fixed program
        [sys.executable, "-c", program], env=env, capture_output=True, text=True, check=True
    )
    assert result.stdout.strip() == "2027-01-10"
