---
title: "A container limited to some of the server's processors must tell Ollama how many threads to use"
author: Bearyjd
date: 2026-12-28
branch: fix/small-server
id: l-c1bf824d
scope: repo
status: active
src: agent
touches:
  - compose.signal-cli.yaml
  - relance/extraction/http_providers.py
  - relance/extraction/local.py
  - tests/unit/test_compose_hardening.py
  - tests/unit/test_local_model.py
---

## Decided
A local model reading asks for at most six threads, fewer when the process may use fewer processors, and a reply asks for the same context and threads so the model is not loaded twice. Containers are run with Docker on the server.

## Tried and ruled out
Ollama's default on a Proxmox container with 8 of 20 threads: it started 14, and every reading passed the 150 s limit. Podman 5.4.2 from Debian 13 fails to start the stack with "generating dependency graph"; Docker 26 starts it. A depends_on for another file's service in compose.signal-cli.yaml: podman-compose accepts it, Docker refuses the file on its own.

## Watch out
Test on the real target: a fast laptop hid all three.

In the code: relance/extraction/local.py THREADS, compose.signal-cli.yaml.
