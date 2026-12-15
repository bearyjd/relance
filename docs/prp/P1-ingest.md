# P1: Ingest

Read with `../BUILD_BRIEF.md` (process rules), `../DESIGN.md`, `../DECISIONS.md` when present.

## Scope
CI and guards, test doubles, schema and migrations, gateway, default-deny ingest, message types, deletes, identity, minimal web UI, link health, link runbook.

## Non-goals
Extraction, items, highlights, commands, WhatsApp, purge UI. No real Signal account.

## Acceptance criteria
- [ ] P1-01 `make check` runs lint, types, unit, integration against fake-signal and `tests/invariants/`, and passes on a clean clone with no network keys.
- [ ] P1-02 `guard.yml` fails a probe PR that deletes, skips or xfails an invariant test, lowers the coverage floor or baseline, or changes workflows together with other code. It does not execute PR code.
- [ ] P1-03 The no-real-data check fails on a non-reserved phone number, a signal-cli data directory or a `.env` file, and passes on the repo.
- [ ] P1-04 fake-signal replays every envelope kind in DESIGN Q1 and Q2 plus link-state changes; `docs/signal-cli-contract.md` pins v0.14.11; contract tests run against `SIGNAL_CLI_SOCKET` when set.
- [ ] P1-05 The corpus generator is byte-identical for the same seed: ≥ 3,000 messages, about 40 fictional contacts and groups, planted ground truth, adversarial cases.
- [ ] P1-06 No gateway input can produce a JSON-RPC call with `recipient`, `groupId` or `username`, or a method outside the allowlist (property test).
- [ ] P1-07 After replaying the corpus with a partial allowlist, canary strings from non-enabled conversations appear in no table, log or file.
- [ ] P1-08 A quote in an enabled chat of a message from a non-enabled group stores no quoted text.
- [ ] P1-09 Each row of the DESIGN Q2 table has a test.
- [ ] P1-10 Remote delete and admin delete erase the body, including delete-before-message. A disappearing message is still stored after its timer.
- [ ] P1-11 Bodies and filenames are unreadable in a raw database dump.
- [ ] P1-12 A new number on a known ACI updates one contact; a known number on a new ACI does not merge; merge then undo restores the start state.
- [ ] P1-13 Web: every state change needs a session and CSRF token; unknown Host is rejected; non-enabled names are listed but not stored.
- [ ] P1-14 Silence or an authorisation error from fake-signal raises one contentless ntfy alert.
- [ ] P1-15 When ingest or Postgres is down the gateway unsubscribes, and resumes afterwards.
- [ ] P1-16 `podman compose up` brings the stack up against fake-signal with only the UI published, on loopback.

## PRs
1. `ci-and-guards`: skeleton, Makefile, `ci.yml`, `security.yml`, `eval.yml` (reports "no baseline"), `guard.yml`, `release.yml`, Dependabot, no-real-data check, `.env.example`, AGPL licence, repo settings via `gh`.
2. `fake-signal` + contract tests and document.
3. `corpus` + `FakeLLM` behind the provider interface.
4. `schema`: Alembic migrations, body crypto.
5. `gateway` + invariant 1 tests.
6. `ingest-allowlist` + read API, events, invariant 2 tests.
7. `message-types` + deletes, invariant 5 (messages).
8. `identity`.
9. `web-minimal`: auth, conversations, messages, allowlist settings.
10. `health-and-runbook`: ntfy, compose, link runbook (QR).

## Risks
- fake-signal encodes our reading of signal-cli. Contract tests are the only check against reality, and only you can run them.
- At-most-once delivery (DESIGN).
- Workflows cannot change in the same PR as code, so workflows call `make` targets that later PRs extend.
