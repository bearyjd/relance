"""P2-05: evidence already behind an item neither duplicates it nor revives a closed one."""

from itertools import combinations
from uuid import UUID

import pytest

from relance.crm.dedupe import Existing, Proposal, choose
from relance.crm.items import Status

CONVERSATION, PERSON = UUID(int=1), UUID(int=2)
SOURCES = [UUID(int=number) for number in (3, 4, 5)]
SUBSETS = [frozenset(picked) for size in (1, 2, 3) for picked in combinations(SOURCES, size)]
STATUSES: tuple[Status, ...] = ("open", "snoozed", "done", "dismissed")


@pytest.mark.parametrize("status", STATUSES)
@pytest.mark.parametrize("named", [None, 1])
def test_a_rerun_never_inserts_and_never_merges_into_a_closed_item(
    status: Status, named: int | None
) -> None:
    for held in SUBSETS:
        prior = Existing(CONVERSATION, 1, "ask", PERSON, status, held)
        for cited in (subset for subset in SUBSETS if subset <= held):
            choice = choose(Proposal(CONVERSATION, "ask", PERSON, cited, named), [prior])
            assert choice.disposition != "insert"
            if status in {"done", "dismissed"}:
                assert choice.disposition == "ignore"


@pytest.mark.parametrize("status", ["done", "dismissed"])
def test_no_evidence_merges_into_a_closed_item(status: Status) -> None:
    for held in SUBSETS:
        prior = Existing(CONVERSATION, 1, "ask", PERSON, status, held)
        for cited in SUBSETS:
            for named in (None, 1):
                choice = choose(Proposal(CONVERSATION, "ask", PERSON, cited, named), [prior])
                assert choice.disposition != "merge"
