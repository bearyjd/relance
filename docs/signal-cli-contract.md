# signal-cli socket contract

Relance targets signal-cli [v0.14.11](https://github.com/AsamK/signal-cli/tree/v0.14.11)
with manual receive over a Unix socket. The daemon and test double use one UTF-8 JSON-RPC
object per line. Replies echo the request ID. A receive notification has no ID and can
arrive between replies, including around the subscribe response.

| Request | Parameters used by Relance or its contract tests | Result |
|---|---|---|
| `version` | None | Object with `version` |
| `listAccounts` | None, in multi-account mode | Account rows with `aci` and nullable `number` |
| `listContacts` | Socket configured for the owner account | Contact rows with `uuid`, nullable `number` and contact metadata |
| `listGroups` | Socket configured for the owner account | Group rows with `id`, `name`, and member address objects |
| `subscribeReceive` | None | Integer subscription ID |
| `unsubscribeReceive` | `subscription`, the ID returned by subscribe | Empty object |
| `send` | `noteToSelf: true`, `message`, optional `notifySelf` | Object with `timestamp` and per-address `results` |
| `sendSyncRequest` | Socket configured for the owner account | Empty object |

The wire format is described in the [pinned JSON-RPC manual](https://github.com/AsamK/signal-cli/blob/v0.14.11/man/signal-cli-jsonrpc.5.adoc).
The [dispatcher](https://github.com/AsamK/signal-cli/blob/v0.14.11/src/main/java/org/asamk/signal/jsonrpc/SignalJsonRpcDispatcherHandler.java)
wraps manual receive notifications under `params.subscription` and `params.result`.
The result contains `account`, an `envelope` when available, and an `exception` on
receive errors. A numbered account can be represented by its phone number. The
simulator uses a synthetic ACI for its numberless account.

An `exception` whose `type` names a failure to read one message (`Protocol…`, `InvalidMetadata…`, `InvalidMessage…`,
`UntrustedIdentity…`, `SelfSend…`) is logged without its text and passed over. Any other ends the
stream. An unlinked account sends a subscriber nothing, so the gateway asks `listAccounts` every five
quiet minutes while subscribed.

The [pinned JSON records](https://github.com/AsamK/signal-cli/tree/v0.14.11/src/main/java/org/asamk/signal/json)
describe envelope source IDs and timestamps, direct data, flattened sent-message
sync data, edits, deletes, reactions, quotes, attachments, and group metadata.
See [DESIGN.md](DESIGN.md#q2-message-types) for handling. Fixtures include
stories for ignored-input coverage. The real daemon is configured to ignore stories.

## Simulator

Run `python3 tools/fake-signal/server.py --socket /path/to/private/signal.sock`
with the socket parent already present, owned by the process user, and mode
`0700`. Build the container image with
`podman build -t localhost/relance-fake-signal tools/fake-signal`. The container
runs as UID/GID 10001 and defaults to `/run/fake-signal/signal.sock`. For two
rootless Podman containers, share a dedicated named volume at `/run/fake-signal`,
use the same user namespace mapping and UID/GID 10001 for both, and mount it
with `:U` on the simulator so Podman assigns the mapped ownership. The socket
is private to that identity. The simulator has no external messaging backend.

The simulator refuses an existing socket. If an abrupt stop left a stale socket,
recreate the dedicated simulation volume after stopping its containers, or remove
the stale socket in the private simulation directory once the simulator is stopped.

Each subscription in `replay` mode delivers the same fictional fixtures. A self
send also emits an in-memory echo on every open subscription for testing loop
prevention, with a timestamp that is unique until the simulator restarts. Use `--mode silent`
for a valid subscription with no events, `--mode unauthorized` for an RPC
authorization error, or `--mode link-loss` for an error notification followed by
EOF. Those scenarios model health signals rather than a specific Signal service
failure sequence. Linking and provisioning stay outside the simulator. Requests use named object
parameters. The simulator accepts only the synthetic account when an `account`
parameter is supplied and accepts only the self-addressed form of `send`.

With `--phone DIR`, as Compose runs it, the simulator also stands in for the owner's phone and the
people writing to it. Each envelope appended to `DIR/inbox.jsonl` while it runs is delivered once as
a receive notification to whoever is subscribed, and waits for a subscriber if there is none. Every
call that could deliver something is appended to `DIR/outbox.jsonl` before it is checked, so
refused attempts are on record too. signal-cli also runs a request without an `id` and each member
of a batch. The simulator runs neither, and records both, as it does a line it cannot read. `phone.py` reads and writes these files for
[the demo](../demo.sh). None of this adds to the RPC surface.

## Contract checks

`uv run pytest tests/integration/test_signal_contract.py` runs against local
simulator processes even if `SIGNAL_CLI_SOCKET` is already set. After linking,
the owner can point that variable at a daemon socket with one linked account and run
`PYTHONPATH=. uv run python tests/integration/test_signal_contract.py --live`. The live check
reads the version and verifies contact and group response shapes without sending
messages, subscribing, or saving returned content. An empty list verifies the
list response type alone. Delivery of
real messages and notifications still requires the linked-device runbook.


## Gateway service

The gateway expects a dedicated signal-cli data directory with exactly one
linked account. Run the daemon without the account-selector flag so
`listAccounts` is available. The gateway confirms its sole account matches
`RELANCE_SIGNAL_OWNER_ACI` before receiving or sending. The daemon command
and socket mount are in [HUMAN_STEPS.md](HUMAN_STEPS.md).

Start the private HTTP service using the factory
`python -m relance.serve gateway relance.relay.gateway.app:from_env 127.0.0.1`.
The factory reads `RELANCE_SIGNAL_SOCKET` and three separate bearer tokens
from files named by `RELANCE_GATEWAY_INGEST_TOKEN_FILE`,
`RELANCE_GATEWAY_SELF_TOKEN_FILE`, and `RELANCE_GATEWAY_SEND_TOKEN_FILE`.
Use generated tokens of at least 32 characters. Set
`RELANCE_SIGNAL_NOTIFY_SELF=true` to request normal self notification.

The ingest token enables `GET /conversations` and `GET /events/ingest`. The
self token enables `GET /events/self`. Only the ingest stream starts a daemon
subscription. It forwards self messages to the separate in-memory stream.
Sources are classified by account and envelope identity. While no self consumer
is attached, or a slow one falls behind, the gateway keeps the newest 64 self
messages in memory. It logs each older one it drops, without its content, and
loses them all when it restarts. The send token enables
`POST /self-message` with a JSON object containing only `text`, and `POST /ping`,
which takes no input. The relay service holds the self and send tokens.
