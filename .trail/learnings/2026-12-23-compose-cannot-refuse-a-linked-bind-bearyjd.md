---
title: Compose cannot refuse a linked bind source
author: Bearyjd
date: 2026-12-23
branch: feat/p4-p5-followups
id: l-ede5931f
scope: repo
status: active
src: agent
touches:
  - compose.labelling.yaml
  - docs/HUMAN_STEPS.md
  - relance/web/label_file.py
---

podman-compose 1.5.0 realpaths every bind source itself, so podman's no-dereference mount option never sees the link, and its service_completed_successfully waits for the container to stop without reading the exit code, so a guard service cannot block web. That is why compose.labelling.yaml mounts ./data: a linked data/eval stays a link inside and LabelFile refuses it, and a link at data is stopped only by the shell check in docs/HUMAN_STEPS.md.
