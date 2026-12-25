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

## Owner, 2026-12-23

| Topic | Decision |
|---|---|
| Withdrawals (P2-04, #88) | no withdrawal the model reports closes an item by itself; it sets "maybe done" and the owner decides |
| Review rounds | three extra rounds each for #61 and #74; both have merged |

## Owner, 2026-12-24

| Topic | Decision |
|---|---|
| Review rounds | up to three extra rounds for #80, which has merged |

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

## Run of 22 to 24 December 2026

| Decision | Reason |
|---|---|
| The webhook sink is not built, and P3-11 is waived for that half | the owner chose vault-only output on 2026-12-15 |
| Extraction runs only in the simulator, with the in-process `FakeLLM`; a live deployment with the setting refuses to start (#82) | whether text may go to an external provider is still the owner's decision |
| Reviews were done by fresh Claude agents instead of Codex | that is how this run was set up; the brief allows a fresh agent as fallback reviewer |
| A pull request with a high finding after three review rounds waits for the owner. #95 still does; #61, #74 and #80 did until they merged | the brief's stop rule |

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

## Extraction and items (#61, #82, #85, #87, #88)

| Decision | Reason |
|---|---|
| The worker gets the extraction rights and the field key only with `compose.extraction.yaml`; migrating without it revokes the rights | least privilege |
| Results, their sources and the acknowledgement of the work commit in one transaction | nothing is applied in part, and no message is lost |
| Everything the model saw counts as a source for erasure, cited or not | the text may rest on it |
| Closing needs confidence of 0.8, the right author, evidence newer than the request and the owner's last word, and no other item it could mean | a wrong close loses a request silently |
| A reply whose quoted message was erased or never stored is marked `quote_lost` | it must not look like one that quotes nothing |
| When in doubt, a second visible item is kept | a duplicate is better than a hidden request |
| Items the owner dismissed or finished block repeats from the same messages; items the pipeline closed do not | the repeat may show that closing was wrong |
| A full answer is not stored: the batch is halved and asked again | it may be cut off |
| Corrections stay in their conversation and count only while the item shows that decision | real text must not cross prompts, and an undone decision must not teach |
| Only an open `fyi` ages out, not a snoozed one | STATE_MACHINES.md draws no such step |
| Still open clears "maybe done", on the web only | without it the owner could only close or dismiss the item; a new command would widen the grammar |

## Item rules and order of Today (#94, #96)

| Decision | Reason |
|---|---|
| Both item rules run in the transaction that collects events, through two functions that take only IDs | each event counts once, and the worker needs no new table right |
| Removing the reaction leaves a mark that is already set | the mark may also rest on a message; Still open clears it |
| Only an `ask` is marked, by 👍 in any skin tone, ✅ or ✔️ | a thumbs up seldom answers a question |
| A reaction older than an edit, or than the owner's last Still open, undo or reopen, does not count | it answered other text or an earlier state |
| Voice note items stay out of model prompts | they hold a name the sender chose, and prompts name nobody |
| The score is worked out when Today is read, and `crm.items.score` stays unused | it changes with time, VIP marks and edits, so a stored value would go stale |
| Today reads every open item and is cut after sorting | an urgent new item must not fall behind older ones |
| The digest and the other highlights do not use the score | the brief wants the digest oldest first, with what is due today on top |

## Drafts and demo (#84, #86)

| Decision | Reason |
|---|---|
| `draft N` answers at once, and the draft follows as a second message | a slow worker must not block commands |
| The draft waits unencrypted in an unlogged table and is deleted before it is sent | the relay must not hold the field key |
| Any change to the item, its messages or consent, or 5 minutes, ends a request | a draft must not outlive what it rests on |
| Only the messages the item cites reach the model | a change to any of them can then end the request |
| `demo.sh` sits at the repository root | the send-path check allows only files it can read under `scripts/` |
| The simulator records every request that could deliver something, refused ones too | the demo can show that nothing went to anyone else |

## Highlights (#67, #71, #78, #89)

| Decision | Reason |
|---|---|
| Stale nudge 12:00, candidate batch 17:00, weekly review Sunday 18:00 | the design gave no times; these avoid quiet hours and the digest |
| Stale after 7 days, alerts for asks under 48 hours old, 5 items in the digest, 10 in the weekly review | not specified; kept as defaults in `Rules` |
| A missed daily highlight goes out late the same day, a missed weekly review until the next one | downtime must not skip it |
| An alert deadline means `due_at` is set | `due_hint` can be vague |
| A snoozed item counts as open from its wake time | highlights must not go silent while the worker is down |
| The gateway sends the ntfy ping, asked through `POST /ping`, which takes no input | the relay keeps no way out and never sees the topic URL |
| One ping per pass, only after confirmed sends, never in quiet hours | it means a highlight was posted, and must not delay one |
| A candidate whose source was edited is left out | the sender may have edited that text away |
| Highlights, command answers and drafts share one rule for links; email addresses become `[link]` too | two rules had drifted apart |

## Worker, vault and logs (#64, #69, #75)

| Decision | Reason |
|---|---|
| An `fyi` ages out 7 days after its last change, and not while snoozed | otherwise the next run would revert the owner's undo or snooze |
| Scheduled transitions skip rows another transaction holds | the owner's action wins |
| Event collection has no off switch | it also applies erasures |
| The vault is a separate service with its own role | only it mounts the notes, and it can read one only through a claim that rechecks consent |
| Active characters become numeric entities, in the owner's own notes too | some Obsidian plugins match the raw file, and manual notes can hold pasted text |
| A removal always wins over a write, is retried without limit, and runs with knowledge off | deletions must always apply |
| Retention does not remove notes | nobody asked for that deletion |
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

## Purge, retention and backups (#74, #79, #90, #91)

| Decision | Reason |
|---|---|
| The 90 days count from when Relance stored the message, not from when it was sent | the sender chooses the sent time, and an import would be erased at once |
| Retention has no off switch, and an invalid value stops the worker | failing at the start is safer than keeping or erasing text by mistake |
| Expiry erases the text and keeps items, notes and candidates | the sender did not ask for a deletion |
| A purge runs in database functions, in small committed steps | no role gains a right to delete messages, and a restart resumes |
| A one-to-one chat goes whole, unless someone else wrote there | half of a private exchange would remain |
| The owner confirms exactly the scope shown; a changed scope is refused | a merge may have happened meanwhile |
| Two IDs of a person whose reaction was lost are kept in `ingest.former_reactors` | a purge of the conversation must still find them |
| A backup holds rows only, no SQL | anyone with the public key can write a file that decrypts |
| A restored copy is isolated, with every conversation disabled, until the owner releases it | deletions made after the backup are back in it |
| Backups are named by a random database ID | an empty database must not rotate away the backups of a lost one |

## Audit log (#80)

| Decision | Reason |
|---|---|
| Every database function has `search_path = pg_catalog, pg_temp`, set by migration 0031 on all existing ones, helpers included | without `pg_temp` in the list PostgreSQL looks there first, so a planted type ran a service's code as the database owner |
| A test reads the setting of every function from the catalogue | a later migration that leaves it out must fail |
| An entry is written in the transaction of its action, a purge request inside the database function | neither can exist without the other |
| Constraints allow a fixed list of actions, a random ID, and named counts or flags | a free field could hold a name or a number |
| Entries outlive a purge, by ID only | the log should show that a purge was asked for |
| The relay can only record a verb, and no service can write, change or delete a row directly | least privilege |
| At most 20 failed sign-ins a day for known browsers, 20 for all others, and the newest 1,000 are kept | strangers can cause them, and must not fill the table or push out real ones |

## Containers (#81, #91, #97)

| Decision | Reason |
|---|---|
| Every exception to the hardening is listed in the test with its exact mount and reason | a new service or setting fails until someone looks at it |
| Memory limits: 1 GiB for `web`, and for `ingest` with the bridge | the largest export and a long bridge gap came close to 512 MiB |
| The notes volume is called `notes`, and moving old notes is a documented command, not code | podman takes `vault` for `vault-db`; a one-time step does not justify a service that mounts both |
