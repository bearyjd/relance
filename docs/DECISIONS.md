# Decisions

One line each, with a reason. Personal values (names, numbers, conversation titles, hostnames) never go here: this repo is public.

## Owner, 2026-12-15

| Topic | Decision |
|---|---|
| Invariant readings R1-R4 (`DESIGN.md`) | accepted |
| Repository | public, AGPL-3.0 |
| First conversations | direct chats and some groups, chosen in Settings after linking |
| LLM | existing Claude and Codex subscriptions, no API keys |
| Web UI access | Tailscale plus password |
| Time zone, digest, quiet hours | UTC, 07:30, 21:00-07:00 |
| Phone | Android |
| ntfy | off until a server is configured |
| VIP list | per-contact toggle, empty at first |
| Knowledge output | vault only, no webhook |
| Retention | bodies 90 days, backups 14 days, items and notes until purged |
| Disappearing messages | ingest and keep (amends invariant 5) |

## Agent

| Decision | Reason |
|---|---|
| Claude primary, Codex fallback in the app | one vendor sees messages unless the other is needed; configurable |
| Vendor CLIs run in an isolated `llm` container | they read untrusted text, so containment must not rest on flags |
| No `codex-review.yml` workflow | the Codex Action needs an API key, and OpenAI says not to use subscription sign-in in public-repo CI; Codex review runs on the build machine instead |
| Existing files in `tests/invariants/` are immutable to CI; new files may be added | simplest rule that cannot be loosened by a subtle edit |
| Scanners run from images pinned by digest, actions by commit SHA | a moved tag cannot change what CI runs |

## Phase 1 ingest reads

- Disabling a conversation hides retained messages and its event history from
  worker reads. Re-enabling lets a reader request retained history again.
  Existing event cursors keep their sequence position.
- A quote keeps author and timestamp only when it resolves to a non-erased
  message already admitted to the same conversation. This avoids persisting
  another conversation's identity or text.

## Phase 1 Signal identity

- Enabling a Signal conversation permits the contact metadata described in
  the identity design. Its accepted messages may update an optional encrypted
  phone observation for the same ACI. A phone observation never identifies a
  contact by itself. Older deliveries leave a newer observation in place.
- Merges retain the empty source contact as the undo destination. Undo moves
  only the identities that merge recorded.

## Phase 1 web UI

- The first browser views use server-rendered HTML forms.
  The enabled conversation list, message view and settings actions need no
  client-side updates, so these pages use no browser scripts.
- Login failures are counted in PostgreSQL since #70. Deployment uses
  a single web worker behind Tailscale Serve. Durable, revocable sessions use
  an HTTP-only secure cookie and all mutation forms carry a CSRF token.

## Phase 1 message retractions

- A retraction can erase an existing message from a subsequently disabled
  conversation. It creates no tombstone for a disabled conversation. The
  event feed still delivers the internal erasure reference so consumers can
  remove outputs they made while the conversation was enabled.
- A reaction removal is the latest reaction state for that author and
  message. It is kept as an inactive row so an older add cannot restore it.

- Incoming admin deletes rely on the pinned signal-cli receive handler, which
  checks the sender's group admin status before publishing an envelope.
  The ingest service accepts no public envelope upload and rejects admin
  deletes in sent sync transcripts. [Pinned receive authorization](https://github.com/AsamK/signal-cli/blob/v0.14.11/lib/src/main/java/org/asamk/signal/manager/helper/IncomingMessageHandler.java#L285).


## Phase 2 owner contact notes

A manual note belongs to the contact record and to an explicitly selected enabled conversation.
The contact ID keeps ownership of manual notes and its VIP flag when identities move between
contacts. Conversation consent controls display, and contact merge and undo only move identities.
A browser write creates a manual note and its vault delivery row in the same transaction. The `vault`
service (#69) writes it out.

## Run of 22 December 2026

| Decision | Reason |
|---|---|
| The webhook sink is not built, and P3-11 is waived for that half | the owner chose vault-only output on 2026-12-15 |
| Extraction dispatch is a fixed `disabled` with no setting | whether text may go to an external provider is still the owner's decision |
| Reviews were done by fresh Claude Opus and Sonnet agents instead of Codex | that is how this run was set up; the brief allows a fresh agent as fallback reviewer |
| A pull request with a high finding after three review rounds waits for the owner (#61, #74) | the brief's stop rule |

## Commands and relay (#58, #62, #66, #70)

| Decision | Reason |
|---|---|
| `today` is 17:00 and `tonight` 20:00; `tomorrow`, weekdays, `Nd`, `Nw` and dates are 07:00 | the grammar names days, not hours |
| Naming today's weekday means a week ahead | "next such day" is the least surprising reading |
| Every command is one line, `note` included | a pasted block must not run |
| Every relay message starts with `Relance: ` | the grammar cannot spell it, so an echo is recognised even after a crash |
| Both directions are at most once | a crash can lose a message but never repeat one |
| The gateway holds the newest 64 self messages in memory | recovery must not depend on which service reconnects first |
| Relative days count from when the message was written | a late delivery must not shift them |
| Stale means not the version the quoted message showed, or changed after a typed command was written | a quote has an exact version to compare, a typed number only a time |
| Commit times come from a deferred trigger that fills `settled_at` | it covers every writer without changing their code |
| A quote-reply whose number is not in the quoted message is refused, and so is a numbered one whose quoted message is unknown | the two references contradict each other, or cannot be checked |
| The relay reaches other schemas only through narrow `SECURITY DEFINER` functions | least privilege: a compromised relay cannot edit text or undo decisions |
| `ignore CONTACT` only leaves that contact out of digests and highlights; sending it again undoes it | the narrowest reading of a verb the design lists without defining |
| `find` searches summaries and counts notes, then links to web search | message text needs the body key, which the relay must not hold |
| Commands: 20 a minute, counted in the transaction that claims them | above normal use, and atomic with replay protection |
| Two login limits, for a browser that signed in before and for everyone else, in fixed rows | addresses behind the proxy cannot be trusted, and per-address rows would grow without limit |

## Highlights (#67, #71)

| Decision | Reason |
|---|---|
| Stale nudge 12:00, candidate batch 17:00, weekly review Sunday 18:00 | the design gave no times; these avoid quiet hours and the digest |
| Stale after 7 days, alerts for asks under 48 hours old, 5 items in the digest, 10 in the weekly review | not specified; kept as defaults in `Rules` |
| A missed daily highlight goes out late the same day, a missed weekly review until the next one | downtime must not skip it |
| An alert deadline means `due_at` is set | `due_hint` can be vague |
| A snoozed item counts as open from its wake time | highlights must not go silent while the worker is down |
| The gateway sends the ntfy ping, asked through `POST /ping`, which takes no input | the relay keeps no way out and never sees the topic URL |
| One ping per pass, only after confirmed sends, never in quiet hours | it means a highlight was posted, and must not delay one |

## Worker, vault and logs (#64, #69, #75)

| Decision | Reason |
|---|---|
| An `fyi` ages out 7 days after its last change, and not while snoozed | otherwise the next run would revert the owner's undo or snooze |
| Scheduled transitions skip rows another transaction holds | the owner's action wins |
| Event collection has no off switch | it also applies erasures |
| The vault is a separate service with its own role | only it mounts the notes, and it can read one only through a claim that rechecks consent |
| Active characters become numeric entities, in the owner's own notes too | some Obsidian plugins match the raw file, and manual notes can hold pasted text |
| A removal always wins over a write, is retried without limit, and runs with knowledge off | deletions must always apply |
| Retention will not remove notes | nobody asked for that deletion |
| Logs hold known event names and checked values, never a message or error text | library and exception text can quote bodies, names or numbers |
| The web service has no `/metrics` | it holds the only published port; Settings shows the counts |
| Database connection limits live in one place, `relance/db/limits.py` | separate copies had drifted apart |

## Providers and labelling (#59, #63)

| Decision | Reason |
|---|---|
| Text is redacted unless `RELANCE_LLM_LOCAL=true`, a loopback address and a model not tagged `cloud` | a local address alone does not prove that a model is local |
| The labelling page needs `RELANCE_LABELLING=true` and its own overlay | it writes message text in the clear |
| A labelled segment is dropped whole when any source is erased, changed or unreadable | a deletion must reach the copy |

## WhatsApp (#60, #65, #68, #72, #76)

| Decision | Reason |
|---|---|
| The date order is settled without asking only when every line fits one order and the dates never go backwards | a wrong guess misdates every message |
| An upload stays in memory in one slot for at most 10 minutes | nothing may reach disk |
| Messages match by participant, time, kind and text, counting copies | exports have no message IDs |
| A "This message was deleted" line erases every stored message of that participant and time that the file no longer shows | deletes propagate, and the export does not say which one it was |
| The same file with other answers about dates or owner is refused | it would add nothing and mislead later imports |
| An imported name belongs to one conversation | the same name in two chats can be two people |
| Merges are suggested on display name only, WhatsApp contact into Signal contact | matching numbers would give the web role access to them, and the Signal identity is the stable one |
| Each side of a suggestion shows a reference and first-seen time from Relance | the sender chooses the name, so it cannot tell people apart |
| `[WA]` is presentation only and marks conversations, items and notes, not people | a person can be on both channels |
| The bridge adapter runs inside ingest and reads rooms by typed ID | no new role, and the web process holds no homeserver token |
| The bridge bot's "Message disappeared" redaction is ignored, from listed bots only | the owner keeps disappearing messages, and nobody else may suppress a delete |
| Bridge user IDs are stored as a keyed digest | they hold phone numbers |
| A bridged room refuses export imports | everything would be stored twice |
