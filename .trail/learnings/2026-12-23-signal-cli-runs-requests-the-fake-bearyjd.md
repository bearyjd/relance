---
title: signal-cli runs requests the fake ignores
author: Bearyjd
date: 2026-12-23
branch: feat/p3-demo
id: l-78c590e7
scope: repo
status: active
src: agent
touches:
  - "tools/fake-signal/server.py#record"
  - "tools/fake-signal/phone.py#to_self"
---

An audit of what reached signal-cli has to record in Connection.handle, before the id and shape checks, not in dispatch: v0.14.11 JsonRpcReader runs a request without an id and every member of a batch, only the response is dropped. The fake runs neither, so recording at dispatch passed the demo audit while a real daemon would have delivered.
