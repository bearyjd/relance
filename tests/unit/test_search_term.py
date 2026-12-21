import pytest

from relance.web.search import normalize


def test_search_validates_the_term_without_echoing_private_text() -> None:
    assert normalize("  fixture \t input ") == "fixture input"
    for term in (" x ", "x" * 161, "synthetic\x00marker"):
        with pytest.raises(ValueError, match="2–160") as failure:
            normalize(term)
        assert term not in str(failure.value)
