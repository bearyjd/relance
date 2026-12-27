"""Decide whether this process may run extraction, and with which kind of model.

`simulator` is the rule-based stand-in and runs only with fictional data. `local` is a model served
on this computer. No setting connects an outside provider.
"""

import os
from typing import Literal

Mode = Literal["disabled", "simulator", "local"]


def extraction_mode() -> Mode:
    """Read the setting. Any other request is refused, not ignored."""
    value = os.environ.get("RELANCE_EXTRACTION", "disabled")
    if value == "disabled":
        return "disabled"
    if value == "local":
        return "local"
    if value != "simulator":
        raise ValueError("RELANCE_EXTRACTION must be disabled, simulator or local")
    if os.environ.get("RELANCE_DEPLOY_MODE") != "simulator":
        raise ValueError("Extraction runs only in the simulator")
    return "simulator"


def simulated_extraction() -> bool:
    """Whether the in-process simulator extracts."""
    return extraction_mode() == "simulator"
