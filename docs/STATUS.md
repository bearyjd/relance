# Status

**Autonomous build: not started.** It waits for the owner to say "Plan approved".

| Item | State |
|---|---|
| Phase 0 design and PRPs | merged (#1) |
| P1 PR 1, CI and guards | merged (#2); its last round of review fixes was never re-reviewed, see `reviews/feat-p1-ci-and-guards-disposition.md` |
| `main` protection | applied 2026-12-16: 10 required checks, up-to-date branches, linear history, no force push, admins included |
| Release publishing | waits for the owner's approval in the `release` environment |

## Waived

See `reviews/WAIVERS.md`.

## Untested

- `release.yml` has never run; it runs on a `v*` tag.
- `guard.yml` now runs on `pull_request`; see `reviews/WAIVERS.md`. It has not yet passed on a real pull request.
- The eval comment job has nothing to post until P2.
