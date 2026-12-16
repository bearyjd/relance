# Decisions

One line each, with a reason. Personal values (names, numbers, conversation titles, hostnames) never go here: this repo is public.

## Owner, 2026-12-15

| Topic | Decision |
|---|---|
| Invariant readings R1-R4 (`DESIGN.md`) | accepted |
| Repository | public, AGPL-3.0 |
| First conversations | direct chats and some groups, chosen in Settings after linking |
| LLM | existing Claude and Codex subscriptions, no API keys |
| Web UI access | Tailscale plus password |
| Time zone, digest, quiet hours | UTC, 07:30, 21:00-07:00 |
| Phone | Android |
| ntfy | off until a server is configured |
| VIP list | per-contact toggle, empty at first |
| Knowledge output | vault only, no webhook |
| Retention | bodies 90 days, backups 14 days, items and notes until purged |
| Disappearing messages | ingest and keep (amends invariant 5) |

## Agent

| Decision | Reason |
|---|---|
| Claude primary, Codex fallback in the app | one vendor sees messages unless the other is needed; configurable |
| Vendor CLIs run in an isolated `llm` container | they read untrusted text, so containment must not rest on flags |
| No `codex-review.yml` workflow | the Codex Action needs an API key, and OpenAI says not to use subscription sign-in in public-repo CI; Codex review runs on the build machine instead |
| Existing files in `tests/invariants/` are immutable to CI; new files may be added | simplest rule that cannot be loosened by a subtle edit |
| Scanners run from images pinned by digest, actions by commit SHA | a moved tag cannot change what CI runs |
