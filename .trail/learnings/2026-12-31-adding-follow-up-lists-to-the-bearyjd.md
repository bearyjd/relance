---
title: Adding follow-up lists to the digest
author: Bearyjd
date: 2026-12-31
branch: feat/followups
id: l-ae8b01ec
scope: repo
status: active
src: agent
touches:
  - relance/relay/store.py
---

The people in the daily digest are passed beside store.Snapshot, not inside it, because the frozen invariant tests/invariants/test_highlights_hold_no_message_text.py pins Snapshot's fields. FollowUps holds names, tiers and dates only, and its own unit test pins that. A waiting person alone now makes a digest, so a test expecting a silent digest has to skip them first. In PL/pgSQL never name a record 'found': it shadows FOUND and IF NOT FOUND fails at run time only.
