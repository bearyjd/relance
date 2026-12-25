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

podman-compose 1.5.0 realpaths every bind source itself, so podman's no-dereference mount option never sees the link, and its service_completed_successfully waits for the container to stop without reading the exit code, so a guard service cannot block web. That is why compose.labelling.yaml mounts ./data, so a linked data/eval stays a link inside, and also mounts its own file read-only: a link at data is followed, and LabelFile refuses it because the two mount sources in /proc/self/mountinfo are then not side by side. One thing remains outside the app's reach: for a dangling link at data, podman-compose itself creates an empty folder at the target (os.makedirs).
