---
title: "A small local model only labels each message, and code builds the items"
author: Bearyjd
date: 2026-12-27
branch: feat/local-model
id: l-0c89eb35
scope: repo
status: active
src: agent
touches:
  - ".env.example"
  - Containerfile.ollama
  - Containerfile.signal-cli
  - README.md
  - compose.llm.gpu.yaml
  - compose.llm.yaml
  - compose.signal-cli.yaml
  - docs/DECISIONS.md
  - docs/DESIGN.md
  - docs/HUMAN_STEPS.md
---

## Decided
A model on this computer (qwen3:8b through Ollama) is the one real model a live deployment may use. It labels every new message; code turns labels and authorship into items and works out dates. Its "done" stays below the confidence that closes an item. The model server joins the worker's internal-only network, so message text cannot leave.
The GPU overlay leaves the model container's root writable, because NVIDIA's container hook writes links into it. The live gateway restarts until signal-cli answers, since it exits at startup otherwise. The reply prompt tells the model to say it will check rather than answer from nothing.

## Tried and ruled out
Asking a 7B or 8B model for the whole extraction answer: it skipped messages, miscopied ids, produced invalid output, and closed items wrongly. A longer prompt with examples helped precision but left recall near a third (qwen2.5), and qwen3 then returned almost nothing.
Read-only root with the NVIDIA CDI device: the hook fails and the container never starts. "Invent no facts" alone in the reply prompt: the model still made up where something was kept.

## Watch out
The prompt and the filter for messages addressed to software were tuned on the synthetic set, so score on text written separately before trusting a number.

In the code: relance/extraction/local.py, compose.llm.yaml, targets in docs/EVAL.md.
podman-compose --dry-run still creates volumes. Podman's lock limit fills up with unnamed volumes and then nothing new starts.

In the code: compose.llm.gpu.yaml, compose.signal.yaml, relance/extraction/local.py REPLY_PROMPT.
