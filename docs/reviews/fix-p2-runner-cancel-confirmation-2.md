# Defensive review 2

Reviewed head `da381ea48d333103a991ca5ef20da4307ecbc08e`.

1. **Medium — `relance/extraction/launcher.py:75`.** The 12-second cleanup timeout can expire before the final existence check. The removal and verification commands allow 10 seconds in total. That leaves two seconds for controller shutdown, subprocess creation, and pipe teardown, which can itself take up to two seconds per invocation. A slow first removal can consume the time needed to remove a late-registered worker and confirm its absence. Use explicit phase deadlines that reserve time for the second removal and the existence check, including subprocess teardown.

2. **Medium — `relance/extraction/launcher.py:82`.** Cleanup waits directly for the controller task after cancelling it. `asyncio` cancellation is cooperative, so the enclosing timeout can wait beyond its deadline while the controller settles. Repeated caller cancellation is shielded correctly, but the launcher still waits for cleanup to finish. Give controller shutdown its own bounded wait. If the controller has not settled by that deadline, report cleanup as unconfirmed and retain responsibility for reaping it and checking the same container name.

On the verified path, the launcher cancels and joins the local controller before the second removal and final existence check. Both removals and the check address the same generated container name through local Podman. The supplied mock covers late registration under two cancellations, and the supplied Podman fixture covers removal of an already-running worker under two cancellations. The supplied CI record reports all required checks passing on `da381ea48d333103a991ca5ef20da4307ecbc08e`.

VERDICT: pass
