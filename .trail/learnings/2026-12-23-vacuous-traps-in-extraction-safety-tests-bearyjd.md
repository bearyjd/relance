---
title: Vacuous traps in extraction safety tests
author: Bearyjd
date: 2026-12-23
branch: feat/p2-invariant-tests
id: l-f74bda92
scope: repo
status: active
src: agent
touches:
  - tests/integration/test_pipeline_safety_db.py
  - "relance/extraction/materialize.py#_lineage"
  - "relance/knowledge/proposals.py#_replayed"
---

A test that deletes a corrected message passes even with example lineage removed from ProposalWriter.commit, because the message is usually still in the context window and reaches crm.item_dependencies that way. Push it out with more than MAX_CONTEXT filler messages first. Likewise a rerun with FakeLLM cannot show that stage_proposals skips replayed knowledge, because identical text is matched by _match: the second pass has to reword. An owner-obligation test against a hostile model also passes by accident when the requester has two open asks, since rivals only allow a flag. Give the model a lone item, where a clean done claim from the right party does close; a withdrawal only ever sets maybe_done.
