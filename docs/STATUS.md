# Status

**Overnight build, 21 December 2026, 02:19–10:19 UTC.** The isolated runner is blocked on host relay resource limits. Extraction validation, item storage and resolution, knowledge, eval, and UI can proceed against synthetic data without it. A PR merges only after its exact head passes defensive review and all required GitHub checks.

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
| P2 subscription adapters | merged (#29); Claude and Codex event parsing, redaction, result validation, and fallback tested offline |
| P2 isolated runner | draft [#30](https://github.com/bearyjd/relance/pull/30), `needs-human`; third review requires limits on host relay connections |
| P2 extraction validation | merged (#31); 400 synthetic segments, new-message evidence, independent consumers, and bounded retry |
| P2 CRM items | merged (#32); transactional owner state changes and audit events. Proposal persistence, corrections, and automatic resolution are separate work. |
| P2 eval baseline | merged (#33); 400 synthetic segments, baseline comparison, and CI report artifact |
| P2 source redactions | merged (#34); atomic, idempotent redaction of CRM and knowledge from scoped ingest events; durable consumption pending |
| P2 ingest reader | bounded read-only event and message requests, plus current policy for enabled conversations |
| P2 extraction window | draft [#36](https://github.com/bearyjd/relance/pull/36), `needs-human`; final review passed, coverage failed at 84.05% against an 85% floor |
| P2 extraction boundary tests | merged (#37); checks scoped authorization, generic ingest errors, and synthetic evaluation outputs |
| P2 durable extraction queue | merged (#38); atomic cursor, pending work and source redactions. No scheduled dispatcher yet. |
| P2 CRM resolution policy | evidence checks produce an owner review suggestion. Automatic close requires a fresh, explicitly linked source and a write-time revision check. |
| P2 knowledge lifecycle | draft [#40](https://github.com/bearyjd/relance/pull/40), `needs-human`; the final review requires binding exact prompt text and retaining every model-visible source as a privacy dependency |
| P2 CRM browser | merged (#41); owner views, direct citations, revised-state checks and owner actions on the authenticated browser |
| P2 extraction leases | merged (#42); metadata-only claims, retry delays, permission revision checks and token releases |
| P2 encrypted corrections | draft [#44](https://github.com/bearyjd/relance/pull/44), `needs-human`; correction capture needs the actual source revisions that produced the earlier item |
| `main` protection | 11 required checks including `guard` and `eval`, up-to-date branches, linear history, no force push, admins included |
| Release publishing | waits for the owner's approval in the `release` environment |

## Waived

See `reviews/WAIVERS.md`.

## Untested

- `release.yml` has never run; it runs on a `v*` tag.
- The simulator contract passed. The real-daemon read contract and delivery behavior still need the owner to link and test a device.
- The eval baseline covers only synthetic extraction and cannot measure live model quality.
