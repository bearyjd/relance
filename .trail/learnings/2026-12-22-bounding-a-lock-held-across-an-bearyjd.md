---
title: Bounding a lock held across an async provider call
author: Bearyjd
date: 2026-12-22
branch: feat/p2-knowledge-lifecycle
id: l-9fadacd3
scope: repo
status: active
src: agent
touches:
  - relance/knowledge/proposals.py
---

asyncio.timeout() around a provider call cannot bound how long propose() holds the conversation lock, because cancellation is cooperative: a transport can delay or swallow it and still send or return late. Review rejected that twice. The lock is now released via SubmissionPermit (a send that refuses once closed or expired) plus asyncio.wait, which never waits for the cancelled task, with PostgreSQL's idle_in_transaction_session_timeout as the backstop for a stalled event loop. Any real transport must send through permit.send with a non-blocking write.
