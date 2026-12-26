# Waivers

Risks accepted on purpose, with the reason. Reviews are in this directory.

## feat/p1-ci-and-guards

| Risk | Why it stays |
|---|---|
| Anyone with write access can add a workflow on a branch or tag that asks for a write token | Inherent to GitHub Actions with a single account; `guard` stops it from reaching `main`, and the release environment waits for a click |
| The owner and the build agent use the same GitHub account, so no server rule can tell them apart | The agent's rules forbid changing protection; a second account would be needed to enforce it |
| Application code can detect pytest and behave differently; a new dependency can do anything | Needs review of the diff; no mechanical check covers it |
| `ruff` and `mypy` settings and ordinary unit tests can be loosened | They are not safety invariants; the coverage floor still applies, and later phases may need per-library settings |
| A workflow pin bump can point an action at a different commit of the same repository | Needed for Dependabot; the diff shows the change |
| The data check matches patterns, so some formats, names and addresses pass | A backstop, not a proof; fixtures are synthetic by rule |
| Numeric findings in the eval baseline are compared by key name to know which direction is better | No baseline exists yet; P2 fixes the key names |

## guard on `pull_request` (2026-12-18)

| Risk | Why it stays |
|---|---|
| A pull request can edit `guard.yml` itself and make `guard` pass | `pull_request_target`, which would run the base branch's copy, fails to start on this repository for every workflow, including an empty one; cause unknown. `guard.py` always reports a change to `.github/workflows/`, and the workflow diff is visible on the pull request. Changes there need the owner's reading. |

## feat/p1-fake-signal

- The cancellation integration test unsubscribes immediately after the first
  replayed event. It can miss the active-replay path if the runner pauses until
  the entire replay is buffered. The test still verifies the acknowledgement
  boundary and that a new subscription uses a different ID. The simulator keeps
  its public RPC surface limited to signal-cli methods.

## feat/p1-corpus

- The corpus tests compare source-linked candidate outcomes. The strict input
  and response validator, adversarial state-update assertions and blind-provider
  scorer belong to P2. Do not use public synthetic corpus scores as a measure
  of a live provider's quality.
- Closed by #60 and #65: the WhatsApp fixtures now have parser and import tests.

## feat/p1-schema

- The migration integration test starts two upgrades together and verifies an
  idempotent result. It does not assert that either worker had to wait on the
  lock, because that depends on runner scheduling. The same suite verifies
  rollback and preservation of committed fixture data.
- The encrypted row export exercises the field helper and schema. Tests through
  the production ingest and correction writers land with those writers.

## feat/p1-ingest-allowlist

- The subscriber closes its HTTP stream on a failed or expired database
  probe. A synchronous write may still be unwinding, so the follower waits
  for it before reconnecting. PostgreSQL statements and TCP transport have
  timeouts. A stalled local transport can delay service recovery until the
  underlying write connection exits.

## feat/p1-identity

- The current Postgres deployment uses the same owner role for migrations and
  the ingest writer. Separate-role grants need verification if the deployment
  adds a restricted ingest role.
- Postgres tests cover overlapping merges, simultaneous undo of one entry,
  and rejection of an older undo while a later move is active. The merge
  and undo paths share ordered locks on both affected contacts.

## feat/p1-web-minimal

- Closed by #70: login throttling was per process and is now kept in PostgreSQL.
  Tailscale Serve in front of the page is still untested.
- Expiry and revocation immediately prevent session use. Scheduled pruning
  of expired and revoked records is not built: retention (P5-03) covers message text only.
- The browser service reads the existing `core.web_sessions` table from
  migration 0001. Its health route verifies the required columns before
  reporting readiness. The real migration and revocation are integration
  tested on PostgreSQL.

## feat/p1-message-types

- Delete-before-message is protected by a canonical conversation, author ACI,
  and timestamp tombstone. An edit or reaction whose original is unavailable
  is discarded. There is no queue of pending edits or reactions.
- Edits accept explicit body or caption text. Edits with attachment records are
  dropped because the attachment identity is unavailable. Original attachment metadata
  stays associated with the attachment. Reaction updates use the newest
  timestamp, with removal winning an equal timestamp.
- Admin delete authorization comes from the pinned daemon's inbound authorization
  check. The stored targets are restricted to the envelope's group. Sent sync
  admin deletes are rejected.
- Revision 0001 exposed no tombstone writer. Revision 0004 renames the empty
  table's author key to make its canonical ACI representation explicit.
- Edit and reaction timestamps come from the pinned daemon. Equal-time
  conflicting edits or adds keep the first admitted change. Removal wins
  against an equal-time reaction add. Mutation times allow five minutes of
  skew against the server receipt time, capped by the local clock.

## feat/p1-health-and-runbook

- The link watchdog observes active receive subscriptions. It cannot prove
  remote Signal authorization while PostgreSQL is down and the gateway has
  intentionally unsubscribed. It can report after ingest reconnects.
- ntfy receives a fixed warning, and may observe incident timing and the topic.
  The operator configures and controls the HTTPS topic. The service makes one
  publish attempt per incident and logs a generic warning on delivery failure.
- Live QR linking, mount permissions for the operator's socket, and Tailscale
  exposure require validation on the owner's host. The synthetic smoke uses
  the internal simulator and the deployed database roles.
- The gateway has outbound network access for an optional HTTPS alert. Its API
  requires route-specific credentials on every interface and Compose publishes
  no gateway port. Keep unrelated containers off its networks.
- Compose provisioning is for its own cluster. Built-in role attributes and
  memberships are checked. Importing an existing cluster with arbitrary
  grants or an unbound schema requires a separately reviewed migration.
- The smoke checks recovery from PostgreSQL downtime and the simulator replay.
  Browser login and the discovery token are tested separately. After a host
  reboot, use the normal Compose startup procedure to run provisioning first.

## feat/p2-redaction

- The offline helper validates the shape of request-local aliases. The future
  request builder owns alias allocation and reference validation because it
  has the source records. Provider integration will restore only at explicit
  display paths on validated results.
- Pattern matching covers common identifier formats. Some formatted IBANs
  can consume short adjacent words, and atypical identifiers may be missed.
  The helper preserves the original text locally for display restoration.

## feat/p2-extraction-validation

- A simulator connection accepted at the instant of shutdown can still delay the
  listener cleanup. Tests hold an active receive client open across shutdown.
  Docker CI requires the simulator to restart and replay after the outage.
  The production daemon uses a separate process and socket mount.

## feat/p2-crm-items

- Dismissal writes the reason and an item event. Building encrypted correction
  examples from owner feedback is a separate Phase 2 feature. The item lifecycle
  PR adds no authenticated route or automatic writer. Both came later (#41, #44, #61).

## feat/p2-ingest-reader

- Upgrade ingest before the extraction client. The reader requires edit metadata
  to distinguish source versions, and the enabled-conversation policy endpoint is
  new. Existing message and event routes keep their shapes apart from the additive
  message field. Keep the `ingest` HTTP origin on the private Compose network.
  Other hosts use HTTPS unless the connection is on loopback.

## Extraction contract tests

- The log assertion in the private ingest API tests uses pytest's configured capture level. The
  response assertions independently verify full public error payloads. The synthetic eval regression
  test covers false closes alongside another failed threshold, and the baseline job stays required.


## Extraction queue

- The ingest feed hides creation and edit events for disabled conversations. A conversation enabled
  again resumes from the current cursor. Re-extracting work skipped while disabled would need an
  explicit owner action and is outside this automatic collector.

- Retraction events for disabled conversations can leave an ID-only quote refresh in the queue.
  The collector has no model connection or body-read path. The future claim path must recheck the
  allowlist before reading any source.

## CRM browser

- The owner browser already holds credentials to read enabled message bodies. Its CRM grants allow
  reading item rows and updating only lifecycle columns. Route authentication, current consent, the
  item revision, and the state transition are checked in the session transaction. PostgreSQL does
  not enforce the application's session with an independent row-level policy.
- The initial lists cap results at 100. The extraction writer (#61) stores every prompt privacy
  dependency.
- Fresh review actions may clean up redacted CRM items, consistent with the owner lifecycle.
  Citation links hide remote erasures. General retention and an extractor's binding between
  summary text and the original input versions need a separate review before live extraction.

## Extraction leases

- A quote retraction that coalesces into ordinary pending work preserves that work's idle timing and
  provider backoff. Quote-only work has its own readiness path. Claims reflect the consumed cursor.
  The future dispatcher needs a fresh ingest check before it reads sources or sends a model request.

## CRM deduction and review suggestions

- Shared sources can bundle distinct obligations. Overlap and conflicting references are useful
  matching signals, but the writer must verify which obligation a proposal concerns before
  merging or suppressing it. #61 does so by text, or by the item the model names.
- Freshness and authorship make a citation eligible for an owner-facing resolution suggestion.
  Automatic resolution also requires a verified link to the specific obligation, which #61 and #82
  added. A withdrawal never closes an item (#88).

## Derived source history

- Migration 0008 can only record uncited context when producers supply it. The first producer is
  the simulator's extraction (#82). Verify provenance or redact affected historical
  derivatives before enabling extraction on imported or restored data.

## Private owner search

- The owner-only initial message scan can read its earlier PostgreSQL snapshot until the final
  locked selection. It does not log or send that scan to a model. Responses decrypt current
  matching bodies again under the conversation lock and suppress disabled or remotely erased
  content. Fresh per-batch consent and transport bounds came with #47.
- Candidate-origin notes come from the owner's approvals (#55), which check the recorded sources.
  Search in pending candidates came with #100.

## Owner contact pages

- If a remote erasure commits while an item link waits for its conversation lock, the link may
  still resolve through the earlier SQL snapshot. Contact detail performs its own read under the
  lock and hides the erased item text. A follow-up should acquire the lock first and then reevaluate
  source privacy for the link.
- Current manual contact notes require an enabled conversation. A legacy or independently written
  unscoped manual row can appear when another conversation for the contact is visible. This release
  has no producer for unscoped manual notes. Reject or properly attribute imported unscoped notes
  before enabling their production or import.
- Contact detail uses up to 50 enabled conversations. Contacts with more conversations need
  pagination before all of their scoped records can be reached through this view.

## Extraction window

- The internal reader exposes the consistent view as of its transaction snapshot. A remote erasure
  or disabled conversation can supersede an in-flight read. This PR has no model dispatch or result
  writer. Both must check current consent and order source mutations against their own boundaries
  before a runtime consumer is enabled.
- Context selection scans at most 40 encrypted records to supply up to 20 usable earlier messages.
  A window with many empty or oversized messages can include fewer earlier messages. The source
  store keeps the original body and the request never substitutes a clipped body as evidence.
## feat/p2-isolated-runner

- The builder and runtime use digest-pinned images and integrity-locked vendor
  packages. Debian packages still track security updates at build time, as in
  the app image. The isolated worker currently targets Linux AMD64.
- The worker emits vendor events to the validating adapter, including terminal
  failures needed to classify availability. Keep container logging disabled.
  Durable backoff, refresh of the external Codex auth file, and real subscription
  compatibility are later operator or integration work.
- The egress relay restricts CONNECT hostnames, rejects nonpublic destinations,
  and connects to a resolved IPv4 address on port 443. The pinned client handles
  TLS certificate verification. The relay leaves the TLS stream opaque.

## Phase 2 draft follow-up

- Search resolves the explicit Compose database hostname under a deadline and connects to one
  resolved address. Implicit libpq service definitions and multi-address failover are outside the
  Compose configuration exercised here. Review and required CI passed on the same #47 commit.
- The window builder can reject a single message whose escaped JSON exceeds the prompt budget.
  It can conservatively discard more optional content than needed while fitting unused participant
  aliases. These limits fail closed. The owner and unknown-assignee prompt aliases are distinct.
  Party-based writers must preserve that distinction when interpreting references.
- Feedback compares the whole current source set with the original classification manifest and
  skips legacy items without one. A live classification writer must use minimized revision metadata
  and maintain its erasure lifecycle. The current excerpt limit is checked after authenticated
  decryption. A SQL ciphertext limit is a follow-up.
- The isolated worker uses an independent container lifetime limit. The CLI performs TLS
  verification through the numeric destination allowlist. Its worker-local proxy may drain until
  the outer deadline. The host relay closes active sockets before releasing its admission slots.

- The runner cancellation follow-up confirms absence after local Podman has settled. A slow
  engine can exhaust the cleanup deadline before the final check. The launcher logs unconfirmed
  cleanup and the worker still has its independent container lifetime limit.

# Run of 22 to 25 December 2026

Reviews in this run were done by fresh Claude agents, not by Codex or another independent model family, with at
most three rounds per pull request. The owner allowed up to three more each for #61, #74, #80 and #95. Risks marked **open** are
findings that were neither fixed nor accepted by the owner. The rest were accepted by the build agent for the
reason given.

## Waived by the owner's decision

- The webhook half of P3-11: vault-only output.

## Merge checks (#13)

Found in the third review round of #2 and fixed only in #13, which changes gate files and so waits for the owner.

- **Open, high:** the `invariants` job in `ci.yml` runs `uv sync` with the pull request's own `pyproject.toml` and
  `uv.lock` before it runs the base branch's tests, so an added package can make them pass.
- **Open, high:** `ci/guard.py` does not treat `Containerfile`, Compose files or `.env` as gate files, so a pull
  request can have the smoke test check a stand-in service.

## Commands and relay (#58, #62, #66, #70)

- A multi-line note is ignored without an answer: every command is one line.
- Self messages held in the gateway are lost if it restarts, the oldest go first beyond 64, and one in
  transit when the relay stops is lost. The gateway must not store anything; send the command again.
- A quote-reply to a relay message whose timestamp was never recorded cannot be resolved. A typed number works.
- Relay rows are not pruned by age. They hold numbers, verbs and times, no content.
- `done` from Signal records no correction example: that needs the body key.
- A typed command written in the instant between a change's time stamp and its commit is not seen as
  stale. Quote-replies have no such gap.
- A phone clock that runs ahead can hide a change made during delivery. One that runs behind can cause a
  harmless refusal, and so can two typed commands for one item written during an outage.
- An erasure cannot recall a summary already sent to Note to Self.
- Matching a name without regard to case depends on the database locale for accented capitals. The result is a
  refusal, not a wrong match.
- While a stranger keeps the shared login limit full, you cannot sign in from a browser that never signed in.
  A known browser has its own limit.
- A browser you no longer control keeps five guesses a minute until you change the password.
- After an outage only 20 queued commands run; the rest must be sent again.

## Highlights (#67, #71, #78, #89)

- A crash between the commit and the send loses that highlight: at most once was chosen over a repeat.
- While the gateway is unreachable, each retry leaves an unsent `relay.outbound` row, which the relay may not delete.
- Opening `/i/<n>` while signed out does not return to the item after signing in.
- Until the worker wakes a row, Today can show it as snoozed although its time has passed.
- A ping is lost if the relay stops between the send and the ping. Smoke covers only the disabled ping.
- Closed by #78: candidates with an edited source, links in Indic scripts or with invisible characters, and the
  untested filters.
- An edit or erasure after a highlight was sent cannot recall it.
- The weekly review leaves out candidates with edited sources, so its count can be lower than the review page's.
- In text without spaces, a link takes the whole run up to the next `。` with it.

## Intake notice (#99)

- **Open, medium:** a refused `subscribeReceive` counts as a dropped subscription, because `signal.py` raises
  `SignalNotReached` only for failures before it. If signal-cli confirms the account but refuses to start receiving,
  the notice comes every hour until that is repaired. Reproduced on `e3037a2` with a stand-in daemon.
- It can come up to an hour late, and an hour whose end finds the gateway down brings none. An endless restart
  loop sends one an hour.
- A first start and your own `up -d` cause one, because the gateway cannot tell them from a crash.
- In live mode nothing is sent while the owner check fails at startup.
- It is tried once, so a failed delivery loses it. A failed link alert is not made up for by this notice.
- The ntfy server learns the hour of an interruption.

## Candidate search (#100)

- The rule for which candidates are visible is written in both `relance/web/knowledge_views.py` and
  `relance/web/search.py`. A test compares them on its own rows, but changing one does not change the other.

## Worker, vault and logs (#64, #69, #75)

- The worker role can read the encrypted body column, and candidate text: existing cleanup queries need both.
  It holds no key, except in the simulator with extraction on.
- After repeated ingest failures, an erasure can wait up to 5 minutes for the next try.
- A job whose database stays connected but never answers hangs until you restart the worker. `/healthz` shows it as overdue.
- Some web pages and the contact book still connect without the shared TCP limits.
- Turning consent off leaves vault files already written: the design removes them on deletion only.
- A vault copy without the note's ID, or synced elsewhere, cannot be found. The ID line is searched only in the
  first 1 MiB. A file moved between folders during a search can be missed.
- An unreadable file in the vault keeps removals retrying. A failed delivery whose consent was then withdrawn keeps health degraded.
- Notes under `people/` do not name the contact, and vault files carry no `[WA]` mark.
- signal-cli's own logs, the fake-signal double and host-side tools do not use the log filter.
- Error text is dropped even when harmless, and PostgreSQL's log leaves out ordinary errors. Debugging is harder.

## Providers and labelling (#59, #63, #104)

- Closed: `tests/unit/test_llm_no_tools.py` sends well-formed Codex tool events, unknown item types and unknown events to `codex_output`, which refuses them (P2-16).
  The events are written by hand to the documented shapes, not captured from the real tool.
- A server declared local that forwards elsewhere is detected only where Ollama reports it.
- Ollama's context window is not set. Check it before wiring, because a short default could cut a large window.
- Names inside message text are not redacted.
- The labelled file holds message text in the clear. While the page is off nothing checks it, and a deletion
  can take about a minute to reach it while the page is on.
- A damaged line is kept, with any deleted text in it, until you repair or delete it.
- Only the 200 newest readable messages of a conversation are offered, and disabling it keeps saved segments.
- Closed by #83 and #104: a link at `data/eval` or at `data` is refused.
  - An older labelling setup must run the documented block once more, or `up` with the overlay stops.
  - Whoever had a linked or separately mounted `data` must delete the labelled file there: deletions no longer reach it.
  - On SELinux, Podman would relabel a linked folder that holds a `labelling.env` before the app refuses it. Not tested.
  - The recorded run used `podman-compose` only. The unit tests check the overlay and the documented block, not Compose.
- The overlay gives the web service all of `data/`; HUMAN_STEPS.md says to keep nothing else there.

## WhatsApp (#60, #65, #68, #72, #76)

- The export format has no escaping: a sender can forge a line that looks like another person's message, yours included.
- A deletion in an export can also erase, or keep out, another message of the same person and time: erasing too much is
  preferred to keeping withdrawn text.
- A renamed participant, an edited message or a changed phone time zone is added again as new.
- Only English deletion phrases are known.
- A wrong first answer about the owner or dates cannot be corrected in place. Purge the conversation and import again.
- An import sends one event per message, so extraction queues the whole history.
- A sender who copies a contact's name makes a suggestion appear, and can raise the message count shown. The page
  shows marks that a sender cannot choose, and you decide. A dismissal cannot be taken back.
- The static send test guards against accidents, not hidden code. Its list of network writers is strict, and only
  the owner can change it. #83 added a list of every read over HTTP, which has the same limit: a client without a
  known type, passed to another function, is not followed.
- A name that itself begins with `[WA]` looks marked. Nothing depends on the mark.
- A bridge gap of more than 10,000 events or 64 MiB of text loses the older messages. Deletions are still applied.
- A sync answer of more than 32 MiB is refused and asked for again without end.
- "Delete for me" in a bridged chat may erase the message here: the bridge sends it like any other deletion.
- A wrong bot ID in `RELANCE_MATRIX_BOTS`, or a changed reason text in a later bridge version, erases disappearing
  messages when their timer runs out.
- Neither health nor metrics reports the bridge adapter, and one failing read holds up every room.
- Encrypted rooms, reactions, polls and membership changes are not read. The bridge itself can still send.
- `docs/SCHEMA.sql` describes the first migration only, because a test pins it.

## Extraction and items (#61, #82, #85, #87, #88)

All of this runs only in the simulator today.

- A second open item can appear when the model uses other words and cites a message the first pass did not cite, after
  an edit, after an automatic close, or when an erased quote leaves two items that look alike. A visible duplicate is
  preferred to a hidden request.
- A new request is not shown if it repeats the text, kind and person of a finished item and also cites its message.
  Neither is one added by editing a dismissed message, if kind and person are the same. A second fact in a message
  whose fact you rejected is not shown either, until the message is edited.
- In a group, nothing stored confirms whom you asked. If the model names the wrong person, that person can close your
  `waiting_on_them` item, never something you owe.
- Replies stored before migration 0024 that quoted a message Relance never stored still look like replies without a quote.
- Erasing one message can redact items that only had it, or a correction based on it, in the prompt.
- One message with more than 10 requests, 10 notes or 20 resolutions loses the rest. The worker logs
  `extraction_output_at_limit`.
- A message that can never be read keeps being retried. Until it is gone, later replies without a quote in that
  conversation only set "maybe done".
- A consumer that was off does not get the messages handled for the other one meanwhile.
- The `extract` job holds no lock while the model runs. It must not be reused for an external provider.
- Feedback on an item that cites an expired message is not kept as an example. An undo does not recall a prompt
  that is already running.
- Still open exists only on the web. A withdrawal sent just before you press it but read later is not flagged.

## Short wait, call limit and time windows (#101, #102, #103)

- `URGENT` in `relance/extraction/schedule.py` knows fixed forms of a deadline, such as "by Friday", "this Friday",
  "by next week", "by Oct 5" and "by 5pm". Others, such as "by Fri", "in two days" or "by March", get the normal wait.
- **Open, medium:** `tests/unit/test_extraction_dispatch.py`:
  `test_urgent_text_outside_the_waiting_messages_does_not_count` still passes when the check it is named after is
  removed. The code is right today.
- The phrases are English only, and "not urgent" matches too: a wrong match costs one early pass.
- A worker restart forgets the 10 minute limit on short waits. After a clock that was ahead is corrected, a
  conversation can get only the normal wait until the wrong time has passed.
- Between 2 and 10 minutes, waiting text is read from ingest again every 10 seconds.
- A clock that jumps ahead, or moves through several wrong days, can start a new day early and allow extra calls.
  One that was exactly two days ahead blocks calls for a day more than tomorrow.
- A crash between counting and calling wastes that call. A restored backup brings back its older count.
- The CLI runner and `relance/knowledge/proposals.py` count no calls. No service calls a model through them.
- The test for time windows cannot see a Python `timedelta` in days that is passed to SQL. There was none.
- In a session zone with summer time, new highlights can wait an hour longer to share a message, once a year.

## Item rules (#94)

- Voice notes and reactions collected before this change, or while the CRM was off, are not made up for. A reaction
  still in place does count when extraction creates its item or adds its message to one.
- The item keeps the contact's name as it was when it was raised, even if a merge is undone later.
- After a conversation is enabled again, voice notes the collector has not passed yet still raise items.
- `check_worker_voice_note.sh` deletes the item it has checked, because the frozen `check_zy_extraction.sh` expects
  only the corpus items.

## Drafts and demo (#84, #86)

- A change in the instant between taking a draft and sending it cannot recall the message.
- A crash or an unreachable gateway loses the draft. Ask again.
- Draft text is not encrypted. It can stay in the table file until the next cleanup, normally 30 seconds, and in disk
  blocks until they are reused. A `pg_dump` made in those seconds can contain it; a backup by Relance does not.
- The demo needs a fresh simulator stack: a sixth run finds no candidate left to approve.
- A restarted simulator loses fictional messages that were on their way and starts its send times again.

## Retention (#79)

- **For the owner to confirm:** 90 days count from when Relance stored the message, not from when it was sent.
- Expiry counts as a change of the item's sources: an item page or highlight from before it is refused once.
- In an export, a deletion among expired messages of one person and minute can be missed, or can count for all of them.
- A compromised worker could erase message text early. It still cannot read any.

## Purge (#74, #91)

- Out of reach: the phone, signal-cli's own store, highlights already sent, copies you made, deleted rows in
  PostgreSQL's files until they are reused, and backups for up to 14 days.
- Notes sent with the `note` command stay, because they name nobody by ID.
- The name search is exact by word and stops after 4 seconds or 20,000 messages. The page says so.
- The random event IDs of purged bridge messages stay until the bridge has completed its next read.
- Someone whose reaction was lost before revision 0030 is not found through that conversation. They are still listed
  at `/purge/contact`.
- The 4 second limit of a worker's purge step has no test of its own.
- An acknowledgement that commits just after a purge could leave a bare item number behind. Not reproduced.
- The labelled evaluation file is cleaned only while the labelling page is on.

## Containers (#81, #91)

- No service has a restart policy: one killed at its memory limit stays down until you start it.
- The limits were tried only with fictional data.
- The test finds only files with `compose` in their name. It does not cover the container that
  `relance/extraction/launcher.py` would start.

## Backups (#90)

- Relance cannot list what other people deleted after a backup. Releasing a restored copy rests on your word.
- Vault files are not in a backup, and a restore does not write them again. Notes newer than the backup exist only in
  the vault, and the release removes them. HUMAN_STEPS.md says to copy them out first.
- A vault copy without Relance's file name and ID line cannot be found.
- Rotation runs only after a successful backup. If backups stop, or their database is lost for good, old files stay.
- Relance cannot tell whether you still have the private key. Only a trial restore shows it.
- The steps for a new machine were tried by hand and have no automated test.

## Audit log (#80)

- Closed: the finding left after three rounds, a test that failed from 00:00 to 12:00 UTC, and the high finding of
  the extra rounds, a planted temporary type that ran as the database owner. Migration 0031 fixes the second for
  every function: `tests/integration/test_audit_db.py`: `test_a_planted_type_does_not_run_with_the_rights_of_the_owner`,
  `test_every_function_looks_for_temporary_objects_last`.
- A compromised web process can add false entries and push out at most the 40 oldest failed sign-ins a day. It cannot
  change or remove anything else.
- Refused, failed, expired and rate-limited commands, and sign-ins refused by the limit, leave no entry. Neither do
  sign-out, a dismissed merge suggestion, or decisions on items and candidates, which have their own events.
- A restore loses the entries made after the backup, and the conversations it disables get none.
- Closed by #103: the 30 day review window depended on the time zone that the caller set. It is 720 hours now, and
  `tests/integration/test_session_time_zone_db.py` refuses such intervals.

## Notes volume (#97)

- Closed: `podman compose down -v` left the `vault` volume with its plain-text notes. The volume is now `notes`, and
  `tests/unit/test_compose_hardening.py` refuses a volume name that starts another one.
- Someone who upgrades without the documented step gets an empty `notes` volume. The old files stay out of reach of
  later deletions until the old volume is removed, and nothing detects it.
- The upgrade block was not run with the `docker compose` provider.

## Tests

- Closed in #95: the replay behind P1-07 feeds ingest directly and skips the gateway, which holds every message in
  clear before the allowlist applies. `tests/invariants/test_gateway_keeps_nothing.py` now drives the gateway itself, on its
  normal and error paths. No leak was found. Its limits:
  - Files and processes are watched through Python audit events, so a C extension that writes without raising one would
    not be seen. SQLite is covered.
  - Network connections other than the ntfy request are not watched.
  - What the gateway keeps in memory for the relay is by design and is not examined.
  - That a leak at each branch fails a test was checked once, with instrumentation that is not committed. A branch
    added to the gateway later needs its own case.
- **Open, medium:** the `test` job took 14 min 33 s of its 15 minutes on `14533dc`. Runs on `main` on 24 and
  25 December took about 7 to 14.5 minutes. The limit is in a frozen workflow file.

## Accepted in the docs pull requests

- P5-10 and P5-11 stay unticked. `tests/unit/test_docs.py` keeps settings, paths, links, named tests, the revision
  and the criteria in step with the code. It cannot tell whether a sentence is true, a test proves its criterion, or a
  reason is good, and it does not open external links or read the old review reports. Outside the section for
  criteria it recognises one only by its checkbox or number. It does not read the website, `docs/index.html`, whose
  status and risk sections must be updated by hand.
- `ci/protect-main.sh` leaves `eval` out of the required checks. It is a gate file, so HUMAN_STEPS.md tells the
  owner to add it back after running the script.
