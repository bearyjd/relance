# P3: Relay and commands

## Scope
Command grammar and parser, all highlight types and rules, quiet hours, caps, batching, deep links, loop prevention, vault and webhook sinks, scheduler.

## Non-goals
Sending to anyone else, in any form. Natural-language commands.

## Acceptance criteria
A ticked criterion names the test on `main` that proves it. An open one gives the reason.

- [x] P3-01 Every verb in DESIGN has parse and execute tests, typed and quote-replied; each gets a one-line acknowledgement.
  - Test: `tests/unit/test_commands.py`: `test_every_verb_parses_in_any_case_typed_or_quoted`; `tests/integration/test_command_exec_db.py`: `test_item_commands`, `test_candidate_commands`, `test_reading_commands_answer_in_one_line_and_change_nothing`, `test_note_stores_the_note_and_its_delivery_together`, `test_ignore_only_quiets_the_digest_and_is_undone_by_repeating_it`. `draft` answers that drafts are unavailable (P3-09).
- [x] P3-02 A fuzzed non-matching string executes nothing and gets no reply.
  - Test: `tests/integration/test_command_exec_db.py`: `test_fuzzed_text_executes_nothing_and_gets_no_reply`.
- [x] P3-03 Commands from any conversation but your own chat never execute, including every adversarial corpus case.
  - Test: `tests/integration/test_command_exec_db.py`: `test_no_adversarial_corpus_message_runs`.
- [x] P3-04 Invariant 3: replaying every relay output back into the gateway creates no message, item, candidate or command.
  - Test: `tests/integration/test_relay_db.py`: `test_replaying_every_output_through_the_gateway_creates_nothing`; `tests/invariants/test_relay_no_loop.py`: `test_no_relay_output_becomes_a_command`.
- [x] P3-05 A repeated or >24 h old command is not executed.
  - Test: `tests/integration/test_relay_db.py`: `test_repeated_and_old_commands_do_not_run_even_after_a_restart`.
- [x] P3-06 Digest: top N oldest first plus due today. Instant alert for VIP ask or explicit deadline. Stale nudge, candidate batch, weekly review.
  - Test: `tests/integration/test_highlights_db.py`: `test_a_week_sends_every_kind_once_per_occurrence_and_nothing_in_quiet_hours`; `tests/unit/test_highlights.py`: `test_the_digest_lists_what_is_due_today_then_the_oldest`, `test_an_alert_needs_a_recent_enough_ask_that_matters_and_waits_for_its_batch`.
- [x] P3-07 Under a simulated clock: nothing is sent in quiet hours, the daily cap holds, batching coalesces, DST changes neither duplicate nor skip a digest.
  - Test: `tests/integration/test_highlights_db.py`: `test_quiet_hours_hold_an_alert_to_the_minute`, `test_the_daily_cap_holds_and_the_rest_waits_for_the_next_day`, `test_alerts_within_the_window_share_one_message`, `test_clock_changes_neither_repeat_nor_skip_a_digest`.
- [ ] P3-08 With default settings no highlight contains message body text or a URL taken from a message.
  - Open: Not met in two edge cases, both open: a bare domain in some Indic scripts, or a link holding certain invisible characters, is not replaced with `[link]`. Bodies never appear, and ordinary links are replaced: `tests/invariants/test_highlights_hold_no_message_text.py`.
- [ ] P3-09 `draft N` returns text to your own chat only.
  - Open: Not built. `draft N` answers "Drafts are unavailable." It needs a model, so it waits for PR #61 and the owner's dispatch decision.
- [x] P3-10 Vault output neutralises embeds, remote images, HTML and code fences; a path-traversal subject stays inside the vault.
  - Test: `tests/invariants/test_vault_text_is_inert.py`: `test_hostile_text_has_no_active_markup`, `test_a_title_cannot_choose_a_path`; `tests/unit/test_vault.py`: `test_symlinks_never_lead_out_of_the_vault`.
- [ ] P3-11 Webhook posts are HMAC-signed; retraction removes vault files and posts a retract.
  - Open: **Waived in part.** The owner chose vault-only output, so there is no webhook. Removal of vault files works: `tests/integration/test_vault_db.py`: `test_an_approved_note_is_written_once_and_removed_after_a_remote_delete`.
- [ ] P3-12 The end-to-end demo shows items and candidates, posts a digest to the fake Note to Self, and runs `done`, `snooze`, `approve`.
  - Open: Waits for PR #61 and the extraction wiring. Separate smoke checks send a digest and run commands, not from an ingested corpus.

## PRs
1. `command-grammar`. 2. `command-exec` + quote-reply. 3. `loop-prevention`. 4. `highlights` + rules. 5. `scheduler`. 6. `ntfy-ping` + notifySelf setting. 7. `vault-sink`. 8. `webhook-sink`. 9. `demo-script`.

## Risks
- Whether a Note to Self message notifies your phone cannot be tested without it.
- Signal length limits: highlights are capped at 1,800 characters.
