# Relance design

Status: **partly built.** This is the target design. [STATUS.md](STATUS.md) lists what does not exist yet, mainly extraction and drafts with a real model. Facts checked 2026-12-14 and 15. The brief is `BUILD_BRIEF.md`; where this document narrows it, see [Accepted readings of the brief](#accepted-readings-of-the-brief).

## Accepted readings of the brief

Taken literally, four statements in the brief cannot be met. The owner accepted these readings on 2026-12-15.

| # | Brief says | What is true | Accepted reading |
|---|---|---|---|
| R1 | Invariant 1: the relay only sends to your own account | signal-cli sends **delivery receipts** to senders, including senders in non-enabled conversations, with no flag to turn it off. It can also send protocol retry and sync requests. | Invariant 1 covers every send **Relance asks for**. signal-cli's own protocol traffic is outside it and documented. Read receipts stay off. |
| R2 | Invariant 2: non-allowlisted messages never touch disk | signal-cli writes each **encrypted** envelope to its `msg-cache` before acknowledging it, then deletes it. Envelopes from untrusted identities stay there. | Invariant 2 covers Relance (database, logs, LLM, files). signal-cli's ciphertext cache is a documented residual on its own volume. |
| R3 | Invariant 4: an LLM response can create or update Items and Knowledge candidates and nothing else (no sends) | `draft 12` and every digest put LLM-written text into a Note to Self message. | The model has no authority over **whether, when or to whom** anything is sent. Its text can appear inside a message the relay composes to you. |
| R4 | Invariant 6: purging a contact leaves nothing | Other people can mention that person by name in their own messages. No ID links those mentions to them. | Purge removes everything linked by ID or derived from their messages. Mentions by others remain until you purge that conversation; the purge screen lists name matches. |

## Verified facts that shape the design

| Fact | Consequence | Source |
|---|---|---|
| Latest signal-cli is v0.14.11 (2026-12-07), roughly monthly | Pin it. | [releases](https://github.com/AsamK/signal-cli/releases) |
| Releases older than 3 months may stop working; JVM builds need Java 25 | Dependabot updates the image pin; health check alerts on silence. | [README](https://github.com/AsamK/signal-cli#readme) |
| Up to 5 linked devices per primary | Relance takes one slot. | [wiki](https://github.com/AsamK/signal-cli/wiki/Linking-other-devices-(Provisioning)) |
| Linking: `startLink` returns a short-lived `sgnl://linkdevice` URI, `finishLink` waits for the phone | The runbook uses `signal-cli link` and a QR code made locally. | [JSON-RPC man page](https://github.com/AsamK/signal-cli/blob/master/man/signal-cli-jsonrpc.5.adoc) |
| No pre-link history transfer documented in signal-cli | Assume Relance starts empty. | not found in signal-cli docs |
| Linked device dropped after ~45 idle days; primary must connect every ~30 days | Keep the daemon running; alert on silence. | **Unverified**: secondary sources only, Signal's support page refused the fetch |
| Signal's stance on unofficial clients; ban reports | No statement or reports found. Risk is **unknown, not zero**. | not found |
| Messages to yourself are normally sync messages that do not notify; `--notify-self` sends a normal message instead. An iOS user reported no notification (2025-10) | See "Getting your attention". | [man page](https://github.com/AsamK/signal-cli/blob/master/man/signal-cli.1.adoc), [issue 1512](https://github.com/AsamK/signal-cli/issues/1512) |

## Components

One image, several entrypoints. Everything except `signal-cli`, `postgres`, `llm` and `ntfy` starts with `python -m relance.deploy` and its service name.

```mermaid
flowchart LR
  Phone[Signal phone] --- CLI[signal-cli]
  CLI <-->|unix socket| GW[relay.gateway]
  GW -->|everything except self chat| ING[ingest]
  GW -->|self chat only| RL[relay]
  RL -->|self-message, no recipient field| GW
  ING --> DB[(Postgres)]
  ING -->|read API + events| WK[worker: extract, crm, knowledge]
  WK --> LR[llm runner: claude / codex CLI]
  LR --> LLM[vendor]
  WK --> DB
  RL --> DB
  WEB[web] --> DB
  WEB --> ING
  GW --> NTFY[ntfy: fixed text]
  DB --> VT[vault: approved notes as Markdown]
```

| Process | Holds | Cannot |
|---|---|---|
| `signal-cli` | account keys | be reached over TCP |
| `gateway` (`relance/relay/gateway`) | the only mount of the signal-cli socket | persist anything; send to anyone but you |
| `ingest` | allowlist, messages, identity | send |
| `worker` | event collection, source redactions, scheduled transitions, retention; extraction in the simulator, or with a model on this computer | reach signal-cli, the gateway or a provider; hold the field key, except with extraction on; reach any model but the one on its own network |
| `llm` | the two subscription credentials, the vendor CLIs | reach Postgres, signal-cli or the body key |
| `vault` | the Markdown vault volume | reach the network beyond Postgres; read a note except to deliver it |
| `relay` | highlights, commands, scheduler | build a send with a recipient |
| `web` | UI | reach signal-cli |

Layout: `relance/{ingest,extraction,crm,knowledge,relay,web,db}`, `tools/{fake-signal,llm-runner}`, `tests/{unit,integration,invariants,smoke}`.

### Gateway (invariant 1, enforced by shape)

- It exposes `POST /self-message {text}`. There is **no recipient parameter anywhere**. It builds `send` with `noteToSelf: true` and nothing else addressable.
- JSON-RPC method allowlist: `subscribeReceive`, `unsubscribeReceive`, `send` (built internally), `listContacts`, `listGroups`, `listAccounts`, `version`, `sendSyncRequest` (your own devices), and nothing else. Everything else raises, `startLink` and `finishLink` included: you link with signal-cli itself.
- Separate bearer tokens for the ingest stream, the self stream and `/self-message`.
- `POST /ping` takes no input and uses the `/self-message` token. When the ping is enabled it publishes one fixed text to the owner's HTTPS ntfy topic, whose URL only the gateway holds.
- A second guard rejects any outbound params carrying `recipient`, `groupId` or `username`.

### Delivery guarantee

signal-cli acknowledges to Signal's server once it has cached an envelope, not once Relance has stored it. Delivery from signal-cli to Relance is therefore **at most once**. The gateway subscribes (`--receive-mode=manual`) only while ingest and Postgres are healthy and buffers nothing on disk. A crash can lose the messages in flight.

With an ntfy topic set, the gateway then publishes the fixed text `Relance: intake interrupted, check Signal`, so you know to glance at Signal. Three events count:

- **The gateway starts.** What the previous process held is gone. A first start and a planned one look the same to it, so they count too.
- **The ingest reader leaves the stream**: ingest stopped, or lost its database. Whatever it had not stored is gone, and only the gateway is still there to say so. An unexpected error in the stream counts the same.
- **signal-cli drops an open subscription while the link alert is held back.** Normally the link alert says so at once, and this one stays silent. But the link alert is sent once until the next message arrives, so after one for silence it would say nothing. Failed attempts to reconnect do not count when nothing was on its way: signal-cli is not reached, or it answers the request to receive with an error before any message. If the connection breaks before that answer, or the answer makes no sense, messages may have been on their way, so that does count.

A restart of the relay, worker or web service loses no incoming message on its way to ingest.

The gateway keeps nothing on disk, so it cannot remember an earlier alert. The clock bounds them instead: an alert waits for the next full hour (UTC), and only the gateway running at that moment sends it. However often anything restarts, there is at most one an hour. The cost is a delay of up to an hour, and no alert for an hour whose end finds the gateway down. It is sent beside the message stream and tried once, so a slow or failing ntfy server holds up nothing.

### Splitting consumers

The CRM and knowledge consumers read ingest only through `IngestReader` (HTTP: `GET /v1/events?after=<seq>`, `GET /v1/conversations/{id}/messages`). Events carry IDs, never text. Deletes and expiry are events too. A purge is not: see [Purge](#purge). Each module owns a Postgres schema with no foreign keys across schemas. Co-located, one worker makes **one** LLM pass for both outputs. Split across hosts, each host runs its own extractor for its own output, which costs two passes.

### Worker

`relance.worker` runs a short list of named jobs (`build_jobs`), each on its own schedule. A failing
job retries after 5 seconds, doubling up to 5 minutes unless the table says otherwise, and the others
carry on. Every job commits or
rolls back as a whole, so a restart resumes from the database.

| Job | Every | Runs when |
|---|---|---|
| `collect`: ingest events into the extraction queue, applying erasures and, with `RELANCE_CRM_ENABLED`, the [item rules](#item-rules) in the same transaction | 5 s | always |
| `advance_purges`: up to 20 committed steps of the [purges](#purge) that are due | 5 s, also after a failure | always |
| `wake_items`: snooze wake | 30 s | `RELANCE_CRM_ENABLED` |
| `age_out_items`: `fyi` ageing | 10 min | `RELANCE_CRM_ENABLED` |
| `expire_candidates`: candidate expiry and trimming of old rejected text | 10 min | `RELANCE_KNOWLEDGE_ENABLED` |
| `expire_bodies`: retention, below | 10 min | always |
| `prune_drafts`: text of drafts that were not sent and no longer may be | 30 s | always |
| `write_drafts`: the replies `draft N` asked for | 5 s | extraction on and `RELANCE_CRM_ENABLED` |
| `extract`: one segment of each conversation with waiting work | 10 s, at once while there is work | extraction on, and at least one consumer on |

Both settings accept `true` (the default) or `false`. Erasures reach items and knowledge even when
their consumer is off.

Extraction is off by default, and collected work then stays in `core.extraction_pending`. The overlay
`compose.extraction.yaml` sets `RELANCE_EXTRACTION=simulator`, which runs the rule-based `FakeLLM`
inside the worker. A live deployment with that setting refuses to start, and a worker without it
never loads the code that runs a model. No setting reaches an outside provider. The `extract` job
holds no lock while the model runs, so a provider that sends text elsewhere cannot be put behind it.

The overlay `compose.llm.yaml` sets `RELANCE_EXTRACTION=local`, the one setting a live deployment
accepts. The model server shares the worker's network, which is internal, and the worker calls it at a
fixed loopback address. The model only labels each new message. Code builds items, note candidates and
resolutions from the labels, the authors and the days the text names, and the usual checks follow.
Its "done" stays below the confidence that closes an item. `RELANCE_LOCAL_MODEL` names the model.

- **Failures.** Any failure puts the segment back with a delay of 1 minute, doubling to 30, and the
  other conversations carry on. If the window cannot be built, because a message is too long or the
  batch is too large, the lease is halved until it can. The message at fault is then deferred alone.
- **Full output.** One pass returns at most 10 items, 10 notes and 20 resolutions. If a list is full,
  something may be missing, so nothing is stored and the lease is halved. A single message that
  still fills a list is stored as it is, and the worker logs `extraction_output_at_limit`.
- **Consumers.** One pass serves both. A consumer that is off does not see that pass's messages
  again when it is turned back on. With both off, nothing is extracted and the work is kept. The
  same holds for a conversation without knowledge while the CRM is off.
- **Rights.** Only with extraction on does the worker's database role get the rights in
  `EXTRACTION_GRANTS`, and migrating without it revokes them. Only then does the worker mount the
  field key, which it needs to open the owner's corrections. Message text comes decrypted from ingest.

The worker's `/healthz`, reachable only on the internal
database network, reports whether dispatch is `disabled`, `simulated` or `local`, the pending count and each job's failures and last
success. Its status is `degraded` while a job is failing, or when a job has had no success for its
interval plus 5 minutes, which also covers one that hangs. Without the overlay the worker's database role cannot insert
candidates, nor items except through the voice note rule below, and the process holds only its database password and the
ingest read token. It can never insert notes.

### Item rules

Two rules work on items without a model, on a live account too. They need `RELANCE_CRM_ENABLED` and an
enabled conversation. The worker calls `crm.raise_voice_note` and `crm.flag_done_reactions` with IDs only, and
these database functions decide from the stored rows. It gets no right to read reactions or names.

- **Voice note.** One from someone else in a direct chat raises one `fyi` item, "Voice note from" and the
  contact's name at that time. Like any `fyi` it is in no highlight and ages out after 7 days. A message that an item already
  cites raises nothing, so collecting its event again adds nothing. If the voice note is deleted first, there is
  no item; if later, the item loses its text. Model prompts leave these items out, because the sender chose the name.
- **Reaction.** Your own 👍 in any skin tone, ✅ or ✔️ on a message that an open or snoozed `ask` cites sets
  "maybe done", in groups too. Other kinds of item, other emoji and other people's reactions do nothing. If you reacted before
  the item existed, the reaction counts when extraction creates it or adds that message to it. It does not count if it is older than an
  edit of the message, or than your last "still open", undo or reopen. One reaction counts at most once per item.
- **Removing the reaction** leaves a mark that is already set, as the mark may rest on more than the reaction. You clear
  it with Still open. A reaction removed before the worker has collected it, or before the item exists, counts for nothing.

What happened while the CRM was off is not made up for, except that a reaction still in place counts when extraction
creates its item or adds its message to one.

### Observability

`relance.serve` installs one log formatter before any application code runs. A line holds a known
event name, checked values (job name, row ID, delay), and for an exception its class and the deepest
Relance source line. It never formats a record's message or arguments, so a library or an exception
cannot put a body, name or number in the log. PostgreSQL is set to leave rows and statements out of
its own log.

`/metrics` gives counts and states in the Prometheus text format, with labels only from closed sets
(job, state, task). Ingest, the gateway, the worker, the relay and the vault serve it on their
internal networks; the web service, the only published port, does not. A failed segment is a
conversation with queued messages for which a provider attempt has failed. Settings lists queued and
failed segments of enabled conversations; the web role reads only the conversation and attempt count
of that queue. It also says when the [daily limit](#daily-limit-on-model-calls) holds them up.

### Audit log

`core.audit_log` records sign-ins and failed ones, enabling and disabling a conversation, its
knowledge setting, export imports, contact merges and their undo, the VIP setting, each purge
request, and each relay command that ran, by verb. Settings links to it. An entry is written in the transaction of its
action, so neither exists without the other. A refused or failed command leaves none;
`relay.commands` still records that it arrived.

An entry holds an action from a fixed list, a conversation or contact ID, and the counts (below ten
million) or flags that belong to that action. Table constraints name each of these and refuse anything
else, so a new count needs a migration. Entries outlive a purge. No service role can write, change or
remove a row directly. The web role adds one through `core.append_audit`, a [purge](#purge) request
adds its own inside `core.web_request_purge`, and the relay can only call
`core.relay_audit_command`, which takes a verb. Every database function searches
`pg_temp` last, so a role cannot plant a temporary type or table that a function would then use with
the owner's rights. A test checks this for each function, so a later migration must set it too.

Anyone who reaches the login page can cause a failed sign-in. So at most 20 a day are recorded for
browsers that signed in before and 20 for all others, and `core.append_audit` keeps only the newest
1,000. It removes nothing else. The database allows a failure no other detail than that flag, so a
compromised web process can push out at most 40 old failures a day. An attempt refused by the login
limit is not checked, and not recorded.

[Backups](#backups) hold the log. A restore brings back the entries up to the backup and numbers new ones
after them. Later entries are lost, and the conversations that a restore disables get none.

### Containers

Every Compose service runs as a non-root user on a read-only root, with all capabilities dropped,
`no-new-privileges`, memory, CPU and process limits and a digest-pinned image or base image.
`tests/unit/test_compose_hardening.py` checks every compose file (the signal, bridge, extraction,
labelling and backup overlays laid over `compose.yaml`, any other file on its own) and holds the only exceptions, each
with its exact mount source and its reason. What stays writable or privileged:

| Service | Kept | Why |
|---|---|---|
| `postgres` | writes its data volume, and `/run/postgresql` and `/tmp` in memory | it is the database, and it creates its socket there. It runs as the image's `postgres` user (70), so it needs no root and no capability |
| `initialize` | root with `CHOWN`, `DAC_OVERRIDE`, `FOWNER`; writes the secret, socket and vault volumes | new volumes belong to root. It hands them to the application user and reads the secrets again on a later start. It has no network |
| `migrate` | root with the same three; writes the field key volume | it creates the field key in a root-owned volume and reads the 0400 database passwords. It reaches only the database network |
| `vault`, `fake-signal` | write the vault volume and the simulator socket volume | that is their output |
| `gateway`, `web`, and `ingest` with the bridge | a network that is not internal | the ntfy ping, the published UI port (loopback only, the only published port), the owner's homeserver |
| overlays | host paths: the live signal-cli socket, the Matrix token, `data` (writable, for the eval set in `data/eval`) and, beside it, the labelling overlay's own file, read only, so that the app can refuse a `data` that is a link, the backup directory (writable for `backup` only) | they live outside Compose |

## Q1. Signal access

**Recommendation:** signal-cli linked device, JSON-RPC over a unix socket, pinned version, run with `--ignore-attachments --ignore-stories --ignore-avatars --ignore-stickers --receive-mode=manual`.
**Trade-off:** it is an unofficial client. It sees **all** your traffic (filtering happens in Relance), its volume is enough to impersonate you, and it breaks if not updated. No supported alternative reads your personal messages.

`docs/signal-cli-contract.md` (P1) records the shapes. Already confirmed against v0.14.11 source:

| Envelope part | Fields used |
|---|---|
| envelope | `sourceUuid`, `sourceNumber`, `sourceName`, `sourceDevice`, `timestamp` |
| `dataMessage` | `timestamp`, `message`, `expiresInSeconds`, `viewOnce`, `quote`, `reaction`, `remoteDelete`, `adminDelete`, `mentions`, `attachments`, `sticker`, `contacts`, `groupInfo`, `pollCreate` |
| `editMessage` | `targetSentTimestamp`, `dataMessage` |
| `syncMessage.sentMessage` | `destinationUuid`, `destinationNumber`, `editMessage`, plus the `dataMessage` fields flattened |
| `reaction` | `emoji`, `targetAuthorUuid`, `targetSentTimestamp`, `isRemove` |
| `remoteDelete` | `targetTimestamp` |
| `quote` | `id`, `authorUuid`, `text` |
| `groupInfo` | `groupId`, `groupName`, `type` |
| attachment | `contentType`, `filename`, `size`, `caption`, `isVoiceNote` |

## Q2. Message types

A message is identified by (conversation, author, sent timestamp).

| Type | Handling |
|---|---|
| Text | Stored encrypted. |
| Sent by you from phone or desktop | Arrives as `syncMessage.sentMessage`; stored `from_me` if the conversation is enabled. Drives resolution. |
| Note to Self | Control channel only. Never stored as a message, never extracted. `note <text>` is the one way content enters. |
| Quote | Store **only** the target's author and timestamp. `quote.text` is discarded: a private reply can quote a group you never enabled. If the target was erased or never stored, only `messages.quote_lost` records that the reply quoted something. |
| Link previews, contact cards | Discarded. A contact card is stored as `[contact card]`. |
| Attachments | Never downloaded. Type, size and encrypted filename kept; the caption is the body. |
| Voice notes | Stored as `[voice note]`. A rule (no LLM) raises a low-priority `fyi` "Voice note from X" in direct chats: see [Item rules](#item-rules). Transcription is out of scope, so asks inside voice notes are missed. |
| Reactions | Stored. Your 👍 or ✅ on an ask's source sets "maybe done"; it never closes by itself. See [Item rules](#item-rules). |
| Edits | Body replaced, no history kept, segment re-extracted, derived items updated when the new proposal names them. A message is named by its own timestamp or that of any edit: see [Edit times](#edit-times). |
| Remote and admin deletes | Body erased, derived summaries and knowledge text redacted, sinks retracted. A tombstone handles a delete arriving first. |
| Disappearing | **Kept after the timer** (owner's choice) and treated like any other message: normal retention, extraction and knowledge. The timer length is recorded and shown as a badge. |
| View-once | Dropped. |
| Groups | Enabled per group. Every member's messages in it are stored. An item surfaces only if aimed at you (mention, quote of you, or the model says so with confidence ≥ 0.7). Membership changes are ignored. |
| Stories | Not received. |
| Calls | Ignored: a linked device cannot tell reliably whether a call was answered. |
| Stickers, polls | `[sticker]`; poll question and options as text. |
| Typing, receipts, payments | Ignored. |

#### Edit times

A second edit names the first edit's timestamp, not the message's, and a delete, reaction or quote can name
either. `ingest.edit_timestamps` keeps one row per edit: conversation, author, its time and the time it named.
No text. Ingest follows these rows back to the message, and stores a quote under the message's own time.
A tombstone is checked against that time and every edit's, so a delete naming an edit that has not arrived
is applied when the edit does. The time of an edit is kept when its body is refused or has expired. A
disabled conversation keeps it only for a message already stored, and never its body. The rows stay while
the message can still be deleted, so retention leaves them; a purge removes them. The upgrade recovers the
one edit already applied to each message from `edited_at`.

An edit that arrives before the edit or message it names is not applied to the body. A message whose edit
Relance never received cannot be reached through that edit's time.

**Not propagated:** "delete for me" on your phone, and disappearing timers. Only delete-for-everyone, retention and purge erase data. A sender who set a timer will expect their message to be gone; Relance keeps it up to the retention period, and derived items and notes longer.

**Enabling a conversation** without having stored anything from it: Settings lists contacts and groups live from `listContacts`/`listGroups` through the gateway. Names of non-enabled conversations are shown and never saved. A WhatsApp conversation is created there by name instead, because an export has no identifier.

## Q3. Extraction quality

Details, prompt, schema and metrics are in `EVAL.md`.

- **When:** a conversation idle for 10 minutes, or 30 new messages. The wait is 2 minutes if a waiting message is from a VIP or its text sounds urgent or names a deadline in one of a few forms, such as "by Friday", "this Friday", "by next week", "by Oct 5" or "by 5pm".
  Fixed English phrases decide that (`URGENT` in `relance/extraction/schedule.py`), never a model, and
  nothing about the text is stored or logged. The VIP mark is read at each check, so changing it
  affects work that is already waiting. The worker cannot read contacts: `crm.vip_waiting` answers yes or no
  for messages that wait in an enabled conversation. If the waiting text cannot be read, the normal wait applies.
  A conversation gets the short wait at most once in 10 minutes, so a stream of urgent
  messages is still batched. The worker keeps that in memory, and a restart forgets it.
  The durable cursor advances only with its pending-work and redaction transaction. Its input is the
  ingest feed, where a transaction lock serializes sequence assignment through commit. The initial
  cursor replays all visible events since zero. A restored deployment must preserve the matching
  complete ingest event history or rebuild derived state before enabling consumers.
  Work keeps one row per distinct pending message. Repeated edits update its activity time and can
  reset retry eligibility. Quote retractions preserve provider backoff and leave the conversation's
  idle timestamp unchanged. Quote-only work becomes eligible when its retry timestamp is reached.
  Disabling a conversation hides extraction work from the feed. A previously committed edit can
  still produce a body-free correction invalidation while the conversation is disabled.
  Re-enabling resumes
  from the current cursor and does not replay history skipped while disabled. A remote erasure removes
  pending work without leaving a second message or conversation identifier in the queue. Ingest's
  existing event order and tombstones prevent later edits of a remotely erased message.
  A [purge](#purge) clears the pending work and derived rows of what it removes.
  Leases carry only message identifiers and sequence numbers, scoped to the current allowlist
  row version in PostgreSQL. A disabled or re-enabled conversation cannot defer an earlier
  lease. Claimed source sequences describe the consumed feed. Any future dispatch decision must
  verify current ingest authorization and revisions independently of that watermark. A source change invalidates the
  entire batch lease. Releases and transient-failure retries leave the pending work intact.
  `ProposalWriter` is the only acknowledgement path. One transaction locks the cursor and then the
  conversation, checks the lease, the consent generation, every source revision and that prompted items are still open, writes the
  derivatives and removes the leased work. Any failure keeps the work and writes nothing.
- **Window:** the new messages, up to 20 earlier ones from the last 72 h, and that conversation's open items.
  Ingest reads the enabled policy and bounded records in one PostgreSQL snapshot. Quotes use unique
  earlier targets present in the same window. Local aliases and raw evidence versions stay scoped to that window.
  Deploy the ingest window route before consumers. An older server's route-level 404 is a read failure.
- **Persistence boundary:** the window only prepares a request. The writer binds results to the
  source versions and enabled policy while it holds the conversation row that ingest mutations and
  erasures lock. A second HTTP read followed by an independent write could still race a source change.
  Model dispatch needs the same explicit ordering against allowlist changes and source deletion. A prepared
  snapshot is never an authorization to dispatch.
- **Size limits:** serialized requests drop optional context before failing oversized new batches.
  The worker halves a fresh batch that hits this limit and defers a single message that is too long.
  The model never receives a body cut at that limit.
- **Output:** items, knowledge candidates and resolution proposals, validated against a strict schema.
- **Source deletion:** model citations are for display and evidence validation. Privacy dependencies
  use every trusted message shown in a request, even when the model omits it from the citations.
  Add those dependencies in the same transaction as the derivative. Preserve them when adding
  evidence to a derivative. The redaction consumer checks both relations and clears the scoped
  derivative when any linked source is erased. An open item's summary in the prompt brings that
  item's own sources and dependencies with it.
- **Code checks, not prompt trust:** every source ID must be in the window and at least one must be new; item refs must be ones supplied; knowledge is dropped if the conversation has it off; at most 10 items per pass.
- **Auto-close** needs confidence ≥ 0.8 **and** evidence written by the right party: whoever owes it (you, or them for `waiting_on_them`). A withdrawal never closes an item, not even your own of something you asked for: from whoever made the request, it sets "maybe done". You confirm that with Done or clear it with Still open. A stranger's message cannot close your own obligations by claiming they are done. Every cited message must also be no older than the latest send or edit of the item's sources and newer than the last time you reopened the item or kept it open. If only some are, it sets "maybe done". If it quotes a message, that must be a source of this item and of no other open item the evidence could settle; a quote of anything else points elsewhere, including one whose target was erased or never stored. If any cited message has no quote, no other item that was open when the evidence was sent may fit, even if you closed it since, and no message sent before that one may still be waiting for its own extraction. The model only suggests who the counterparty is, so stored authorship must back it: in a group, none of the messages the summary came from (`crm.item_sources.origin`) may come from a third person. Weaker evidence from the right party only sets "maybe done".
- **Dedupe:** merge into an open item of the same kind and person when the model proposes `same_as`, or when sources overlap and the text matches. Overlap with different text is kept as a separate item, because one message can hold several requests. The exception is a dismissed item: it blocks any proposal of its kind and person that cites only its messages, whatever the wording and even after an edit. It also blocks one that repeats its text and cites any of its messages, and so does an item you marked done. An item the pipeline closed does not, because the repeat may mean that closing it was wrong. A request added by editing a dismissed message is therefore not shown. Evidence an earlier pass already covered, with its text unchanged, adds nothing, so closed and dismissed items are not recreated from the same sources. `crm.item_extracted_sources` records which messages were new input to the passes behind an item, including the pass that settled it. A message that was only context there still gets its own pass. Citing a different covered message with the same text is also a re-run.
- **Edits:** a proposal replaces an item's text only when it cites an edited message the text came from and names the item with `same_as` or repeats its text. An edit changes only its author's words: if the other side wrote an unchanged message behind the text, the proposal must cite it too, and the owner's unchanged words always keep a commitment's text. In a group, neither the old nor the new text may rest on a third person's message. A message that was only merged into the item later cannot replace its text. Any other proposal becomes a separate item and the old one stays open, because an edit can add a request.
- **Rebuilding after an erased quote:** erasure removes the item's text, so a new proposal is matched by kind and person among the redacted items from that evidence, or against all of them if none fits. If all those were closed, it adds nothing. If one was still open, it is stored again, which can also bring back a closed sibling of the same kind and person.
- **Knowledge re-runs:** `knowledge.candidate_extracted_sources` is the counterpart for candidates. Evidence an earlier pass took as new input, with its text unchanged, adds no candidate, whatever its wording or kind and whatever the owner decided. A rejection also covers any later proposal of its kind that cites only the same unchanged messages. An edited message is new evidence. After an erased quote, a candidate returns unless the matching ones were rejected or expired.
- **Score** (web "Today" order): `40*urgency + 30*vip + 20*min(age_days/14, 1) + 10*confidence`, urgency being 1.0 overdue, 0.8 today, 0.5 within 3 days, 0.2 later, 0 none. Equal scores show the oldest first. The score changes with the time, so the web works it out each time Today is read and writes nothing; the column `crm.items.score` is unused. The digest follows the brief instead: oldest first, plus everything due today.

**Trade-off:** CI uses `FakeLLM`, so CI numbers prove the pipeline, not the model. Model quality is only known once you label real segments and run the eval locally.

## Q4. Correction loop

Done, Not-a-task and Wrong record encrypted feedback when reviewable sources are available.
Each example keeps a bounded input excerpt, the model's item classification, and the owner's decision.
A source longer than the excerpt budget is omitted, so clipping never exposes part of an identifier.
The feedback captures the full set of privacy dependencies and their source revisions. An edit or
erasure invalidates the saved example, even when it affected an uncited input. Retention is narrower: an
example goes when a message its item cites expires, but not when one that was only behind the prompt does.
That one stays recorded, so a later delete-for-everyone still removes the example. An example is used only
while its item shows the same owner decision, so undoing it takes the example out of later prompts. Extraction adds up to 6 examples, all from the **same conversation**. They do not follow a contact into another chat: real text never crosses into another conversation's prompt. Everything extracted with an example in the prompt depends on that example's sources, so erasing one redacts it, and a changed one makes the pass start again. Examples die with their source messages.
**Trade-off:** slower learning than a global pool, in exchange for no cross-conversation leakage.

## Q5. Identity

- Signal ACI (UUID) is the primary key; phone numbers are optional and many senders will have none.
- Same ACI with a new number: update. Same number on a new ACI: **never** auto-merge (numbers get recycled).
- WhatsApp exports give only display names or numbers. Merges are suggested, never automatic.
- A merge is suggested when a WhatsApp-only contact and a Signal contact visible in enabled chats have the same name, ignoring case, spacing, compatibility forms and invisible characters. Names are chosen by senders, so the page shows where and how often each wrote, gives each a reference and first-seen time the sender cannot choose, spells out hidden characters, and flags a name two Signal contacts use with their order of first appearance. Merged rows carry the same marks and the merge time. The owner confirms each pair; the WhatsApp contact moves into the Signal one, and undo moves it back. Dismissals are stored as identity pairs. Phone numbers and look-alike letters are not matched.
- Items and candidates point at an **identity**, not a contact. Merge and undo move one pointer; `merge_log` records it.

**Trade-off:** you will merge some people by hand. A wrong automatic merge would put one person's notes on another's page.

## Q6. Threat model

See `THREAT_MODEL.md`.

## Q7. WhatsApp

| Route | Effort | Ban risk | Live | Notes |
|---|---|---|---|---|
| (a) Export import | low | none | no | Manual, per chat. No message IDs, so dedupe is heuristic. |
| (b) mautrix-whatsapp into Matrix | high: homeserver + appservice | real | yes | [Built on whatsmeow](https://github.com/mautrix/whatsapp). Phone offline > 2 weeks disconnects it ([docs](https://docs.mau.fi/bridges/go/whatsapp/authentication.html)). |
| (c) own whatsmeow/Baileys client | medium, more code to own | real | yes | The library includes send; "read-only" would rest on our code alone. |

WhatsApp says an account [may be temporarily or permanently banned](https://faq.whatsapp.com/general/download-and-installation/about-linked-devices) for linking an unofficial app, and its [terms](https://www.whatsapp.com/legal/terms-of-service) forbid automated or unauthorised collection. (b) and (c) both carry that risk.

**Recommendation:** (a) first; (b) behind a flag, off; not (c). Our adapter only reads Matrix events, as a user whose room power level cannot send. The bridge itself can still send if another Matrix client posts in the room, and it emits receipts, so the homeserver must be private and yours.

**Bridge adapter (untested against the live service).** Off by default: `compose.bridge.yaml` turns
it on inside `ingest`, which then gets a network out to your homeserver. It is tested only against an
in-process simulator.

- **Reads only.** `GET` on `/sync`, on a room's `/messages` and on a member's state, and nothing else.
  A request hook refuses any other method or path before it leaves. No join, read receipt or typing
  notice is sent, and `/sync` asks to stay offline.
- **Allowlist.** You enable a room by its room ID in Settings. `/sync` returns every room the account
  has joined; content of rooms you did not configure is dropped in memory, never stored or logged.
  Only messages dated after the room was enabled are stored. A disabled room still takes deletions.
- **Edits and redactions.** `ingest.bridge_events` maps event IDs to messages. An edit replaces the
  body if its sender wrote the original. A redaction erases the message like a Signal remote delete;
  redacting an edit erases the whole message. Quoted text in replies is dropped.
- **Disappearing timers.** The bridge enforces a timer by having its bot redact the event with the
  reason "Message disappeared". That redaction is ignored, so the message is kept; the same reason
  from any other sender erases. This relies on mautrix source, not on a live bridge. "Delete for me"
  reaches Matrix as an ordinary redaction, so for bridged rooms it may erase too.
- **Gaps.** A room that was too busy for one `/sync` is paged back to the last position. Messages
  are kept from the newest 10,000 events; beyond that they are lost and a warning is logged, but
  redactions are still read back to the last position.
- **Short transactions.** Events are written 50 to a transaction, so a long catch-up does not hold up
  Signal ingest, and disabling the room stops it between two batches.
- **Not read:** encrypted rooms, reactions, polls, membership changes. A bridge user is one identity
  across rooms. Its ID holds a phone number, so only an HMAC of it under a key derived from the field
  key is stored. The name the bridge gives it is stored as the contact name, and may be a number.
- **A bridged room takes no export import,** which would store everything twice.

**Import.** You create a WhatsApp conversation in Settings, which enables it, and upload an export
into it. The upload stays in the web process's memory, for at most 10 minutes, while you confirm the
date order and say which participant is you. The import holds the conversation row, checks that it is
enabled, and writes bodies encrypted with one `message.created` event each. Signal conversations and
disabled ones refuse. The web role has no write access to messages: two database functions do it.

- **Dedupe:** by participant, written time and text, counting copies. A renamed participant, an edited
  message, or a phone that changed time zone or platform no longer matches, and is added again.
- **Times** are stored as written, read as UTC. An export names no time zone.
- **Deletes:** where a later export shows "This message was deleted", stored messages from that
  participant and time that it no longer shows are erased, with a `message.erased` event. The erased
  row stays. Where there are more erased rows than such lines, no unknown line from that participant
  and time is stored, so an older export cannot bring the text back. An export does not say which
  message was deleted, so an edited message, or one missing from an older export, can be lost too if
  it shares its written time with a deleted one. Expired messages have no text to compare: they count as
  deleted when the export has such a line and fewer unknown lines than there are expired messages.
  An edited or new line of the same time can hide such a deletion.
- **Answers:** the same file with a different date order or participant is refused. It would add
  nothing, but the new answers would mislead later imports.
- **Media** is stored as `[attachment]` or its caption. File names are dropped.
- **Identity:** a name belongs to one conversation. The same name in two chats is two contacts.

**Unverified:** the export text format. The FAQ page could not be fetched, so P4 fixtures come from known iOS and Android variants and must be checked against one of your exports.

## Data protection

- Message bodies, attachment filenames and correction examples: AES-256-GCM in the application, key from a podman secret. I chose this over pgcrypto so the key never appears in SQL or Postgres logs.
- Summaries, notes and names: plaintext, protected by disk encryption, so they can be indexed.
- **Search:** Postgres full-text over summaries, saved notes and pending knowledge candidates. A
  candidate is found only while the review page would show its text: pending, changed within 30
  days, in an enabled conversation with knowledge consent, and with no source deleted or edited (retention alone hides nothing). Each
  kind of result is capped at 50, without further pages. The owner browser rechecks source erasure and
  renders the selected records while holding their conversation locks. Message search scans up to 20,000
  messages in one enabled conversation, with current consent checked before each batch is decrypted.
  The browser admits two simultaneous searches per worker. A scan skips encrypted bodies over 256
  KiB and indicates the limit in the results. Candidate-origin notes require recorded source links.
  No embeddings in v1.
- **Retention:** bodies 90 days (`RELANCE_RETENTION_DAYS`), or `retention_days` of the conversation where
  that is set; items and notes until purged. The age counts from when Relance stored the message, not from
  the sent time, which the sender chooses: imported history is kept for the whole period after the import.
  The worker erases bodies in batches, in disabled conversations too, along with attachment names, reactions,
  queued extraction work and the correction examples that quote them. The row stays, so a second delivery, a
  late edit or a new import cannot bring the text back. It publishes `message.expired`, which redacts nothing.
  A delete-for-everyone that arrives after a body expired is still applied to the items and notes.

### Purge

The owner opens `/purge/contact/<id>` or `/purge/conversation/<id>` from Contacts or Settings.
`/purge/contact` lists the name of everyone who can be purged, including people who only reacted and people
whose conversations are all disabled. The page of a purge shows what goes, lists messages elsewhere that match the name (reading R4), and needs a confirmation of
exactly the scope it showed. A scope that changed meanwhile is refused.

The name search uses each part of the person's names and of the titles of their one-to-one
conversations, and the page lists the parts it searched for and those it skipped. Counts and lists that
take too long are replaced by a note, so a large history never blocks the purge.

- **A contact** includes the contacts merged into it. Its one-to-one conversations go whole, with your
  own messages, unless someone else wrote there too. In groups only its messages and reactions go. A
  WhatsApp chat is its one-to-one conversation if it wrote or reacted there: a bridged room's ID names
  nobody, so one in which only you wrote is not linked to anyone, and the page says so.
- **A conversation** goes whole, with the people who appear nowhere else. Someone you have a one-to-one
  Signal chat with appears there, even if only you wrote in it. When a reaction is lost to a
  delete, to retention or to the purge of the contact it answered, `ingest.former_reactors` keeps the IDs
  of the conversation and of the person who had reacted, so that they still count as someone of that
  conversation. Both IDs go with either of the two. The page names the contacts that go by these rules.
- **Derived rows** go with any message that was used to make them, even as context: items, candidates,
  their notes, events and corrections. This is the rule remote erasure follows. Other people's replies
  stay and lose the reference to the message they quoted; `quote_lost` still says that they quoted one.
  A suggested reply that waits to be sent goes with its item.

`core.web_request_purge` records the purge, adds the ID and the counts of contacts and conversations to the
[audit log](#audit-log), and detaches its target in one commit, after waiting for writers under way. From then on the same person or conversation is new to ingest and cannot join the rows
being purged. The request gives up after 4 seconds in all, and a step does too, because Signal ingest
waits 5 seconds for a conversation and then loses the message. The worker's `advance_purges` job calls `core.advance_purge`, which commits up to 100 messages at a
time with everything derived from them, and picks its rows by what is left. An interrupted purge therefore
resumes at the next run. A purge whose step fails waits 5 seconds, then longer each time up to 5 minutes,
while the others go on, and Settings says so. Each step also invalidates a page of events the collector has already read.
When the database is clean the purge forgets its IDs. Its row goes once the vault has removed every file.
Neither role can delete a message itself: both only execute these functions.

The bridge reads events again when one room's read fails, so a purged message could come back that way.
For events linked since the bridge last saved its position, the step therefore keeps the row in
`ingest.bridge_events`: the conversation, the random event ID and the mark `purged`. The bridge skips
them, and the worker deletes them once the position has moved on. After a complete read nothing is kept.
A message the bridge had not stored before the purge is a new one, like a Signal message still on its way.

`tests/integration/test_purge_db.py` reads tables and columns from the catalogue. A new column that is
neither seeded with a canary nor excused by name fails it, and so does a canary that outlives a purge. The
audit log may keep the IDs of purged conversations and contacts, and the test checks that it keeps nothing else.

### Backups

`compose.backup.yaml` adds two one-shot commands, `backup` and `recovery`. Steps: [HUMAN_STEPS.md](HUMAN_STEPS.md#backups).

- **Content.** One age file with the rows of every table at one moment and the position of every sequence. It
  leaves out sign-ins and unlogged tables, which hold unsent drafts. It holds no schema and no SQL: anyone with
  the public key can write a file that decrypts, so a restore builds the schema from the migrations and only
  loads rows into it. The tables and columns in the file must be exactly those of its revision.
- **Keys.** The `backup` service has the public age key and a database role that can only read. It cannot open
  a body or an earlier backup. The field key is never in the file, which holds only the digest that binds the
  database to it. The age identity reaches `recovery` on standard input and is not stored.
- **Rotation.** A file gets its final name once it is complete and synced. The name holds the time, the start of
  the database's ID and the start of the file's own digest. After a successful backup, files of the same database
  that are older than 14 days go, but only if they are also older than the newest one that still matches its digest.
  The ID is random and made when the database is first provisioned. The field key would not do: its volume outlives a
  lost database, and the empty one started after it would rotate away the only useful backups. A restore keeps the ID.
- **Restore.** Everything happens in one transaction under the migration lock, so a wrong key, a damaged file or a
  database in use changes nothing. An older backup is then upgraded.
- **Isolation.** Deletions made after the backup are not known to it. A restored database therefore carries
  a mark in its deployment binding, and every conversation is disabled. Ingest, the relay, the vault and
  backups refuse the mark at start; web and the worker accept it, so that the owner can repeat purges.
  Only `recovery release --deletions-reapplied` removes it.
- **Vault.** The vault volume can be newer than the restored database, which then has no row that a purge could
  use to find those files. The restore therefore queues a `sweep` delivery: the vault removes every note file
  whose ID is not one of the database's live notes. Like a removal without a note, it holds every purge open until
  it has succeeded.

## People

`/`, the page after signing in, is three lanes of cards: **Overdue**, **This week** and **Later**.
A card shows initials, the name, one line from the profile, whether it is **Your reply** or **Reach
out**, the circle and how late. A reply owed for more than 7 days, or a due date gone by, is
overdue; a newer wait (after 20 hours) or a date within 7 days is this week. A wait older than 30
days is only counted if the person has no tier, circle or VIP mark and it was never put off with
Later. "Show more" ends with a link to People sorted with replies owed first. In each lane the circles take turns, each in
the order of tier and lateness, so that one cannot crowd out another. Four cards show, with 30 more
behind "Show more". The old list of conversations is at `/conversations`.

`/contacts` lists the people with a message in an enabled conversation or a filled profile, 50 a
page, searched by name, company or tag, filtered and sorted. `/contacts/reach-out` lists who is due.
`/contacts/{contact}` shows one person. No model is involved.

- **Profile.** `crm.contact_profiles` holds only what the owner types: a circle (personal, work or
  network, one tap on the person's page), how they could help and how the owner could help, a tier
  (1 Key, 2 Important, 3 Casual), company, role, how they met, tags, notes, "reach out every N days" and a next date. The
  web role reads it and writes it through `crm.web_save_profile`. It is never logged, not in the
  audit log, and no model reads it. It is stored like notes, not encrypted by the field key, and
  [backups](#backups) hold it.
- **Facts** come from direct chats only: the last message each way, messages in 90 days, and who
  wrote first after a quiet day in the past year. Messages deleted for everyone do not count. The
  page shows the last five, read as the conversation page reads them.
  `ingest.web_person_chats` finds a direct Signal chat even if only the owner has written in it,
  provided the person is known from somewhere. Someone who has never written anything Relance
  stored is not listed.
- **Due.** The next date; else the latest message either way plus N days, or today if there is
  none. N is the profile's number, else 30 days for Key, 90 for Important and 180 for Casual, on
  the pages and in the lists alike. A next date is spent once the owner has written on or after it. Days are those of
  `RELANCE_TIMEZONE`.
- **Merges.** A profile stays with its contact record and is never copied or moved. A merged
  contact shows its own profile, or, if it has none, that of the latest contact merged into it,
  and lists any other below. Saving writes to the contact that remains. Undo therefore gives each
  record back its own profile; what was saved while merged stays with the one that remained.
- **Disabled conversations** contribute nothing. A person with a filled profile stays listed.
- **Purge** of a contact deletes the profile when it is requested. Someone who goes with a purged
  conversation loses theirs with the contact record.

### On a person's page

- **Open in Signal** is a `https://signal.me/#p/+number` link, shown only if Signal gave their
  number and they have an enabled direct chat. It opens the chat; nothing is sent.
- **We talked**, or `talked N`, records a call or a meeting: the cadence starts again, a put-off
  ends, and what the owner had seen no longer waits. That is their latest message on the page the
  button was pressed on, or what was sent when the command was written. A newer one still waits.
- **Later** puts them off for 7 days: nothing is due before then, and what the page showed sits in
  the Later lane, then returns to Overdue. A newer message brings them back at once. It also removes
  their reconnect card.

### Weekly reconnect

One person a week, at the top of the home page and in Monday's digest and the `people` command:
someone with no tier, number of days or date, at least 10 direct messages of which 3 or more are
the owner's, none for 90 days and none of theirs unanswered. The pick is stored in `crm.reconnects` by the week's Monday, so it is the same all week, and
is not repeated for 26 weeks. "Not this week", or `skip N`, hides it without picking another. `skip N` for this week's or last
week's pick never marks a message answered; if they have written since, the reply asks for a
second `skip N`.

### Follow-ups

The daily digest and the `people` command list two things, five people each, then "and N more".

- **Waiting on you:** the latest direct message is theirs, and you have neither written nor
  reacted since (or to it). The wait runs from their first such message, and counts after 20 hours.
  Highest tier first, then the newest wait. An untiered wait older than 30 days gets no line, only
  "and N older".
- **Reach out:** everyone due, as above, except those with an unanswered message. Highest tier
  first, then longest overdue.

Contacts you `ignore` are in neither, nor is anyone without an enabled direct chat. If the lists cannot
be read, the digest goes out without them and the relay logs `follow_ups_failed`. Each line has a number, the name, the tier and how long, and a
link `/p/N` to the person if `RELANCE_WEB_ORIGIN` is not a loopback address. The number belongs to
the person and never changes, so it does not matter which list you read it from.

- `skip N`, or `later N`: for someone waiting, their messages need no reply, up to what had been
  sent when you wrote the command, and a newer message puts them back. For someone due, reaching
  out is put off by their N days (30 if only a date made them due), on the pages too. Saving another
  tier, number of days or date ends the put-off. A skip or put-off of a contact merged into another
  still counts until the merge is undone.
- `key N`, `important N`, `casual N`: set the tier, as saving the profile page would.

`crm.follow_ups` holds the number, the put-off and the last talk. `crm.answered` holds, for each
identity, up to which message no reply is needed or a reply is put off, so a merge never lets one
record's skip, talk or Later cover the other's messages, and its undo gives each its own back. A
message counts from the earlier of its sender's time and when it was stored, so a clock running
ahead neither hides later messages nor stops a skip. The relay reads the lists through
`crm.follow_people()`, which returns names, tiers and dates and no message text. A purge deletes
the row.

## LLM providers and redaction

**Owner's choice:** the Claude and ChatGPT (Codex) subscriptions already paid for, no API keys. `LLMProvider` has `claude_cli`, `codex_cli`, `ollama`, `openai_compatible` and `fake`. The default is `claude_cli`, with `codex_cli` as fallback when Claude is at its limit or failing. **With the fallback on, message text reaches both vendors.**

| | Claude | Codex |
|---|---|---|
| Call | unmodified `claude -p`, `--model claude-opus-5-5` (configurable) | unmodified `codex exec`, CLI default model (configurable) |
| Credential | one-year token from `claude setup-token`; it cannot fetch claude.ai connectors | its own `codex login` into a volume used by nothing else |
| No tools | `--tools "" --strict-mcp-config --setting-sources "" --safe-mode --disable-slash-commands --no-session-persistence` | `--ephemeral --ignore-user-config --ignore-rules -s read-only` and `--disable` for every tool feature |
| Schema | Schema in the instruction, with JSON validated locally | `--output-schema`, with JSON validated locally |
| Runtime check | require empty tool and MCP lists in the init event | require the documented lifecycle events with only message and reasoning items |
| Probed 2026-12-15 | 0 tools, 0 MCP servers | could not read a test file; its code-execution call failed closed |

- **Containment does not rest on flags.** The `llm` container has no database, signal socket, body key or data mount; read-only root; empty working directory on tmpfs; no transcripts on persistent disk.
- **Limits.** Usage is shared with your own interactive use, and each Codex call carried about 20k tokens of overhead in the probe. Segments are batched, model calls have a [daily limit](#daily-limit-on-model-calls), and a limit error queues work with backoff. A queued segment is shown in Settings, never dropped. Sonnet 5.5 or Haiku 5.5 use less of the Claude limit if Opus proves too much.
- **Terms.** Anthropic says subscription sign-in is for [ordinary use of its own apps](https://code.claude.com/docs/en/legal-and-compliance), that developers building services should use API keys, and that it does not stop a user signing in to the unmodified CLI with their own subscription. `claude -p` [currently draws on plan limits](https://support.claude.com/en/articles/15036540-use-the-claude-agent-sdk-with-your-claude-plan). OpenAI calls API keys [the right default for automation](https://learn.chatgpt.com/docs/non-interactive-mode), allows ChatGPT sign-in on trusted private runners, and says not to use it in public-repository CI. A personal service with your own credentials looks permitted to us but is a judgment call that either vendor can change. Anyone else running Relance must sign in with their own accounts. `ollama` is the exit.
- **Training and retention.** Consumer accounts may be used for training unless you turn it off: [Claude privacy settings](https://claude.ai/settings/data-privacy-controls) (30-day retention when off, 5 years when on) and ChatGPT's "Improve the model for everyone", which [also covers Codex](https://help.openai.com/en/articles/5722486-how-your-data-is-used-to-improve-model-performance). Turn both off before linking.
- **CI never has these credentials.** It uses `FakeLLM`.

### Daily limit on model calls

`RELANCE_DAILY_MODEL_CALLS` (default 200, from 10 to 100000) limits extraction and drafts together. A
service does not start with any other value.

- **Counting.** `core.model_calls` holds one count and the day it is for. A worker locks that row and commits the call
  before it asks the model. Every attempt counts: a second try after an invalid answer, a batch split because
  its answer was full, and a retry after a crash. If the count cannot be committed, no call is made. So a crash
  can waste a call and never adds one. A restored backup brings back its older count.
- **Extraction over the limit.** The segment's lease is released. The work keeps its place, its retry time and
  its attempts, and later passes claim nothing until the next day. Settings gives the limit and the time
  when it ends. The worker logs `model_calls_used_up` once.
- **Drafts over the limit.** `draft N` is answered with "No draft for item 12: today's model calls are used up.
  Ask again tomorrow." Such a request is not kept.
- **The day** is the calendar day in the owner's time zone (`RELANCE_TIMEZONE`, UTC unless set), so it
  has 23 or 25 hours where summer time starts or ends. Only a later day starts at zero: a clock that goes back
  keeps the count. A clock that was far ahead blocks calls until the end of tomorrow at most: the worker's next
  check saves tomorrow in place of the wrong day. It also keeps the replaced day in `later_day` until a new day
  starts. If the clock was in fact wrong when it went back, the count still holds once it returns to that day. The
  two cases look the same when the clock was exactly two days ahead, so calls are then blocked for one day more. A
  clock that jumps ahead starts a new day early, also when it moves from one wrong day to another.
- **At least 10** calls, because one segment can need that many: 30, 15, 7, 3 and then 1 message, each asked twice.

Nothing outside the worker's own loops calls a model. A provider added later must take a call from
`CallBudget` in the same way.

Claude Code's structured-output option adds `StructuredOutput` to the session's
tool list. Relance's Claude adapter keeps the required empty tool list by asking
for JSON using the schema in the instruction and validating the result locally.
[Claude Code structured outputs](https://code.claude.com/docs/en/agent-sdk/structured-outputs#recognize-the-structuredoutput-tool-call).

Structured output is validated locally with one retry. Participants are sent as `p1`, `p2`. `Redactor` swaps emails, phone numbers, IBANs, card numbers and URLs for placeholders and restores them after; it runs for every non-local provider. Names inside message text are **not** redacted.

`ollama` and `openai_compatible` are configured only by `RELANCE_LLM_BASE_URL`, `RELANCE_LLM_MODEL`, an optional `RELANCE_LLM_API_KEY_FILE` and `RELANCE_LLM_LOCAL`. They count as non-local, and are redacted, unless `RELANCE_LLM_LOCAL=true`. That setting is accepted only for a loopback endpoint and a model not tagged `cloud`. A local `ollama` provider also asks `/api/show` before sending text, refuses a model that reports `remote_host` or `remote_model` under any name, and rejects a reply carrying either. Other forwarding, including anything behind `openai_compatible`, cannot be detected, so set it only for a model you know runs on this machine. Plain `http` is accepted only on loopback. No running service uses either provider yet.

## Getting your attention

Note to Self stays the content and command channel, but a notification from it is not guaranteed. So: send with `notifySelf` (configurable), and offer an **ntfy ping with no content** ("Relance: new highlight", with no link), off by default. The relay asks the gateway for it after highlights are confirmed sent, once per scheduler pass and never in quiet hours; it is tried once and its failure changes nothing about a highlight. You test which one reaches your lock screen after linking. No second Signal number is used; that would break invariant 1.

## Web UI

Server-rendered Jinja2 + HTMX (vendored), mobile first. Single user, Argon2 password set from the CLI, `Secure; HttpOnly; SameSite=Lax` session, CSRF token on every state change, Host header allowlist, strict CSP. Password attempts are limited to 5 a minute, counted in PostgreSQL before the check, so a restart does not reset them; a browser that has signed in before has its own count, so a stranger filling the other does not lock it out. Bound to `127.0.0.1`; reached through `tailscale serve`. Views: Today, Waiting on me, Waiting on them, Knowledge queue, Contacts, Search, Settings, and `/i/<n>` deep links.

## Relay and commands

```
done N | snooze N WHEN | why N | who NAME | open | digest | approve N | reject N
note TEXT | find QUERY | ignore CONTACT | draft N
people | skip N | later N | talked N | key N | important N | casual N | write N
WHEN := today | tonight | tomorrow | mon..sun | Nd | Nw | YYYY-MM-DD
```

- The whole message must match (case-insensitive, 200 characters except `note`). Anything else is ignored silently.
- Commands are read only from the self stream. Item numbers and candidate numbers are separate and never reused.
- A quote-reply resolves through the outbound timestamp; `N` may be omitted only if that highlight had one reference. An `N` the quoted message does not mention is refused, and so is any `N` when the relay does not recognise the quoted message, for example because Signal never confirmed it.
- `done`, `snooze`, `approve` and `reject` apply to what the owner saw: the item or candidate as it was when the quoted message was sent, or when a typed command was written. If it, or a message behind an item, changed later, nothing happens and the reply says so. Each relay message records the version of every item and candidate it shows, read together with the text; a quote-reply needs that exact version. A typed command is compared with the time the last change was committed, not when it began. Editing a candidate's source blocks approval only, as on the web.
- The relay has no access to tables outside its own. It calls database functions that check consent, sources and revisions; candidate decisions go through `knowledge.decide_candidate`. It cannot write the encrypted feedback that Done records on the web.
- Every command within the limit gets one line, sent like every other relay message. `open` lists numbers and names. `digest` lists the five oldest open items and those due by today. `find` searches summaries and counts matching notes, and links to message search on the web. `who` accepts part of a name.
- `note TEXT` stores the note and its vault delivery together. `ignore CONTACT` needs the whole name of exactly one contact and only leaves that contact's items out of digests and other highlights; ingest, items, `open` and `find` are unaffected. Sending it again undoes it.
- Replays are dropped by timestamp; commands older than 24 h are not executed.
- At most 20 commands a minute run, counted in PostgreSQL. A command over the limit is recorded and never run; the first one in a minute is answered, the rest are not.
- Loop prevention: the self chat is never ingested, every relay message starts with `Relance: `, which no command can, and every relay send records its timestamp.
- Both directions are at most once. The relay commits a row before it sends and adds the timestamp after; a row left without one may or may not have been delivered, and is not sent again. A command is recorded before it runs, so a crash can lose it but not repeat it. A command dated more than 24 h ahead is refused like an old one.
- The gateway holds the newest 64 self messages in memory until the relay reads them, so a command written during an outage survives the reconnect. Restarting the gateway loses them.
- `people`, `skip`, `talked` and the tier commands are described under [follow-ups](#follow-ups).\n- `why N` returns who, when, confidence and a link, not message text. `draft N` is written by the worker at the relay's request, so the relay never holds the body key; see [Drafts](#drafts). Unless the simulator extracts, it answers that drafts are unavailable.
- Highlights carry names, summaries and, for [follow-ups](#follow-ups), dates only. URLs, including bare domains, become `[link]`. Daily cap 12, batching window 5 minutes, quiet hours hold everything. A highlight is at most 1,800 characters and ends with "+N more" when rows do not fit. The relay reads names and summaries through two database functions that return no body and nothing from a disabled conversation, an ignored contact or an erased source, and no candidate whose source was edited after it was proposed.

| Highlight | When (owner's time zone) | Content |
|---|---|---|
| Digest | 07:30 daily | the [follow-up](#follow-ups) lists, then everything due today and the 5 oldest open loops |
| Instant alert | 5 minutes after the first waiting ask | open asks under 48 h old from a VIP or with a due date, each once |
| Stale nudge | 12:00 daily | open loops unchanged for 7 days, once per change |
| Candidate batch | 17:00 daily | subjects of candidates not announced before, each once |
| Weekly review | Sunday 18:00 | counts and the 10 oldest open loops |

- Item lines carry the item number and link to `/i/<n>`; candidate lines carry the candidate number, with one link to the review page. `fyi` items appear in no highlight. A snoozed item counts as open again from its wake time, here and in Today.
- `relay.highlights` holds one row per scheduled occurrence, named by its local date, and one per announced item or candidate. The row is committed with the outbound row before sending, so neither a restart nor a clock change repeats or skips an occurrence. A daily highlight missed while the relay was down goes out late the same day, and a weekly review until the next one. An occurrence with nothing to say is settled silently.
- The cap counts highlights, not command acknowledgements, per local day. A highlight that certainly never reached Signal (the gateway was unreachable, or it answered that it had not asked Signal to send) is released and tried again; any other failure may have been a delivery, so it is not repeated. A crash between the commit and the send can therefore lose one highlight.
- **Residual:** text you forward to Note to Self that is exactly a command will run.

### Drafts

Drafts exist only in the simulator with `compose.extraction.yaml`. A live relay or worker refuses that
setting, and without it the worker has no right to store a draft.

1. **Request.** The relay checks the command like `done N`, so a stale one is refused, then records the
   item, its version and the version of the conversation row in `relay.drafts`, under a random key that is
   never used again. It answers with one line.
   A closed item, or one whose cited messages have no text left, is refused.
2. **Writing.** The worker reads the messages the item cites through `IngestReader` and gives only those
   to `FakeLLM`. The database stores the reply, once, if the request still stands.
3. **Sending.** The relay deletes the row, takes its text and records the outbound message in one
   transaction, then posts to Note to Self. Links become `[link]`. If there is no draft it says so, and
   why if the [daily limit](#daily-limit-on-model-calls) is reached.

- **A request stands** for 5 minutes, while consent, the item and every message behind it are unchanged.
  An edit, an erasure, retention, `done`, or turning the conversation off and on again ends it. Both the
  write and the send check this under the conversation lock that ingest takes for its changes.
- **Restarts.** Like every relay message a draft is sent at most once. A crash after the row is deleted, or
  a gateway that cannot be reached, loses it; ask again.
- **Stored text** is not encrypted, because the relay has no key. It normally lasts a few seconds. The table is
  unlogged, so the text stays out of the write-ahead log. `prune_drafts` runs every 30 seconds, even when the
  relay is down. It clears text whose request no longer stands, then writes the table to a new file with only
  the rows that are left, because PostgreSQL keeps deleted text in the old one. While something else is using
  the table, such as a `pg_dump`, the new file waits for a later run. The disk may keep the blocks of the old file
  until they are reused.
- **Residual:** a change in the moment between that transaction and the send cannot recall the message, and
  a draft already in Note to Self stays there.

### Suggested messages

`write N`, with a person's number from the follow-up lists, or **Suggest a message** on their page, puts
a message of one to three sentences in Note to Self, for the owner to edit and send. It needs a model,
like drafts. There is no recipient anywhere: Relance cannot send it to the person.

1. **Request.** `relay.suggestions` takes the person's enabled direct chat with the newest message, and up
   to 12 of its newest readable text messages by either side. It notes whether a reply is owed and how
   long the chat has been quiet. Without such a chat the request is refused, and one person has one
   request at a time. The web UI only queues it. Nothing is queued unless the worker writes
   suggestions (a model on and `RELANCE_CRM_ENABLED`), which it records in `core.model_switch`.
2. **Writing.** The worker answers one request each pass, after any drafts. It reads those messages through `IngestReader`, adds how you met and how each of
   you could help, and asks the model on this computer. The prompt treats all of it as data and forbids
   invented facts. Command-like or over-long answers are discarded. With no readable text and no such
   notes it writes a fixed opener in English and makes no call. Otherwise the call counts against the
   [daily limit](#daily-limit-on-model-calls).
3. **Sending.** As for a draft: the row is deleted as the text is taken, links become `[link]`, and it
   goes to Note to Self at most once. The relay sees the person's name and the finished text only.

A request ends without text after 5 minutes, or when the chat is turned off (also if turned on again),
one of its messages is edited or erased, or the person is merged or a merge undone. A purge deletes it.
The text is stored and cleared as a draft's is, by the same `prune_drafts` job.

## Knowledge sinks

The vault is the only sink; the owner decided against a webhook. The `vault` service runs one job,
`deliver_vault`, every 5 seconds on the worker's job runner. It is a separate process because it is
the only one that mounts the vault volume (`notes`), and its database role can read a note only through
`knowledge.claim_vault_delivery`, and the IDs of live notes through `knowledge.vault_known_notes`.

- **Files.** One Markdown file per note: `people/` for notes on a contact and `person_fact`
  candidates, `topics/` for the rest. The name is an ASCII slug of the title plus the note's ID, and
  the front matter holds only that ID.
- **Text.** Titles and bodies are treated as other people's text, whoever wrote the note. Every
  character that Markdown, HTML or a common Obsidian plugin acts on becomes a numeric entity, and
  the body is a blockquote. Entities are used because some plugins match the raw file, where a
  backslash hides nothing. Links are therefore plain text.
- **Consent and erasure.** Each claim locks the conversation, then rechecks it. A note is written
  only while its conversation is enabled (with knowledge on, for a candidate's note) and no source is
  erased. Otherwise its delivery stays pending. Turning consent off later leaves written files alone.
- **Writes.** A file is written beside its target, synced and renamed into place before its delivery
  is marked done, so a crash repeats the delivery. All paths are opened relative to the vault
  directory without following symlinks, and a lock on that directory admits one writer.
- **Removal.** A `retract` searches the whole vault and removes every file that has the note's ID in
  its name or its `relance_id` line in the first 1 MiB. That covers files you renamed, moved or
  edited. A copy stripped of both cannot be found. The search runs again if a file could not be read
  or was moved meanwhile. A removal always wins over a write of the same note, and runs even when
  `RELANCE_KNOWLEDGE_ENABLED` is `false`. A `sweep`, queued only by a [restore](#backups), does the same for
  every note that the database does not know. By name it takes only files called exactly as Relance calls them.
- **Retries.** A failed delivery waits 5 seconds, doubling up to an hour, and is never abandoned.
  Only the error class is recorded. `/healthz` is `degraded` while any delivery is being retried.
