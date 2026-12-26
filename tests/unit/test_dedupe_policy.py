from uuid import uuid4

import pytest

from relance.crm.dedupe import Dedupe, Existing, Proposal, choose

CONVERSATION, OTHER, CONTACT, DIFFERENT = uuid4(), uuid4(), uuid4(), uuid4()
EARLIER, FRESH = uuid4(), uuid4()


def test_dedupe_uses_scope_kind_and_counterparty_and_ignores_ambiguous_ties() -> None:
    proposal = Proposal(CONVERSATION, "ask", CONTACT, frozenset({EARLIER, FRESH}), 11)
    full = proposal.sources
    partial = frozenset({FRESH})
    items = [
        Existing(CONVERSATION, 19, "ask", CONTACT, "open", full),
        Existing(OTHER, 10, "ask", CONTACT, "dismissed", full),
        Existing(CONVERSATION, 11, "ask", DIFFERENT, "open", full),
        Existing(CONVERSATION, 12, "commitment", CONTACT, "open", full),
        Existing(CONVERSATION, 13, "ask", CONTACT, "open", partial),
        Existing(CONVERSATION, 18, "ask", CONTACT, "snoozed", full),
    ]
    assert choose(proposal, items) == Dedupe("ignore")
    assert choose(proposal, list(reversed(items))) == Dedupe("ignore")
    assert choose(proposal, items[:-1]) == Dedupe("merge", 19)
    assert choose(proposal, items[1:4]) == Dedupe("insert")


def test_closed_or_redacted_refs_only_suppress_prior_evidence() -> None:
    earlier = frozenset({EARLIER})
    fresh = frozenset({FRESH})
    known = Existing(CONVERSATION, 9, "ask", CONTACT, "open", earlier)
    assert choose(Proposal(CONVERSATION, "ask", CONTACT, fresh, 9), [known]) == Dedupe("merge", 9)
    closed = Existing(CONVERSATION, 9, "ask", CONTACT, "done", earlier)
    assert choose(Proposal(CONVERSATION, "ask", CONTACT, fresh, 9), [closed]) == Dedupe("insert")
    assert choose(Proposal(CONVERSATION, "ask", CONTACT, earlier, 9), [closed]) == Dedupe(
        "ignore", 9
    )
    dismissed = Existing(CONVERSATION, 10, "ask", CONTACT, "dismissed", earlier)
    assert choose(Proposal(CONVERSATION, "ask", CONTACT, earlier), [dismissed]) == Dedupe(
        "ignore", 10
    )
    redacted = Existing(CONVERSATION, 11, "ask", CONTACT, "open", earlier, source_redacted=True)
    assert choose(Proposal(CONVERSATION, "ask", CONTACT, fresh, 11), [redacted]) == Dedupe("insert")
    assert choose(Proposal(CONVERSATION, "ask", CONTACT, fresh), [dismissed]) == Dedupe("insert")
    with pytest.raises(ValueError):
        choose(Proposal(CONVERSATION, "ask", CONTACT, frozenset()), [])


def test_current_reference_distinguishes_obligations_sharing_one_source() -> None:
    source = frozenset({FRESH})
    live = Existing(CONVERSATION, 9, "ask", CONTACT, "open", source)
    closed = Existing(CONVERSATION, 10, "ask", CONTACT, "dismissed", source)
    assert choose(Proposal(CONVERSATION, "ask", CONTACT, source, 9), [live, closed]) == Dedupe(
        "merge", 9
    )
    ambiguous = Existing(CONVERSATION, 11, "ask", CONTACT, "open", frozenset({EARLIER}))
    assert choose(Proposal(CONVERSATION, "ask", CONTACT, source, 11), [live, ambiguous]) == Dedupe(
        "ignore"
    )
