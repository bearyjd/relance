---
title: Extending follow-up functions and adding the home lanes
author: Bearyjd
date: 2026-12-31
branch: feat/lanes
id: l-153e400a
scope: repo
status: active
src: agent
touches:
  - relance/web/contacts.py
---

Migration 0040 revises crm.follow_people and crm.shown_profile by replacing exact pieces of their source (pg_get_functiondef), because their return types cannot change under CREATE OR REPLACE; the reply put off with Later is therefore a separate crm.follow_snoozed() that the relay and web both read. test_session_time_zone_db fails any function with a calendar interval such as '90 days': write hours. test_docs wants the newest revision in docs/STATUS.md and docs/HUMAN_STEPS.md, and test_relay_db pins every function the relay may run. A writer that creates a profile row must call crm.own_profile first, or fields shown from a merged record are lost.
