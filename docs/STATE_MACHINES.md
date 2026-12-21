# State machines

Transitions not listed here are rejected in code. Every transition writes an event row (actor `user`, `pipeline` or `system`).

## Item

```mermaid
stateDiagram-v2
  [*] --> open: extracted, confidence >= 0.4
  open --> snoozed: snooze (user)
  snoozed --> open: wake time reached (system)
  snoozed --> open: unsnooze (user)
  open --> done: done (user) or auto-resolve (pipeline)
  snoozed --> done: done (user) or auto-resolve (pipeline)
  open --> dismissed: not-a-task or wrong (user)
  snoozed --> dismissed: not-a-task or wrong (user)
  done --> open: reopen or undo (user)
  dismissed --> open: undo (user)
```

- `resolution` on `done`: `user`, `auto`, `withdrawn`, `aged_out` (an `fyi` after 7 days).
- `dismiss_reason`: `not_a_task`, `wrong`. Both feed corrections.
- The pipeline never dismisses, never reopens a `done` or `dismissed` item, and never snoozes.
- `maybe_done` and `source_redacted` are flags, not states. A redacted open item stays open with "source deleted" in place of its summary.
- Auto-closed items stay in "Recently closed" for 7 days with one-click undo.
- Purge removes the item and its events.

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

- `approved` creates one note and queues one vault `upsert`. Approval checks the candidate
  revision the owner saw and the exact revisions of its linked messages. The transaction holds
  the conversation row through this check and the write. Ingest mutations take the same row
  exclusively, including remote erasures and edits. Future retention and purge writers must use
  the same ordering before changing the source rows.
- A pending candidate older than 30 days cannot be approved or edited. Candidates created before
  source versions were recorded need fresh extraction before approval.
- `retracted` erases subject and body, redacts the note and queues a `retract` per sink.
- Retention ageing out a body does **not** retract: the sender did not ask for that.
- `rejected` text is kept 30 days so it is not proposed again.
- Manual notes (`note <text>`, web) skip the candidate machine.

### Knowledge dispatch and consent

An authenticated ingest snapshot carries the conversation's consent generation. Under the
conversation lock used by ingest mutations, the knowledge worker verifies that generation
and the current revision of every model-visible message before passing the prompt to the
provider. Because the existing provider interface combines transmission and response, this
path limits the provider call to four seconds while holding that lock. The writer checks
the same generation and source revisions before storing output. Turning knowledge off
and on invalidates earlier snapshots. A production dispatcher with a longer response
budget needs a separate, acknowledged submission boundary.

A refreshed candidate can replace the revisions used for approval. All previously visible
source IDs remain available to erasure handling, and an erased historical source prevents
approval before the collector runs. An active rejection takes precedence over a pending
match. A pending candidate past its review deadline cannot be revived by extraction.
