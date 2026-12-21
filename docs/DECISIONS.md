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
- The browser login limits failures in a single web process. Deployment uses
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
A browser write creates a manual note and its vault delivery row in the same transaction. The vault
worker is part of Phase 3.
