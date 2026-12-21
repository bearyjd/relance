# Status

**Autonomous build: Phase 1 is blocked at integration.** Drafts #22 and #24
need an owner decision after three review rounds. The gateway review flagged
ambiguous JSON keys before routing. The message-type review flagged unvalidated
reaction text in plaintext storage. The remaining Phase 1 compose and link
health integration depends on resolving these findings.

| Item | State |
|---|---|
| Phase 0 design and PRPs | merged (#1) |
| P1 PR 1, CI and guards | merged (#2); its last round of review fixes was never re-reviewed, see `reviews/feat-p1-ci-and-guards-disposition.md` |
| P1 PR 2, Signal simulator | merged (#18); socket integration tested with fictional data |
| P1 PR 3, synthetic corpus and FakeLLM | merged (#19); offline extraction exercised across 400 labelled segments |
| P1 PR 4, database migrations | merged (#20); repeated and concurrent migrations tested against PostgreSQL |
| P1 PR 5, Signal gateway | draft (#22), needs owner review after the third review flagged ambiguous duplicate JSON keys |
| P1 PR 6, allowlisted text ingest | merged (#23); synthetic corpus replay verified |
| P1 PR 7, message types | draft (#24), needs owner review after the third review flagged plaintext reaction text |
| P1 PR 8, Signal identity | merged (#25); encrypted number observations, merge and undo verified |
| P1 PR 9, browser | owner authentication and settings tested against synthetic input and Postgres |
| `main` protection | applied 2026-12-16: 10 required checks including `guard`, up-to-date branches, linear history, no force push, admins included |
| Release publishing | waits for the owner's approval in the `release` environment |

## Waived

See `reviews/WAIVERS.md`.

## Untested

- `release.yml` has never run; it runs on a `v*` tag.
- The simulator contract passed. The real-daemon read contract and delivery behavior still need the owner to link and test a device.
- The eval comment job has nothing to post until P2.
