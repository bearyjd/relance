"""Decide whether this process may run extraction. Only the simulator can."""

import os


def simulated_extraction() -> bool:
    """Whether the in-process simulator extracts. Any other request is refused, not ignored."""
    value = os.environ.get("RELANCE_EXTRACTION", "disabled")
    if value not in {"disabled", "simulator"}:
        raise ValueError("RELANCE_EXTRACTION must be disabled or simulator")
    if value == "simulator" and os.environ.get("RELANCE_DEPLOY_MODE") != "simulator":
        raise ValueError("Extraction runs only in the simulator")
    return value == "simulator"
