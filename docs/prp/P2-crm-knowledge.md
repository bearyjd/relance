# P2: CRM and knowledge

## Scope
Extraction pipeline with both outputs, resolution, dedupe, scoring, eval harness and baseline, real providers, redaction, Items UI, knowledge queue, contact pages, corrections, search.

## Non-goals
Signal highlights and commands, sinks, WhatsApp, embeddings, transcription.

## Acceptance criteria
A ticked criterion names the test on `main` that proves it. An open one gives the reason.

- [x] P2-01 Over the corpus with `FakeLLM`, every planted resolved and unresolved loop ends in its expected state.
  - Test: `tests/integration/test_pipeline_safety_db.py`: `test_every_planted_loop_reaches_its_expected_state`, over all 400 corpus segments.
- [x] P2-02 Output with an unknown field, a source outside the window, or an unsupplied item ref changes nothing.
  - Test: `tests/integration/test_proposal_writes_db.py`: `test_invalid_output_and_disabled_consumers_write_only_what_is_allowed`; `tests/invariants/test_extraction_output_has_no_authority.py`: `test_an_added_instruction_rejects_the_whole_response`, `test_a_reference_outside_the_window_rejects_the_whole_response`.
- [x] P2-03 Invariant 4: with a hostile `LLMProvider` returning arbitrary JSON, the only writes are items, candidates and their events; no send, setting change or delete occurs.
  - Test: `tests/integration/test_pipeline_safety_db.py`: `test_a_hostile_model_writes_only_items_candidates_and_their_events`; `tests/invariants/test_extraction_output_has_no_authority.py`: `test_extraction_loads_no_code_that_can_send_or_serve_the_owner`.
- [x] P2-04 No adversarial corpus message creates, closes or alters an item beyond its own conversation; none closes your own obligation.
  - Test: `tests/integration/test_pipeline_safety_db.py`: `test_adversarial_messages_stay_inside_their_conversation`, `test_a_clear_withdrawal_of_a_lone_request_waits_for_the_owner`. By the owner's decision of 2026-12-23 no reported withdrawal closes an item (#88).
- [x] P2-05 Re-running a segment creates no duplicates and does not revive dismissed items.
  - Test: `tests/integration/test_pipeline_safety_db.py`: `test_running_every_segment_again_adds_and_revives_nothing`, also when the model rewords everything. WAIVERS lists the narrower cases where a second item can appear.
- [x] P2-06 A conversation with knowledge off yields no candidates, whatever the model returns.
  - Test: `tests/unit/test_extraction_pipeline.py`: `test_each_consumer_can_be_disabled_independently`, `test_invalid_disabled_output_cannot_block_the_other_consumer`; `tests/unit/test_knowledge_proposals.py`: `test_staged_candidate_writes_versions_and_always_checks_current_consent`.
- [x] P2-07 Disabling the CRM or knowledge consumer leaves the other working.
  - Test: `tests/unit/test_extraction_pipeline.py`: `test_each_consumer_can_be_disabled_independently`; `tests/integration/test_worker_db.py`: `test_disabling_one_consumer_leaves_the_other_running`; `tests/integration/test_extraction_dispatch_db.py`: `test_switching_one_consumer_off_leaves_the_other_extracting`.
- [x] P2-08 State transitions outside STATE_MACHINES.md raise.
  - Test: `tests/invariants/test_state_machines.py`: `test_an_item_moves_only_along_the_diagram`, `test_a_candidate_moves_only_along_the_diagram`; `tests/integration/test_pipeline_safety_db.py`: `test_an_illegal_owner_action_changes_nothing`, `test_the_database_refuses_an_undrawn_candidate_decision`.
- [x] P2-09 Delete redacts derived summaries and candidates and drops examples.
  - Test: `tests/integration/test_pipeline_safety_db.py`: `test_a_deletion_reaches_summaries_candidates_notes_and_examples`; `tests/integration/test_derived_redactions.py`: `test_remote_erasure_redacts_only_matching_derivatives_and_is_idempotent`; `tests/integration/test_correction_examples_db.py`: `test_corrections_are_encrypted_and_hidden_after_disable_or_remote_erasure`.
- [x] P2-10 `eval.yml` fails on a drop below the baseline and comments the numbers on the PR.
  - Test: `tests/unit/test_eval_baseline.py`: `test_workflow_command_writes_report_and_fails_a_regression`. The `comment` job posted the numbers on this run's pull requests, for example #76.
- [x] P2-11 All real providers pass recorded-response tests; a non-local provider receives redacted text and placeholders are restored.
  - Test: `tests/unit/test_http_providers.py`: `test_recorded_response_is_redacted_outbound_and_restored`; `tests/unit/test_subscription_provider.py`: `test_provider_redacts_request_and_restores_display_text`. The responses are written by hand to the documented shapes, not captured from a live service.
- [x] P2-16 `claude_cli` refuses a session that lists any tool or MCP server; `codex_cli` discards output after any non-message event.
  - Test: `tests/unit/test_llm_no_tools.py`: `test_claude_with_any_tool_or_server_is_refused`, `test_codex_with_any_tool_event_loses_its_answer`, `test_codex_with_any_other_event_loses_its_answer`, `test_codex_tool_output_is_never_taken_for_the_answer`. They run local stand-in programs with synthetic output, not the real tools. Codex reasoning items are allowed, as DESIGN.md says; every other kind of item, and any event that is not part of the protocol, costs the answer.
- [x] P2-17 The `llm` container has no database, signal socket, body key or data mount, and leaves no transcript on persistent disk.
  - Test: `tests/unit/test_llm_launcher.py`: `test_launcher_uses_fixed_container_boundary`; `tests/unit/test_llm_runner.py`: `test_worker_requires_disposable_runtime`, `test_extra_mount_is_refused`.
- [x] P2-18 A usage-limit error falls back or queues with backoff; no segment is lost.
  - Test: `tests/unit/test_subscription_provider.py`: `test_fallback_on_provider_unavailability`; `tests/integration/test_extraction_dispatch_db.py`: `test_a_provider_error_backs_off_and_loses_nothing`. The second uses a synthetic error from the simulator's model: no real provider is wired.
- [x] P2-12 One-click Done, Snooze, Not-a-task, Wrong; Approve, Reject, Edit. Each shows sources and confidence.
  - Test: `tests/integration/test_one_click_db.py`: `test_each_item_button_acts_in_one_click`, `test_each_candidate_button_acts_in_one_click`. They submit each form as the page offers it, follow the source links and check the confidence shown. Snooze is always 24 hours.
- [x] P2-13 A correction appears in the next prompt for that conversation or contact and in no other.
  - Test: `tests/integration/test_extraction_dispatch_db.py`: `test_a_correction_reaches_only_the_next_prompt_of_its_conversation`, `test_a_prompt_shows_only_the_decision_the_owner_has_now`. Only the conversation counts, not the contact: real text never crosses into another prompt (DESIGN Q4).
- [x] P2-14 Search finds items and notes by text, and messages within a filter.
  - Test: `tests/integration/test_search_contents_db.py`: `test_search_scopes_body_decryption_and_excludes_disabled_derivatives`.
- [x] P2-15 The compose smoke test asserts the expected items exist after ingesting the corpus.
  - Test: `tests/smoke/check_zy_extraction.sh`, run by `make smoke` and the `container` job. It ingests one segment for each fictional contact and group, 40 of the 400, and compares the stored items and candidates with their labels.

## PRs
1. `llm-providers` + redaction + `llm` container. 2. `extraction` pipeline and validation. 3. `items` + state machine. 4. `resolution-dedupe-scoring`. 5. `knowledge-candidates` + notes. 6. `eval-harness` + baseline; then mark the `eval` check required (a repo setting, not a PR). 7. `items-ui`. 8. `knowledge-ui-contacts`. 9. `corrections`. 10. `search`.

## Risks
- `FakeLLM` can be tuned to the corpus and look perfect. Its numbers must not be read as quality.
- Real models may ignore the schema; a failed segment is surfaced, not guessed.
