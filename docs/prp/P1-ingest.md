# P1: Ingest

Read with `../BUILD_BRIEF.md` (process rules), `../DESIGN.md`, `../DECISIONS.md` when present.

## Scope
CI and guards, test doubles, schema and migrations, gateway, default-deny ingest, message types, deletes, identity, minimal web UI, link health, link runbook.

## Non-goals
Extraction, items, highlights, commands, WhatsApp, purge UI. No real Signal account.

## Acceptance criteria
A ticked criterion names the test on `main` that proves it. An open one gives the reason.

- [x] P1-01 `make check` runs lint, types, unit, integration against fake-signal and `tests/invariants/`, and passes on a clean clone with no network keys.
  - Test: `make check` and the CI jobs `lint`, `test`, `invariants`, `no-real-data` and `sast` pass on `main`; none holds a provider key.
- [x] P1-02 `guard.yml` fails a probe PR that deletes, skips or xfails an invariant test, lowers the coverage floor or baseline, or changes workflows together with other code. It does not execute PR code.
  - Test: `tests/unit/test_guard.py`: `test_weakening_is_refused`, `test_main_exit_codes`. `guard.yml` reads the pull request through git only. Two high-severity gaps outside this wording are open until the owner merges PR #13 (see WAIVERS).
- [x] P1-03 The no-real-data check fails on a non-reserved phone number, a signal-cli data directory or a `.env` file, and passes on the repo.
  - Test: `tests/invariants/test_no_real_data.py`: `test_real_looking_numbers_fail`, `test_private_paths_fail`, `test_this_repository_and_its_history_are_clean`.
- [x] P1-04 fake-signal replays every envelope kind in DESIGN Q1 and Q2 plus link-state changes; `docs/signal-cli-contract.md` pins v0.14.11; contract tests run against `SIGNAL_CLI_SOCKET` when set.
  - Test: `tests/integration/test_signal_contract.py`: `test_replay`, `test_receive_health_scenarios`, `test_receive_link_loss`, `test_read_contract_with_fake`. The check against a real socket is the same file with `--live`; nobody has run it.
- [x] P1-05 The corpus generator is byte-identical for the same seed: ≥ 3,000 messages, about 40 fictional contacts and groups, planted ground truth, adversarial cases.
  - Test: `tests/unit/test_fake_extraction.py`: `test_corpus_matches_generator`.
- [x] P1-06 No gateway input can produce a JSON-RPC call with `recipient`, `groupId` or `username`, or a method outside the allowlist (property test).
  - Test: `tests/invariants/test_signal_send_shape.py`: `test_addressable_parameters_are_rejected`, `test_methods_and_types_are_restricted`; `tests/unit/test_signal_gateway.py`: `test_http_gateway`. They use tables of cases, not random input.
- [x] P1-07 After replaying the corpus with a partial allowlist, canary strings from non-enabled conversations appear in no table, log or file.
  - Test: `tests/integration/test_default_deny_db.py`: `test_a_partial_allowlist_leaves_no_trace_of_the_other_conversations`. It replays the corpus with 3 of 40 conversations enabled and extraction on. It then searches every table, all text handed to encryption, the logs and the vault, and allows no other file to be opened for writing. `test_the_private_frames_would_all_be_stored_in_an_enabled_chat` shows that its edits, reactions and deletions are well formed. The replay feeds ingest directly, so it does not cover the gateway, which holds each message in memory first. `tests/invariants/test_gateway_keeps_nothing.py` does: it sends canaries through the real gateway code, on normal and error paths, and finds them in no log, exception text, metric, ntfy request or file.
- [x] P1-08 A quote in an enabled chat of a message from a non-enabled group stores no quoted text.
  - Test: `tests/integration/test_ingest_store.py`: `test_allowlist_controls_storage_and_worker_api`.
- [x] P1-09 Each row of the DESIGN Q2 table has a test.
  - Test, by row:
    - Text, sent by you, quote: `tests/integration/test_ingest_store.py`: `test_allowlist_controls_storage_and_worker_api`; `tests/integration/test_proposal_writes_db.py`: `test_one_reply_closes_only_the_item_it_quotes`, `test_a_reply_to_a_message_that_was_never_stored_does_not_close_the_item`.
    - Note to Self, link previews and contact cards, view-once, stories, calls, typing, receipts, payments: `tests/integration/test_default_deny_db.py`: `test_an_enabled_chat_stores_nothing_of_the_kinds_that_are_dropped`; `tests/integration/test_command_exec_db.py`: `test_note_stores_the_note_and_its_delivery_together`.
    - Attachments, stickers, polls, disappearing, stored form of voice notes and reactions: `tests/integration/test_signal_message_storage.py`: `test_message_lifecycle`; `tests/unit/test_signal_message_types.py`: `test_attachment_selected_metadata_without_fetching_media`, `test_message_content_selects_only_supported_text`; `tests/unit/test_web_browser.py`: `test_host_sessions_and_csrf_on_every_browser_mutation` (messages page).
    - Voice note item, "maybe done" from a reaction: `tests/integration/test_rule_items_db.py`: `test_a_voice_note_from_someone_else_raises_one_low_priority_item`, `test_other_voice_notes_and_attachments_raise_nothing`, `test_your_reaction_marks_an_open_ask_and_never_closes_it`.
    - Edits, remote and admin deletes: `tests/integration/test_signal_message_storage.py`: `test_message_lifecycle`; `tests/integration/test_proposal_writes_db.py`: `test_an_edit_updates_the_open_item_the_model_names`; `tests/integration/test_pipeline_safety_db.py`: `test_a_deletion_reaches_summaries_candidates_notes_and_examples`; `tests/invariants/test_signal_retraction.py`: `test_admin_delete_must_be_a_group_event`.
    - Groups: `tests/integration/test_default_deny_db.py`: `test_a_partial_allowlist_leaves_no_trace_of_the_other_conversations`; `tests/integration/test_proposal_writes_db.py`: `test_group_items_need_a_clear_address`; `tests/unit/test_proposal_writer.py`: `test_group_items_need_more_confidence_without_a_mention`.
- [x] P1-10 Remote delete and admin delete erase the body, including delete-before-message. A disappearing message is still stored after its timer.
  - Test: `tests/integration/test_signal_message_storage.py`: `test_message_lifecycle`; `tests/invariants/test_signal_retraction.py`: `test_admin_delete_must_be_a_group_event`.
- [x] P1-11 Bodies and filenames are unreadable in a raw database dump.
  - Test: `tests/integration/test_ingest_store.py`: `test_allowlist_controls_storage_and_worker_api` (bodies); `tests/integration/test_signal_message_storage.py`: `test_message_lifecycle` (filenames).
- [x] P1-12 A new number on a known ACI updates one contact; a known number on a new ACI does not merge; merge then undo restores the start state.
  - Test: `tests/integration/test_signal_identity.py`: `test_acl_aci_observations_and_reversible_merge`.
- [x] P1-13 Web: every state change needs a session and CSRF token; unknown Host is rejected; non-enabled names are listed but not stored.
  - Test: `tests/unit/test_every_form.py`: `test_the_table_names_every_route_that_changes_something`, `test_a_form_needs_a_session_and_its_token`, `test_an_unknown_host_reaches_no_route`; `tests/unit/test_web_browser.py`: `test_host_sessions_and_csrf_on_every_browser_mutation` (signing in, which has its own token). `tests/integration/test_default_deny_db.py`: `test_a_partial_allowlist_leaves_no_trace_of_the_other_conversations` opens Settings with the names listed and finds the database unchanged.
- [x] P1-14 Silence or an authorisation error from fake-signal raises one contentless ntfy alert.
  - Test: `tests/integration/test_signal_contract.py`: `test_simulated_link_incident_sends_one_content_free_alert`.
- [x] P1-15 When ingest or Postgres is down the gateway unsubscribes, and resumes afterwards.
  - Test: `tests/unit/test_ingest_pull.py`: `test_database_loss_closes_an_idle_gateway_stream`; `tests/unit/test_signal_gateway.py`: `test_http_disconnect_closes_real_unix_connection`; `tests/smoke/check_signal.sh` stops PostgreSQL and `tests/smoke/check_relay.sh` stops ingest.
- [x] P1-16 `podman compose up` brings the stack up against fake-signal with only the UI published, on loopback.
  - Test: `tests/unit/test_compose_hardening.py`: `test_every_service_is_hardened` allows one published port, the UI on loopback. `make smoke` brings the stack up against fake-signal and asks the UI for its health.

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
