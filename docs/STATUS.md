# Status

**Autonomous build: not started.** It waits for the owner to say "Plan approved".

| Item | State |
|---|---|
| Phase 0 design and PRPs | PR #1, open for the owner to merge |
| P1 PR 1, CI and guards | PR #2, stacked on #1, **needs-human**: see `reviews/feat-p1-ci-and-guards-disposition.md` |
| Branch protection and auto-merge | not applied; run `ci/protect-main.sh` after both PRs are merged |

## Waived

See `reviews/WAIVERS.md`.

## Untested

- `release.yml` has never run; it runs on a `v*` tag.
- `guard.yml` cannot run until it is on `main`. Its logic is unit-tested; the workflow is not.
- The eval comment job has nothing to post until P2.
- `eval.yml` only reports that there is no baseline yet.
