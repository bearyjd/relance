# Status

**Autonomous build: Phase 1 is blocked at integration.** Draft #24 needs
an owner decision after the fourth defensive review flagged a mixed-version
ingest rollout hazard. An older writer can re-admit a message covered by a
new writer's delete tombstone. Compose and link-health integration remain pending.

| Item | State |
|---|---|
| Phase 0 design and PRPs | merged (#1) |
| P1 PR 1, CI and guards | merged (#2); its last round of review fixes was never re-reviewed, see `reviews/feat-p1-ci-and-guards-disposition.md` |
| P1 PR 2, Signal simulator | merged (#18); socket integration tested with fictional data |
| P1 PR 3, synthetic corpus and FakeLLM | merged (#19); offline extraction exercised across 400 labelled segments |
| P1 PR 4, database migrations | merged (#20); repeated and concurrent migrations tested against PostgreSQL |
| P1 PR 5, Signal gateway | merged (#22); strict JSON decoding and routing review completed |
| P1 PR 6, allowlisted text ingest | merged (#23); synthetic corpus replay verified |
| P1 PR 7, message types | draft (#24); reaction finding fixed, mixed-version writer rollout requires review |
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
