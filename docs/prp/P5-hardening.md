# P5: Hardening

## Scope
Purge, retention, audit log, backups and restore, metrics and health, structured logs, rate limits, compose hardening, labelling UI, upgrade notes, docs.

## Non-goals
Multi-user, high availability, public exposure.

## Acceptance criteria
A ticked criterion names the test on `main` that proves it. An open one gives the reason.

- [x] P5-01 Invariant 6: after purging a contact or conversation, no canary remains in any table (decrypted), the vault or the fake webhook. The test enumerates tables dynamically.
  - Test: `tests/integration/test_purge_db.py`: `test_purging_a_contact_leaves_no_trace_and_spares_everyone_else`, `test_purging_a_conversation_leaves_no_trace_of_it`, `test_a_table_added_without_purge_support_is_reported`; `tests/smoke/check_web_purge.sh`. There is no webhook, by the owner's choice. The test excuses a few columns by name, each with a reason.
- [x] P5-02 A purge interrupted midway completes on restart.
  - Test: `tests/integration/test_purge_db.py`: `test_an_interrupted_purge_completes_after_a_restart`, `test_every_boundary_between_steps_is_a_safe_place_to_stop`.
- [x] P5-03 Retention erases bodies after the configured days and keeps items and notes.
  - Test: `tests/integration/test_retention_db.py`: `test_the_configured_days_and_a_conversation_limit_apply_even_when_disabled`, `test_items_notes_and_vault_files_stay_and_a_later_delete_still_redacts_them`; `tests/smoke/check_worker_retention.sh`. The days count from when Relance stored the message.
- [x] P5-04 Backup is `age`-encrypted, restore into an empty database passes the smoke test, and old backups are removed after 14 days.
  - Test: `tests/smoke/check_zx_backup.sh` restores into an empty project in `make smoke`; `tests/integration/test_backup_db.py`: `test_a_restore_brings_back_every_row_and_body`; `tests/unit/test_backup.py`: `test_a_backup_is_encrypted_to_the_owner_only`, `test_rotation_removes_only_expired_backups`. Old backups go only after a new one succeeds.
- [x] P5-05 Logs from a full corpus run contain no body, name or number.
  - Test: `tests/integration/test_observability_db.py`: `test_a_corpus_run_with_failures_logs_no_body_name_or_number`; `tests/smoke/check_zz_observability.sh`. signal-cli's own log is outside Relance.
- [x] P5-06 Health and metrics endpoints expose counts and states only.
  - Test: `tests/unit/test_observability_routes.py`: `test_worker_metrics_count_queued_and_failed_segments`, `test_vault_metrics_count_deliveries`, `test_ingest_metrics_give_the_last_event_age`, `test_relay_metrics_report_stopped_tasks`, `test_gateway_reports_only_the_link_state`.
- [x] P5-07 Login and command rate limits hold.
  - Test: `tests/integration/test_rate_limits_db.py`: `test_login_attempts_survive_a_restart`, `test_concurrent_login_attempts_cannot_pass_the_limit`, `test_commands_are_limited_across_a_restart`, `test_concurrent_commands_cannot_pass_the_limit`.
- [x] P5-08 A test asserts compose uses non-root users, read-only roots, dropped capabilities, `no-new-privileges` and no published port but the UI.
  - Test: `tests/unit/test_compose_hardening.py`: `test_every_service_is_hardened`, `test_removing_any_one_setting_is_caught`. The test lists every exception with its reason, among them two short-lived setup services that run as root (DESIGN, Containers).
- [x] P5-09 The labelling UI writes valid eval JSONL into `data/eval/` only.
  - Test: `tests/unit/test_labelling.py`: `test_labelled_file_runs_through_the_eval_script`, `test_a_symlinked_directory_is_never_followed`, `test_a_linked_eval_directory_is_refused_behind_the_overlay_mount`. In a container Compose follows a link at `data` itself; the overlay stops at most links, and the page refuses the rest: `test_a_data_mount_from_elsewhere_is_left_untouched`, `test_the_overlay_needs_a_file_that_only_the_documented_steps_make`.
- [ ] P5-10 `HUMAN_STEPS.md`, upgrade notes and the `STATUS.md` list of untested items exist and match the code.
  - Open: The documents exist. `tests/unit/test_docs.py`: `test_the_documents_match_the_code` keeps their settings, file paths, relative links, named tests and database revision in step with the code. Missing: nothing tests what the sentences say. They were read against the code at `16f1470`, and the parts that changed since then at `e3037a2`. The README, WHY.md, RISKS.md and the website of #106 were not read against the code. The commands for a live stack have never run against a real account. The owner can accept that or ask for more.
- [ ] P5-11 Every acceptance criterion in P1–P5 is checked or waived with a reason.
  - Open: `tests/unit/test_docs.py`: `test_the_documents_match_the_code` checks that every criterion in P1 to P5 names a test or gives a reason. Missing: P5-10 is neither met nor waived.

## PRs
1. `purge`. 2. `retention`. 3. `audit-log`. 4. `backup-restore`. 5. `observability`. 6. `rate-limits`. 7. `compose-hardening`. 8. `labelling-ui`. 9. `docs-and-human-steps`.

## Risks
- signal-cli's JVM and volume may resist a read-only root; give it tmpfs and record what stays writable. signal-cli runs outside Compose, so no test covers this.
- Purge cannot reach messages already on your phone or backups before rotation.
