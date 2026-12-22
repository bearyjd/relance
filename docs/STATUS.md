# Status

## December 21 draft follow-up

The owner authorized fixes to the five drafts left by the overnight run. The updated PRs
use the same rule as the original run. Each merge requires a passing defensive review and
green required CI on the exact current PR commit.

All five original drafts have merged. The runner cancellation follow-up
[#50](https://github.com/bearyjd/relance/pull/50) also merged after an offline Podman test
confirmed the named container was absent before the launcher returned.

The knowledge lifecycle [#40](https://github.com/bearyjd/relance/pull/40) merged at `cff8e4a`
after the eighth review passed and every required check succeeded on
`f17f7afe6261d4737af2a25d08d1efa3f31a6072`. Live extraction stays disabled.

A follow-up fixes three of that review's four medium findings: response cleanup under repeated
cancellation, the expiry boundary between suppression and refresh, and quote metadata in expiry
suppression. A second follow-up decides expiry after the candidate row lock, backfills quote
digests for legacy offers whose revision is known, and tests that upgrade. One finding remains open. The database lock cannot guarantee consent at the external
handoff, so do not wire production knowledge dispatch until the handoff has an enforceable
consent boundary or the owner accepts this risk. No subscription transport implements the
submission interface yet.

The owner knowledge review page (`/knowledge`, with saved notes at `/notes`) offers Approve,
Reject, Undo and Edit for each candidate, with its sources and confidence. It renders under the
conversations' consent locks and runs as the restricted web role.

### Remaining Phase 2 work

- **Owner decision before live extraction.** Knowledge dispatch cannot guarantee consent at the
  external handoff (above). Accept the risk, or require an enforceable consent boundary first.
- **Extraction proposal writer.** The CRM writer on the unmerged `feat/p2-proposal-writes`
  branch was never opened as a PR. It stays dormant until extraction is wired, and needs the
  same consent and provenance checks at dispatch and commit.
- **End-to-end extraction smoke (P2-15)** depends on the writer and on wired extraction.
- **Knowledge review page follow-ups** from the review of #55: pagination past 100 rejected
  candidates and saved notes, refusing edits while an erased source awaits redaction, and
  separate refusal messages for edited and erased sources.
- **Eval PR comments (P2-10) already work.** On a pull request from this repository, the eval
  workflow posts its report as a comment after each push, once the eval job passes and writes a
  report. Pushes to `main` and pull requests from forks get no comment. The job compares against
  `eval/baseline.json`, which the guard protects, and `tests/unit/test_eval_baseline.py`
  checks that the command fails on a regression. Each push adds a new comment instead of
  updating one. Workflow files are gate files, so only the owner can change that.

The superseded branches `feat/p2-correction-examples`, `feat/p2-dedupe-policy` and
`feat/p2-queue-policy` are on `main` in a later form and need no PR.

The sections below record the overnight run as it stood at the time.

## Overnight handoff

The 21 December 2026 run started at 02:19 UTC with an eight-hour deadline at 10:19 UTC.
Paseo heartbeat `8b3246b9` was set for 20-minute checks through the deadline. The host passed
preflight and all application tests used synthetic data. Fourteen Phase 2 PRs merged during the
run. PR #29 merged earlier at 02:16 UTC and was the starting point. The provider sandbox used
fictional credentials and an offline relay. Live provider dispatch and the production extraction
writer remain disabled.

The CRM checks item and citation revisions on owner actions. The synthetic eval job is now a
required check. GitHub returned no open issues. Older repository setup and dependency PRs #13,
#15, #17 and #21 were outside the overnight Phase 2 scope. The draft PRs below track the
remaining overnight work.

- [Runner PR #30](https://github.com/bearyjd/relance/pull/30) remained a draft after three reviews.
  The host relay needs both per-run and global limits before real subscription credentials are used.
- [Window PR #36](https://github.com/bearyjd/relance/pull/36) passed defensive review on
  `1f18a8e`. Its required unit job measured 84.05% coverage against the 85% floor. The branch
  needs a fresh review after any coverage changes.
- [Knowledge PR #40](https://github.com/bearyjd/relance/pull/40) remained a draft after the third
  review. It needs an exact binding between the captured input and declared source revisions.
  Derivative approval and erasure must follow the full set of model-visible sources, including
  inputs that were omitted from citations. PR #43 provides independent storage and redaction for
  those dependencies. Preserve that history through refresh.
- [Feedback PR #44](https://github.com/bearyjd/relance/pull/44) remained a draft after the
  third review. Feedback capture records current source revisions and erases stale excerpts, but
  needs the revisions that produced the item to avoid attaching newer evidence to an older classification.

- [Search hardening PR #47](https://github.com/bearyjd/relance/pull/47) remained a draft after
  the third review. The local suite and all required GitHub checks passed on the reviewed head.
  The final review withheld approval and identified
  follow-up work on DNS during connection setup and the coverage of failures between scan batches.
  The owner search in PR #45 is already merged and retains its final consent and erasure recheck.

Local branches contain the proposal writer and knowledge review UI exercised with fixtures. A
production writer still needs current-consent checks, verified input provenance at dispatch and commit, and an
atomic acknowledgement with its derivative writes. Further review rounds on the blocked PRs need
the owner's authorization before they continue. End-to-end extraction smoke, automatic resolution
and correction use in subsequent prompts depend on that work. The eval check publishes an artifact.
The remaining Phase 2 work has dependency and review blockers. The heartbeat remains scheduled through the eight-hour deadline.


The merge rule remains in force. Merge only when defensive review passes and all GitHub-required
checks pass on the same current PR commit. Check both again before merging if the head changes.
This handoff follows the same rule, with GitHub CI running after the reviewed commit is published.

### Overnight merges and reviewed heads

For each PR below, the passing review SHA matches GitHub's recorded PR head. The run checked
the required CI before each merge. The pull request records the final review and GitHub retains
the check results.

| PR | Reviewed head | Squash commit |
|---|---|---|
| [#31](https://github.com/bearyjd/relance/pull/31) | `189aded404` | `6ec1992745` |
| [#32](https://github.com/bearyjd/relance/pull/32) | `623bd8795f` | `aaa97b05fa` |
| [#33](https://github.com/bearyjd/relance/pull/33) | `3036e10010` | `613a7b5340` |
| [#34](https://github.com/bearyjd/relance/pull/34) | `89021b69ef` | `ad43427095` |
| [#35](https://github.com/bearyjd/relance/pull/35) | `39638fdebe` | `bdfabaed28` |
| [#37](https://github.com/bearyjd/relance/pull/37) | `e998bc34e2` | `5bd1bf1b1d` |
| [#38](https://github.com/bearyjd/relance/pull/38) | `d61704c045` | `e8ddb1f74c` |
| [#39](https://github.com/bearyjd/relance/pull/39) | `73098d2b4a` | `19ff7fc133` |
| [#41](https://github.com/bearyjd/relance/pull/41) | `ed47283540` | `a3c12a4015` |
| [#42](https://github.com/bearyjd/relance/pull/42) | `5130265322` | `368f1d5926` |
| [#43](https://github.com/bearyjd/relance/pull/43) | `b530f2ecd1` | `b398cc0458` |
| [#45](https://github.com/bearyjd/relance/pull/45) | `80fbd7b2ba` | `8d9d128b32` |
| [#46](https://github.com/bearyjd/relance/pull/46) | `88633d9511` | `3ad826f474` |
| [#48](https://github.com/bearyjd/relance/pull/48) | `1a73d10e42` | `b1846140dd` |

## Project status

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
| P1 PR 10, deployment and link health | merged (#27); Compose replay and live-mode startup account verification tested with the simulator |
| P2 redaction | offline helper and synthetic tests; live provider dispatch pending |
| P2 subscription adapters | merged (#29); Claude and Codex event parsing, redaction, result validation, and fallback tested offline |
| P2 isolated runner | [#30](https://github.com/bearyjd/relance/pull/30) merged with per-run and host-process relay limits and verified sandbox checks |
| P2 extraction validation | merged (#31); 400 synthetic segments, new-message evidence, independent consumers, and bounded retry |
| P2 CRM items | merged (#32); transactional owner state changes and audit events. Proposal persistence, corrections, and automatic resolution are separate work. |
| P2 eval baseline | merged (#33); 400 synthetic segments, baseline comparison, and CI report artifact |
| P2 source redactions | merged (#34); atomic, idempotent redaction of CRM and knowledge from scoped ingest events; the queue in #38 consumes these events |
| P2 ingest reader | merged (#35); bounded read-only event and message requests, plus current policy for enabled conversations |
| P2 extraction window | [#36](https://github.com/bearyjd/relance/pull/36) merged with a scoped snapshot, explicit oversized-source results, tighter quote checks, and bounded optional context |
| P2 extraction boundary tests | merged (#37); checks scoped authorization, generic ingest errors, and synthetic evaluation outputs |
| P2 durable extraction queue | merged (#38); atomic cursor, pending work and source redactions. No scheduled dispatcher yet. |
| P2 CRM resolution policy | merged (#39); evidence checks produce an owner review suggestion. Automatic close requires a fresh, explicitly linked source and a write-time revision check. |
| P2 knowledge lifecycle | draft [#40](https://github.com/bearyjd/relance/pull/40), `needs-human`; all required CI passed and round four blocks on verifying consent and source revisions at provider handoff |
| P2 owner CRM views | merged (#41); scoped citation access and stale item or evidence rejection |
| P2 queue leases | merged (#42); metadata-only claims and token releases with durable retries |
| P2 privacy dependencies | merged (#43); an uncited source erasure hides and redacts affected derivatives |
| P2 encrypted corrections | [#44](https://github.com/bearyjd/relance/pull/44) merged with encrypted feedback limited to the original classification revisions |
| P2 private search | merged (#45); scoped text and message search, with a real synthetic erasure regression |
| P2 redaction regression | merged (#46); deterministic check that the full synthetic phone span is replaced and the adjacent date is preserved |
| P2 search hardening | [#47](https://github.com/bearyjd/relance/pull/47) merged with consent checked before each decrypted batch, bounded connection setup for Compose, and a ciphertext size limit |
| P2 contact pages | merged (#48); private contact and CRM links, scoped manual notes, VIP controls, and atomic vault queue writes |
| `main` protection | 11 required checks including `guard` and `eval`, up-to-date branches, linear history, no force push, admins included |
| Release publishing | waits for the owner's approval in the `release` environment |

## Waived

See `reviews/WAIVERS.md`.

## Untested

- `release.yml` has never run; it runs on a `v*` tag.
- The simulator contract passed. The real-daemon read contract and delivery behavior still need the owner to link and test a device.
- The eval baseline covers only synthetic extraction and cannot measure live model quality.
