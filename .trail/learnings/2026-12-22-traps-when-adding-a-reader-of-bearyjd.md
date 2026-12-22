---
title: Traps when adding a reader of an outside network
author: Bearyjd
date: 2026-12-22
branch: feat/p4-bridge-adapter
id: l-635f2eee
scope: repo
status: active
src: agent
touches:
  - relance/ingest/matrix.py
  - relance/deploy.py
  - tests/invariants/test_no_other_channel_send.py
  - relance/ingest/matrix_store.py
  - relance/ingest/matrix_events.py
  - "relance/ingest/store.py#append_event"
---

The frozen send-path invariant fails on any string in relance/deploy.py that names matrix or whatsapp, because deploy.py starts programs: that is why the bridge tables are ingest.bridge_events and ingest.bridge_cursor, not matrix_*. The same test allows reads only through direct GET calls and no network-writing attribute names, so the Matrix guard is an httpx event hook (only_reads), not a wrapping transport, which would need handle_async_request. docs/SCHEMA.sql must stay byte-identical to the 0001 migration, so new tables are not added there.
append_event takes one advisory lock for all ingest writers and keeps it to commit, so MatrixStore.apply writes BATCH events per transaction: one transaction per catch-up cancelled concurrent Signal writes at their 5 s statement_timeout, and delivery from signal-cli is at most once, so they were lost. Any new bulk writer must do the same or insert its events last, as ingest.web_import_messages does. Also: relance.logs drops the message of a plain LOGGER call, so a new warning needs log_event and an entry in EVENTS.
A bridge can use a redaction for something other than a delete: mautrix bridgev2 enforces a disappearing timer by having its bot redact with reason "Message disappeared", which must be ignored because invariant 5 keeps those messages. Delete for me looks like any other bot redaction, so it is not told apart.
