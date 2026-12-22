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
uv run python -m relance.serve web relance.web.browser:from_env 127.0.0.1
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

## Phase 1 simulator

Set `POSTGRES_PASSWORD` in your untracked `.env`, then run
`podman compose up -d --build`. The simulator has fictional conversations.
The only host port is the web UI at `http://localhost:8000` by default. Use
`relance-simulator` as the simulator password. Choose a fictional conversation
in Settings. Stop the simulator's PostgreSQL service, wait five seconds, and
start it again. The follower reconnects and the simulator replays the fixtures.

## Link the real Signal account

Use a separate Compose project and fresh volumes for the real account. Install
signal-cli v0.14.11, set up a dedicated private account directory outside the
checkout, and run `signal-cli --data-dir "$SIGNAL_STATE" link -n Relance` in
a terminal. In Signal on your phone, open Linked devices and scan its QR code.
Treat the link output and account directory as sensitive.

Run the daemon with exactly the one linked account and a dedicated socket directory.

```sh
signal-cli --data-dir "$SIGNAL_STATE" daemon --socket "$SIGNAL_SOCKET_DIR/signal.sock" \
  --receive-mode=manual --no-receive-stdout --ignore-attachments --ignore-stories \
  --ignore-avatars --ignore-stickers
```

Grant the gateway's mapped UID 10001 permission to traverse the socket
directory and connect to the private socket. Keep the account data directory
outside that mount. Configure these values locally before the first start.

- `RELANCE_LIVE_SOCKET_DIR` points to the absolute socket directory.
- `RELANCE_SIGNAL_OWNER_ACI` is the linked account's ACI.
- `RELANCE_WEB_PASSWORD_HASH` is the owner verifier generated above. Quote it as
  a literal value so Compose preserves its dollar signs.
- `RELANCE_WEB_HOSTS` includes the Tailscale HTTPS hostname. Keep `localhost`
  in the list if you also use the loopback health probe.
- `RELANCE_WEB_ORIGIN` is the same address as an origin, such as
  `https://` followed by that hostname, without a trailing slash. Highlights link
  to it. The default, `http://localhost:8000`, does not open from your phone.

Start with `podman compose -p relance-live -f compose.yaml -f compose.signal.yaml up -d --build`.
The live gateway checks that the socket returns exactly the configured account
before it starts serving HTTP, and checks again on each Signal connection. If
startup fails, check the daemon, socket permissions, and configured ACI locally,
then restart the gateway.
Run the owner-operated read-only contract check documented in
[the Signal contract](signal-cli-contract.md) before enabling conversations.
The live overlay has not been tested with a linked account.
[Signal CLI v0.14.11 manual](https://github.com/AsamK/signal-cli/blob/v0.14.11/man/signal-cli.1.adoc).

## Background worker

The `worker` service needs no setup. Set `RELANCE_CRM_ENABLED=false` or
`RELANCE_KNOWLEDGE_ENABLED=false` in `.env` to stop that consumer's scheduled
changes. Deletions still apply to both. Check it with:

```sh
podman compose exec worker python -c \
  'import urllib.request as r; print(r.urlopen("http://127.0.0.1:8000/healthz").read().decode())'
```

It reports extraction dispatch as `disabled` and counts the messages waiting for it.
The status is `degraded` while a job is failing or overdue. If a job stays overdue
with no failures, it is hanging: restart the `worker` service.

## Knowledge vault

Approved notes and manual notes are written as Markdown files to the `vault` volume, and need no
setup. Copy them out with:

```sh
mkdir -p vault-copy && podman compose exec -T vault tar -c -C /run/relance/vault . | tar -x -C vault-copy
```

A copy is not updated: delete it when you no longer need it, because later deletions only reach the
volume. You may rename, move and edit files in the volume itself. Keep the `relance_id` line at the
top, since a renamed file is found by it when its source is deleted. Do not put other tools' private
files there: a file the service cannot read keeps removals retrying.

Check it like the worker, with `vault` as the service name. `pending` counts notes waiting for consent
or for a retry. While `retrying` is above zero, look for `vault_delivery_failed` in the service's log.

## Logs, health and metrics

Each service writes one JSON object per line: a fixed event name, and for a failure the error class
and the line of Relance code that raised it (`at`). Error messages are never written, because they
can quote a message, a name or a number. To learn why a service did not start, read the code at
`at`. A live gateway that cannot confirm your account logs `signal_owner_unverified`. A record from a library shows as `external_log`, with its logger. PostgreSQL's log keeps only
fatal errors and its own operating notices, without details or statements. signal-cli writes its own
logs, which Relance does not filter: treat them as private.

The ingest, gateway, worker, relay and vault services answer `/metrics` with counts and states, on
their internal networks only. Read one with:

```sh
podman compose exec -T worker python -c \
  "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8000/metrics').read().decode())"
```

The gateway's `/healthz` shows the link as `up`, `down` or `unknown` (nothing is asking to receive).
Settings lists the conversations with queued or failed extraction work.

## Label your evaluation set

The labelling page is off by default. It lets you turn stored messages from
enabled conversations into the eval set described in [EVAL.md](EVAL.md). It
writes only `data/eval/labelled.jsonl` in this checkout, which git ignores.

For a host-side web process, set `RELANCE_LABELLING=true` and restart it. For
rootless Podman, create the directory, hand it to the container user, and add the
overlay to the command you already use to start the stack:

```sh
mkdir -p data/eval && podman unshare chown -R 10001:10001 data/eval
podman compose -p relance-live -f compose.yaml -f compose.signal.yaml \
  -f compose.labelling.yaml up -d
```

Open `/label`, pick a conversation, mark the first and last message of a segment,
and fill in what extraction should produce. When you are done, restart without the
overlay, take the files back with `podman unshare chown -R 0:0 data/eval`, and
score the set. The overlay has not been tested with rootful Docker.

```sh
uv run python scripts/eval.py --baseline eval/baseline.json \
  --corpus data/eval/labelled.jsonl --report data/eval/report.json
```

The scorer only runs the offline `FakeLLM`. Exit status 1 is expected, because
the committed thresholds describe the synthetic corpus. Exit status 2 means the
set was refused. It needs at least one `ask`, one `commitment`, one due date, one
knowledge label and one resolution before it can be scored.

The file holds real message text in the clear. While the page is turned on, a
segment is removed within about a minute of one of its messages being deleted,
edited or erased by retention. While it is off nothing re-checks the file, so
delete it when you no longer need it, along with any copy you made. Editing message
text in the file by hand removes that segment at the next check.

Keep one JSON object per line. A line that is not one cannot be traced to its
messages, so it is never checked or removed, even if it holds text you have since
deleted. The other lines are still checked, but `/label` answers "Relance storage
unavailable", saving is refused and the web log repeats `label_recheck_failed`. Repair or delete
the line.

Disabling a conversation does not remove segments you already labelled. Starting
the page against a different or restored database removes segments it cannot
match, including any whose stored message can no longer be decrypted.

## Signal link alerts

Set `RELANCE_NTFY_TOPIC_URL` to your HTTPS topic URL to enable alerts. Each
incident gets one publishing attempt with the fixed text `Relance: check Signal link`.
A valid receive frame clears the incident. The default silence interval is
86400 seconds and can be set with `RELANCE_SIGNAL_SILENCE_SECONDS`. A quiet
account can trigger a silence alert. Database downtime closes the ingest
subscription and the follower reconnects after PostgreSQL recovers.
[ntfy publishing documentation](https://docs.ntfy.sh/publish/).

The Compose migration service keeps the database bootstrap credential. Web,
ingest, the worker, the vault and the relay use separate generated database users.
The worker, the vault and the relay have no field key. The first provisioning
transaction binds the database to its deployment mode, owner ACI, and field
key. Preserve the `field` volume together with the database backup. A database
with a missing or different field key must recover its matching key before
the application services start. Use a fresh Compose project for a new deployment.

Use an access-controlled ntfy topic for a linked account. Its server can see
the alert timing and topic even though the message is fixed. A publishing
failure is recorded as a generic service warning. The health timer observes
the active receive stream, so it measures event silence only while ingest is
connected. An ntfy alert does not interrupt that receive stream.

## Getting notified of highlights

Signal may not notify you about a message in Note to Self. Two settings can help.
Both are off by default. Set them in `.env`, then recreate the gateway with your
usual `up -d` command.

- `RELANCE_SIGNAL_NOTIFY_SELF=true` makes signal-cli send each relay message,
  command answers included, as a normal message to yourself, which Signal may
  notify you about.
- `RELANCE_NTFY_HIGHLIGHTS=true` publishes the fixed text `Relance: new highlight`
  to `RELANCE_NTFY_TOPIC_URL` after highlights are posted. It needs that HTTPS
  topic URL, and the gateway refuses to start without it. Subscribe to the topic
  in the ntfy app on your phone.

The ping holds no names, counts, message text or links. It is sent once for the
highlights posted together, never in quiet hours (21:00 to 07:00 UTC) and not
for command answers. It is best effort: it is tried once, so a failure loses that
ping, never the highlight, and logs a warning without the URL. A highlight whose
delivery was not confirmed gets no ping.

After linking, turn on one setting at a time and see which reaches your lock
screen.

## Import a WhatsApp export

This is optional. The parser has not been checked against a real export, so try a short chat first.

1. In WhatsApp, export the chat without media. Unzip it if you get a zip file.
2. In Settings, create a WhatsApp conversation for that chat and choose the text file.
3. Check the dates, choose the participant who is you, and import.

Later exports of the same chat go into the same conversation and add only new messages. If you
answered wrongly the first time, disable that conversation and create a new one. Delete the
export from your computer yourself: Relance only drops its own copy.

To join the same person across Signal and WhatsApp, open Contacts, then Merge suggestions. Check
the conversations on both sides before you merge. You can undo a merge on the same page.

## WhatsApp bridge (optional, untested against the live service)

**Ban risk.** WhatsApp says an account
[may be temporarily or permanently banned](https://faq.whatsapp.com/general/download-and-installation/about-linked-devices)
for linking an unofficial app, and its [terms](https://www.whatsapp.com/legal/terms-of-service)
forbid automated or unauthorised collection. A bridge such as
[mautrix-whatsapp](https://github.com/mautrix/whatsapp) is an unofficial app linked to your account.
Losing the account is possible. Importing exports carries none of this risk.

Relance's adapter is tested only against a simulator. It only reads, but the bridge can still send to
WhatsApp if a Matrix client posts in a bridged room, and it may send receipts. Run the homeserver and
the bridge yourself, keep them private, and post nothing in those rooms.

1. Set up your homeserver and the bridge, with room encryption off: encrypted rooms are not read.
2. Create a separate Matrix account for Relance. Join it to only the rooms you want read, and give it
   a power level too low to post. Relance never joins a room itself.
3. Put that account's access token alone in a file outside the checkout, readable by user 10001
   in the container and by nobody else (`podman unshare chown 10001:10001 FILE`, mode `0400`).
4. In `.env`, set `RELANCE_MATRIX_ORIGIN` (`https://`, or `http://` to a single-label host name),
   `RELANCE_MATRIX_TOKEN_PATH` (that file) and `RELANCE_MATRIX_SELF`: every Matrix user ID that is
   you, separated by commas, including your own WhatsApp ghost user if the bridge uses one for you.
   Set `RELANCE_MATRIX_BOTS` to the bridge's bot user (mautrix-whatsapp's default is
   `@whatsappbot:your.server`). A wrong value here erases disappearing messages when their timer
   runs out, instead of keeping them.
5. Add `-f compose.yaml -f compose.bridge.yaml` to your usual `up -d` command. Connect the
   homeserver to the `matrix` network, or use an address the ingest container can reach.
6. In Settings, enter each room's ID and enable it. Messages from before that moment are not stored.

Look for `bridge_read_failed`, `bridge_failed` and `bridge_history_cut_short` in the ingest log: the
health check does not report this adapter.
To turn it off, recreate the stack without the override file. Deletions made on WhatsApp while it is
off are applied when you turn it on again. Messages are caught up to 10,000 events per room.

Disappearing messages are kept, as for Signal: the bridge bot's "Message disappeared" redaction is
ignored. One whose timer ran out before the adapter read it cannot be stored. Bridged messages carry
no timer badge. A message you "delete for me" on your phone may be erased here too, because the
bridge redacts it like any other deletion.

## Isolated subscription CLI worker

`Containerfile.llm` builds the one-request worker for Linux AMD64. The worker
expects a redacted extraction JSON object on stdin and returns the CLI event
stream to the subscription adapter. Deployment and live verification are
separate steps. The synthetic checks run with networking disabled and without
provider credentials.

```sh
podman build -f Containerfile.llm -t localhost/relance-llm:dev .
podman run --rm --network none --ipc none --log-driver none --read-only \
  --read-only-tmpfs=false --cap-drop ALL \
  --security-opt no-new-privileges \
  --tmpfs /run/relance-llm:rw,nodev,nosuid,noexec,mode=1777,size=64m \
  --entrypoint /app/.venv/bin/python localhost/relance-llm:dev \
  -c 'from relance.extraction.runner import require_isolation; require_isolation()'
```

An individual worker invocation selects one provider, `claude` or `codex`,
and receives only that provider's secret at `/run/secrets/relance_provider_auth`.
The host-side `PodmanTransport` takes the locally built image ID and private
`0400` credential files for the configured providers. It mounts only the selected
credential and a per-request relay socket, read-only. Each run gets separate
network and PID namespaces, no non-loopback network interface, a bounded tmpfs,
and a container lifetime limit. The host relay only accepts CONNECT requests for
the selected provider's configured HTTPS endpoints. The CLI verifies upstream
TLS through the tunnel. Keep the checkout,
database credentials, Signal socket, field key, and container engine socket
outside the worker. The worker places Codex's temporary auth copy and both
providers' scratch state in its private tmpfs directory. Codex login refreshes in
that copy do not update the mounted original. Keep container logging disabled
and send stdout directly to the validating adapter.
[Claude subscription authentication](https://code.claude.com/docs/en/authentication#generate-a-long-lived-token).
[Codex credential storage](https://learn.chatgpt.com/docs/auth#login-caching).
