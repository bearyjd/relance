# Defensive review 4

Reviewed head `9a0269d41cc0c6b157e241554e8abc9169237d75`.

I found no high or critical issue in the supplied diff for `9a0269d41cc0c6b157e241554e8abc9169237d75`. The host relay checks the four-per-run and sixteen-per-process limits before creating a tunnel task. It dials the screened numeric IPv4 address on port 443, and the provider CLI owns TLS verification. The launcher uses a local immutable image ID with pulls disabled, private namespaces, read-only credential and socket mounts, a 64 MiB scratch tmpfs, and no `/dev/shm` mount. The production worker checks the scratch capacity and rejects unexpected mounts.

1. **Medium** · `relance/extraction/egress.py:74` — A graceful socket close can leave buffered writes pending. If `wait_closed()` times out, the helper returns without aborting the transport. The tunnel then releases its admission slot while the socket can remain open, so the process-wide task limit does not bound all live sockets. Abort the transport when the graceful-close deadline expires or cleanup is cancelled.

2. **Medium** · `relance/extraction/launcher.py:98` — Cancelling the host exchange kills and reaps the Podman client process group. That cleanup does not confirm that the separately managed container has stopped. A cancelled run can retain its credential mount and consume resources until Podman’s lifetime limit takes effect. Track each container by a unique identifier, explicitly stop and remove it on cancellation, and verify that cleanup completed.

3. **Medium** · `relance/extraction/egress.py:144` — Listener shutdown snapshots the tracked tasks immediately after closing the listening socket. An accepted connection whose callback is already queued can register after that snapshot and escape the cancellation pass. Set a shutdown flag before closing the server and abort any connection presented to the callback after that point.

4. **Low** · `docs/HUMAN_STEPS.md:148` — The documented isolation smoke command omits `--ipc=none`, which the production launcher supplies. Podman’s default `/dev/shm` mount can cause the worker’s mount check to reject the documented command. Give the smoke command the production IPC setting.

The supplied exact-head CI checks report success. The local transcript separately reports **84.97% coverage against an 85% requirement**, so the local coverage gate failed even though the listed test groups passed. The supplied provider evidence covers offline behavior and fixtures. Live authorization remains unverified.

VERDICT: pass
