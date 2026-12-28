---
title: "Signal names an edited message by an edit's time"
author: Bearyjd
date: 2026-12-28
branch: fix/edit-chains
id: l-61d1686f
scope: repo
status: active
src: agent
touches:
  - relance/ingest/store.py
---

Signal Desktop sends a second edit with targetSentTimestamp set to the previous edit's time (getMessageSentTimestamp prefers editMessageTimestamp), so a lookup by the message's own sent time missed later edits and could miss a delete for everyone. Resolve every incoming target (edit, delete, reaction, quote) through ingest.edit_timestamps, and check tombstones against every time of the message. Keep the time even when the edit body is refused (an edit carrying attachments), because a delete can still name it. The links are keyed by author like tombstones, not by message ID, because an edit can arrive before what it names.
