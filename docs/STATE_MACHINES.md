# State machines

Transitions not listed here are rejected in code. Every transition writes an event row (actor `user`, `pipeline` or `system`).

## Item

```mermaid
stateDiagram-v2
  [*] --> open: extracted, confidence >= 0.4, or a voice note (system)
  open --> snoozed: snooze (user)
  snoozed --> open: wake time reached (system)
  snoozed --> open: unsnooze (user)
  open --> done: done (user), auto-resolve (pipeline) or aged out (system)
  snoozed --> done: done (user) or auto-resolve (pipeline)
  open --> dismissed: not-a-task or wrong (user)
  snoozed --> dismissed: not-a-task or wrong (user)
  done --> open: reopen or undo (user)
  dismissed --> open: undo (user)
```

- `resolution` on `done`: `user`, `auto`, `withdrawn`, `aged_out` (an `fyi` after 7 days).
  The pipeline no longer closes an item as `withdrawn`. Rows closed that way earlier keep it.
- `dismiss_reason`: `not_a_task`, `wrong`. Both feed corrections, as does `done` by the user. A correction
  counts only while the item shows that decision, so `undo` and `reopen` take it out of later prompts.
- The pipeline never dismisses, never reopens a `done` or `dismissed` item, and never snoozes.
  It never closes an item on evidence sent before the owner last reopened it or kept it open. That
  holds for every message it cites, so adding a new one does not renew an old reply.
- A withdrawal ("never mind, I sorted it") never closes an item, whoever wrote it. It only sets
  `maybe_done`, and the owner decides.
- Pipeline events that keep the status: `merge_sources`, `refresh` (an edited source replaced the
  text), `maybe_done` and `maybe_withdrawn` (both set the `maybe_done` flag).
- Your 👍 or ✅ on a message that an `ask` cites also sets the flag, as a `maybe_done` event by `system`.
  It never changes the status, and removing the reaction does not clear the flag.
- The owner confirms the flag with `done`, or clears it with `still_open`, a user event that keeps
  the status of an open or snoozed item. The same evidence does not set it again.
- `maybe_done` and `source_redacted` are flags, not states. A redacted open item stays open with "source deleted" in place of its summary.
- The worker ages out an open `fyi` 7 days after it was created or last changed, so an undone or
  woken one gets another 7 days. It leaves a snoozed `fyi` alone until it wakes.
- The worker skips an item or candidate that another transaction has locked and looks again on
  its next run, so an owner action in progress always wins.
- Auto-closed items stay in "Recently closed" for 7 days with one-click undo.
- Purge removes the item with its events and corrections.

## Knowledge candidate

```mermaid
stateDiagram-v2
  [*] --> pending: extracted
  pending --> pending: edit (user)
  pending --> approved: approve (user)
  pending --> rejected: reject (user)
  pending --> expired: untouched 30 days (system)
  pending --> retracted: source deleted (system)
  approved --> retracted: source deleted (system)
  rejected --> pending: undo (user)
```

- `approved` creates one note and queues one vault `upsert`. Every owner decision runs in
  `knowledge.decide_candidate`, which checks the revision, transition, review window, consent,
  active rejections and sources, then writes the candidate, its event, the note and the
  delivery together. The browser role has no direct write access to any of these. A
  dependency row without a recorded revision is history kept for erasure after a refresh; it
  blocks approval only if its message was erased. While any linked message is erased and the
  redaction is pending, every decision is refused, including reject and edit (code `deleted`).
  An edited source refuses only approval, with code `sources`. A rejection whose own source
  was erased no longer blocks approval of matching text. Approval checks the candidate
  revision the owner saw and the exact revisions of its linked messages. The transaction holds
  the conversation row through this check and the write. Ingest mutations take the same row
  exclusively, including remote erasures, edits, retention and purges.
- A pending candidate older than 30 days cannot be approved or edited. The 30 days are 720 hours, so
  every check and view uses the same cutoff in any database time zone. Candidates created before
  source versions were recorded need fresh extraction before approval.
- `retracted` erases subject and body, redacts the note and queues a `retract` per sink.
- The vault service rechecks consent and sources before each `upsert` and holds it as pending while
  either check fails. A `retract` always runs and wins over an `upsert` of the same note.
  A restore queues a `sweep`, which belongs to no note: it removes the files of notes the restored database does not know.
- Retention ageing out a body does **not** retract: the sender did not ask for that. The candidate can
  still be decided, a rejection still blocks matching text, and the note stays. If the sender deletes
  the message later, the candidate and note are retracted as usual.
- `rejected` text is kept 30 days so it is not proposed again. The writer that commits leased
  extraction work also refuses other wording of the same kind from the same unchanged messages, with
  no time limit, because that check needs only message revisions.
- Manual notes (`note <text>`, web) skip the candidate machine.

### Knowledge dispatch and consent

An authenticated ingest snapshot carries the conversation's consent generation. Under the
conversation lock used by ingest mutations, the knowledge worker verifies that generation
and the current revision of every model-visible message, then hands the prompt to a
transport through a single-use submission permit. The permit refuses once its four-second
deadline passes, the worker closes it, or the locking session looks lost. The deadline
starts before the last locked read, so it ends before the server's idle limit can release
the lock. The worker stops waiting at that deadline even if
the transport ignores cancellation, and PostgreSQL ends a transaction left idle for five
seconds. The lock is released once submission is acknowledged, and the response has a
separate 90-second budget counted from the handoff. A later response is rejected. The writer checks the same
generation and source revisions before storing output, so turning knowledge off and on
invalidates earlier snapshots.

Reading the response starts only after the lock is released, and every handle is closed.

Known limit: a PostgreSQL lock cannot be made atomic with a write to an external process. The
session check reads client-side state, so a lock lost just before the write may not be seen,
and a process paused between the check and the write is not detected. Production dispatch
stays unwired while this is open.

The handoff point is the permitted write: withdrawing consent afterwards cannot recall a
prompt already sent. A transport's write must not block. The subscription transports do not
implement this boundary yet, so they cannot be used for knowledge extraction.

A refreshed candidate can replace the revisions used for approval. All previously visible
source IDs remain available to erasure handling, and an erased historical source prevents
approval before the collector runs. An active rejection takes precedence over a pending
match, and blocks approval of matching pending text until the owner undoes it. A pending
candidate past its review deadline cannot be revived by extraction. A proposal whose sources
were all cited, at the same edit and quote revision, by an expired candidate of the same kind is not staged again; a new or edited
source counts as new evidence. Offers recorded before quote digests existed match on
edit time alone where their quote revision cannot be established, so a quote-only change to such
a source does not count as new evidence. Expiry is decided after the candidate row is locked. If the locked
row aged out while matching waited, matching runs again with the later cutoff.
