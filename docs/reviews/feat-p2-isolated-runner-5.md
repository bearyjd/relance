# Defensive review 5

Reviewed head `c8e5504790a52b4b3a154a608103d2b6679cf095`.

The supplied CI reports all required checks passing on `c8e5504790a52b4b3a154a608103d2b6679cf095`, with 85.02% coverage against the 85% floor. The supplied full `make check` also passed. This review used only the supplied material.

1. **Medium** `relance/extraction/launcher.py:106` — Named-container removal is best effort. A second cancellation can interrupt the removal await, and a nonzero removal exit status goes unchecked because `runner.invoke` returns it as a `CLIResponse`. The worker can remain until Podman’s runtime limit, and the launcher cannot confirm removal. Give cleanup independent ownership with a bounded deadline, check the removal status, and surface a generic cleanup failure while preserving the original cancellation or exchange error.

2. **Medium** `relance/extraction/runner.py:141` — The worker’s loopback proxy leaves active connection handlers untracked. Closing the listening server does not close its existing streams. A stalled handler can delay worker shutdown until an outer deadline, turning a completed CLI exchange into a timeout. Track active handlers and writers, cancel and close them on context exit, and bound the shutdown wait. The host listener already aborts tracked clients on exit and releases process slots through task completion callbacks. Its stream close gives graceful shutdown one second before aborting.

3. **Low** `tests/unit/test_llm_launcher.py:74` — The cancellation test verifies the removal command through a mock. It does not establish that Podman removed the container or exercise the production credential and socket mounts. The supplied offline Claude result shows one reported destination, and the documented isolation smoke runs without the provider mounts. Add a credential-free integration check using the production launcher, synthetic credentials, and an inert worker image. Assert container absence after cancellation and exchange failure, along with mount visibility, namespace isolation, and relay slot recovery.

VERDICT: pass
