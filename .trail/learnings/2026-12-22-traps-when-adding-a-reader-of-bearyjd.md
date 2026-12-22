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
---

The frozen send-path invariant fails on any string in relance/deploy.py that names matrix or whatsapp, because deploy.py starts programs: that is why the bridge tables are ingest.bridge_events and ingest.bridge_cursor, not matrix_*. The same test allows reads only through direct GET calls and no network-writing attribute names, so the Matrix guard is an httpx event hook (only_reads), not a wrapping transport, which would need handle_async_request. docs/SCHEMA.sql must stay byte-identical to the 0001 migration, so new tables are not added there.
