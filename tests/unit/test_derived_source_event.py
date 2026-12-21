from uuid import uuid4

import pytest

from relance.extraction.redactions import DerivedRedactions, SourceEvent


def test_only_retraction_events_need_a_source_and_a_database_connection() -> None:
    store = DerivedRedactions("unused")
    store.apply(SourceEvent("message.edited", None, None))
    with pytest.raises(ValueError, match="requires conversation and message identifiers"):
        store.apply(SourceEvent("message.erased", uuid4(), None))
