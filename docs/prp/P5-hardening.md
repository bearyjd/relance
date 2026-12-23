# P5: Hardening

## Scope
Purge, retention, audit log, backups and restore, metrics and health, structured logs, rate limits, compose hardening, labelling UI, upgrade notes, docs.

## Non-goals
Multi-user, high availability, public exposure.

## Acceptance criteria
A ticked criterion names the test on `main` that proves it. An open one gives the reason.

- [ ] P5-01 Invariant 6: after purging a contact or conversation, no canary remains in any table (decrypted), the vault or the fake webhook. The test enumerates tables dynamically.
  - Open: Not on `main`. PR #74 is blocked by two high findings, one of them about bridged one-to-one rooms.
- [ ] P5-02 A purge interrupted midway completes on restart.
  - Open: Not on `main`; part of PR #74.
- [ ] P5-03 Retention erases bodies after the configured days and keeps items and notes.
  - Open: Not built; it depends on the purge work in PR #74. **Bodies are kept without limit until then.**
- [ ] P5-04 Backup is `age`-encrypted, restore into an empty database passes the smoke test, and old backups are removed after 14 days.
  - Open: Not built; it depends on PR #74. HUMAN_STEPS.md has a manual, unencrypted copy command, and no tested restore.
- [x] P5-05 Logs from a full corpus run contain no body, name or number.
  - Test: `tests/integration/test_observability_db.py`: `test_a_corpus_run_with_failures_logs_no_body_name_or_number`; `tests/smoke/check_zz_observability.sh`. signal-cli's own log is outside Relance.
- [x] P5-06 Health and metrics endpoints expose counts and states only.
  - Test: `tests/unit/test_observability_routes.py`: `test_worker_metrics_count_queued_and_failed_segments`, `test_vault_metrics_count_deliveries`, `test_ingest_metrics_give_the_last_event_age`, `test_relay_metrics_report_stopped_tasks`, `test_gateway_reports_only_the_link_state`.
- [x] P5-07 Login and command rate limits hold.
  - Test: `tests/integration/test_rate_limits_db.py`: `test_login_attempts_survive_a_restart`, `test_concurrent_login_attempts_cannot_pass_the_limit`, `test_commands_are_limited_across_a_restart`, `test_concurrent_commands_cannot_pass_the_limit`.
- [ ] P5-08 A test asserts compose uses non-root users, read-only roots, dropped capabilities, `no-new-privileges` and no published port but the UI.
  - Open: Not built; skipped with the backup work it depended on. No test asserts the settings, and `postgres` in `compose.yaml` has no read-only root and keeps its default capabilities.
- [ ] P5-09 The labelling UI writes valid eval JSONL into `data/eval/` only.
  - Open: Met by the app, not by the container setup. `tests/unit/test_labelling.py`: `test_labelled_file_runs_through_the_eval_script`, `test_a_symlinked_directory_is_never_followed` pass, but with `compose.labelling.yaml` the container engine follows a link at `data` or `data/eval` before the app can refuse it.
- [ ] P5-10 `HUMAN_STEPS.md`, upgrade notes and the `STATUS.md` list of untested items exist and match the code.
  - Open: The documents exist and were checked by hand against `main` at `aeed523`. No test keeps them in step with the code.
- [ ] P5-11 Every acceptance criterion in P1–P5 is checked or waived with a reason.
  - Open: Every criterion in P1 to P5 now has a named test or a reason, but unmet ones remain, so this stays open. No test checks it.

## PRs
1. `purge`. 2. `retention`. 3. `audit-log`. 4. `backup-restore`. 5. `observability`. 6. `rate-limits`. 7. `compose-hardening`. 8. `labelling-ui`. 9. `docs-and-human-steps`.

## Risks
- signal-cli's JVM and volume may resist a read-only root; give it tmpfs and record what stays writable.
- Purge cannot reach messages already on your phone or backups before rotation.
