# Status

**Autonomous build: Phase 2 offline redaction has started.** The Phase 1 gateway startup fix passed its authorized follow-up review in [PR #27](https://github.com/bearyjd/relance/pull/27).

| Item | State |
|---|---|
| Phase 0 design and PRPs | merged (#1) |
| P1 PR 1, CI and guards | merged (#2); its last round of review fixes was never re-reviewed, see `reviews/feat-p1-ci-and-guards-disposition.md` |
| P1 PR 2, Signal simulator | merged (#18); socket integration tested with fictional data |
| P1 PR 3, synthetic corpus and FakeLLM | merged (#19); offline extraction exercised across 400 labelled segments |
| P1 PR 4, database migrations | merged (#20); repeated and concurrent migrations tested against PostgreSQL |
| P1 PR 5, Signal gateway | merged (#22); strict JSON decoding and routing review completed |
| P1 PR 6, allowlisted text ingest | merged (#23); synthetic corpus replay verified |
| P1 PR 7, message types | merged (#24); simulated message handling and PostgreSQL cutover verified |
| P1 PR 8, Signal identity | merged (#25); encrypted number observations, merge and undo verified |
| P1 PR 9, browser | merged (#26); owner authentication and settings tested against synthetic input and Postgres |
| P1 PR 10, deployment and link health | #27; Compose replay and live-mode startup account verification tested with the simulator |
| P2 redaction | offline helper and fictional test cases; provider integration pending |
| P2 subscription adapters | Claude and Codex event parsing, redaction, result validation, and fallback tested offline; isolated CLI runner pending |
| `main` protection | applied 2026-12-16: 10 required checks including `guard`, up-to-date branches, linear history, no force push, admins included |
| Release publishing | waits for the owner's approval in the `release` environment |

## Waived

See `reviews/WAIVERS.md`.

## Untested

- `release.yml` has never run; it runs on a `v*` tag.
- The simulator contract passed. The real-daemon read contract and delivery behavior still need the owner to link and test a device.
- The eval comment job has nothing to post until P2.
