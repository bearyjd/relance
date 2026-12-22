"""The worker process must not load any code that can reach a language model."""

import importlib.util
import json
import subprocess
import sys


def test_worker_loads_no_provider_or_dispatch_code() -> None:
    script = (
        "import json, sys, relance.worker; "
        "print(json.dumps(sorted(m for m in sys.modules if m.startswith('relance'))))"
    )
    result = subprocess.run(
        [sys.executable, "-c", script], check=True, capture_output=True, text=True
    )
    loaded = set(json.loads(result.stdout))
    assert "relance.worker" in loaded and "relance.extraction.queue" in loaded
    blocked = {
        f"relance.extraction.{name}"
        for name in (
            "egress",
            "fake",
            "http_providers",
            "launcher",
            "leases",
            "pipeline",
            "provider",
            "runner",
            "subscription",
        )
    } | {"relance.knowledge.dispatch", "relance.knowledge.proposals", "relance.relay.gateway.app"}
    # A renamed module must not leave this check comparing against nothing.
    assert all(importlib.util.find_spec(name) for name in blocked)
    assert not loaded & blocked
