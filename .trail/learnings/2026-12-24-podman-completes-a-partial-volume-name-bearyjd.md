---
title: podman completes a partial volume name
author: Bearyjd
date: 2026-12-24
branch: feat/p5-vault-volume
id: l-f0c65466
scope: repo
status: active
src: agent
touches:
  - compose.yaml
  - tests/unit/test_compose_hardening.py
---

Never name a Compose volume so that it starts another volume's name (the notes volume was called vault beside vault-db), because podman 5.7 finds volumes by the start of the name: podman-compose 1.5.0 then takes the short one as existing, creates it without the project label, and down -v leaves it on disk. The same completion makes 'podman volume rm' of an absent name remove the longer volume, so guard removals with 'podman volume exists', which is exact.
