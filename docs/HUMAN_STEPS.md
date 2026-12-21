# Steps only you can do

The full list arrives with P1 and P5. These matter now.

## Changing a gate

Workflows, `ci/`, scanner settings and existing invariant tests are frozen: `guard` fails any pull request that touches them (bumping a pinned action or image is allowed). To change one on purpose, remove `guard` from the required checks in the repository's branch settings, merge after reading the diff yourself, then run `ci/protect-main.sh` again.

## If the data check fails on a pushed branch

The repository is public, so treat the data as published: rewrite the branch, delete the pull request's refs through GitHub support, and rotate anything secret.

## Before the autonomous build

- Run it in a container that holds only a token for this repository and your Claude and Codex sign-ins. Do not run it with `--dangerously-skip-permissions` on a machine with other accounts signed in.

## Before any real messages

- Turn off model training: <https://claude.ai/settings/data-privacy-controls>, and "Improve the model for everyone" in ChatGPT settings.

## Browser password setup

Generate the owner verifier with `uv run python -m relance.web.auth /path/to/private/hash`.
The command prompts for the password and creates the file with mode `0600`.
Mount the verifier at the path in `RELANCE_WEB_PASSWORD_FILE`. Set
`RELANCE_WEB_HOSTS` to the HTTPS hostname used by Tailscale Serve. The
configured UI runs with one worker. For a host-side process, use:

```sh
uv run uvicorn relance.web.browser:from_env --factory --host 127.0.0.1 --workers 1 --no-access-log
```

Serve that loopback port over HTTPS with Tailscale Serve and restrict access to
the intended tailnet users. Preserve the configured Host and keep the listener
private. [Tailscale Serve documentation](https://tailscale.com/kb/1242/tailscale-serve).

For rotation, stop the browser service, generate a new verifier into a new
private file, then revoke all active rows in `core.web_sessions`. Replace the
mounted verifier and restart the browser service. Retain the original verifier
only according to your credential backup policy.

## Upgrade and recover at schema revision 0004

1. Stop every ingest writer and let its database transactions finish. Take a
   backup and run the migration to revision 0004.
2. Start the updated ingest writers after the migration commits. PostgreSQL
   rejects inserts from older ingest code after the migration, even if an old
   process reconnects. Existing messages stay readable.
### Recovery after a committed upgrade

Deploy a compatible forward fix against revision 0004. A previous ingest binary
cannot write to this revision.

Restore a pre-upgrade backup only to a separate offline recovery target.
Preserve the original revision 0004 database for a forward fix. Before the
restore, stop all ingest writers, readers, and event consumers for the
recovery target. Isolate the restored database from application traffic
and keep its downstream outputs unavailable.

Returning a restored copy to service requires reapplying every post-backup
erasure and tombstone with a compatible recovery writer, reconciling affected
downstream outputs, and verifying that both the restored database and the
outputs exclude retracted content. Keep the copy isolated until those checks
can be completed. Phase 5 will provide restore and reconciliation tooling.
Use a compatible forward fix on the original database to recover revision
0004 in the current release.
