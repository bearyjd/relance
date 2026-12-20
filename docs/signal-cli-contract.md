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
send also emits an in-memory echo for testing loop prevention. Use `--mode silent`
for a valid subscription with no events, `--mode unauthorized` for an RPC
authorization error, or `--mode link-loss` for an error notification followed by
EOF. Those scenarios model health signals rather than a specific Signal service
failure sequence. Linking and provisioning stay outside the simulator. Requests use named object
parameters. The simulator accepts only the synthetic account when an `account`
parameter is supplied and accepts only the self-addressed form of `send`.

## Contract checks

`uv run pytest tests/integration/test_signal_contract.py` runs against local
simulator processes even if `SIGNAL_CLI_SOCKET` is already set. After linking,
the owner can point that variable at the single-account daemon socket and run
`uv run python tests/integration/test_signal_contract.py --live`. The live check
reads the version and verifies contact and group response shapes without sending
messages, subscribing, or saving returned content. An empty list verifies the
list response type alone. Delivery of
real messages and notifications still requires the linked-device runbook.
