# P2: CRM and knowledge

## Scope
Extraction pipeline with both outputs, resolution, dedupe, scoring, eval harness and baseline, real providers, redaction, Items UI, knowledge queue, contact pages, corrections, search.

## Non-goals
Signal highlights and commands, sinks, WhatsApp, embeddings, transcription.

## Acceptance criteria
A ticked criterion names the test on `main` that proves it. An open one gives the reason.

- [ ] P2-01 Over the corpus with `FakeLLM`, every planted resolved and unresolved loop ends in its expected state.
  - Open: Waits for PR #61: nothing on `main` turns extraction output into items.
- [ ] P2-02 Output with an unknown field, a source outside the window, or an unsupplied item ref changes nothing.
  - Open: Partly tested. `tests/unit/test_extraction_pipeline.py`: `test_old_only_and_foreign_citations_are_rejected_without_mutations` and `tests/unit/test_subscription_provider.py`: `test_invalid_output_shape_or_reference_is_rejected` show such output is rejected. That stored rows stay unchanged can only be shown once a writer exists (PR #61).
- [ ] P2-03 Invariant 4: with a hostile `LLMProvider` returning arbitrary JSON, the only writes are items, candidates and their events; no send, setting change or delete occurs.
  - Open: Waits for PR #61. Today `tests/invariants/test_worker_no_provider.py`: `test_worker_loads_no_provider_or_dispatch_code` shows the worker has no path to a model at all.
- [ ] P2-04 No adversarial corpus message creates, closes or alters an item beyond its own conversation; none closes your own obligation.
  - Open: Waits for PR #61.
- [ ] P2-05 Re-running a segment creates no duplicates and does not revive dismissed items.
  - Open: Waits for PR #61, whose open high finding is about this criterion.
- [x] P2-06 A conversation with knowledge off yields no candidates, whatever the model returns.
  - Test: `tests/unit/test_extraction_pipeline.py`: `test_each_consumer_can_be_disabled_independently`, `test_invalid_disabled_output_cannot_block_the_other_consumer`; `tests/unit/test_knowledge_proposals.py`: `test_staged_candidate_writes_versions_and_always_checks_current_consent`.
- [x] P2-07 Disabling the CRM or knowledge consumer leaves the other working.
  - Test: `tests/unit/test_extraction_pipeline.py`: `test_each_consumer_can_be_disabled_independently`; `tests/integration/test_worker_db.py`: `test_disabling_one_consumer_leaves_the_other_running`.
- [x] P2-08 State transitions outside STATE_MACHINES.md raise.
  - Test: `tests/unit/test_item_state.py`: `test_invalid_times_and_transitions_fail_closed`, `test_raw_action_is_rejected_before_opening_a_transaction`; `tests/unit/test_candidate_policy.py`: `test_knowledge_owner_transitions`.
- [x] P2-09 Delete redacts derived summaries and candidates and drops examples.
  - Test: `tests/integration/test_derived_redactions.py`: `test_remote_erasure_redacts_only_matching_derivatives_and_is_idempotent`; `tests/integration/test_correction_examples_db.py`: `test_corrections_are_encrypted_and_hidden_after_disable_or_remote_erasure`.
- [x] P2-10 `eval.yml` fails on a drop below the baseline and comments the numbers on the PR.
  - Test: `tests/unit/test_eval_baseline.py`: `test_workflow_command_writes_report_and_fails_a_regression`. The `comment` job posted the numbers on this run's pull requests, for example #76.
- [x] P2-11 All real providers pass recorded-response tests; a non-local provider receives redacted text and placeholders are restored.
  - Test: `tests/unit/test_http_providers.py`: `test_recorded_response_is_redacted_outbound_and_restored`; `tests/unit/test_subscription_provider.py`: `test_provider_redacts_request_and_restores_display_text`. The responses are written by hand to the documented shapes, not captured from a live service.
- [ ] P2-16 `claude_cli` refuses a session that lists any tool or MCP server; `codex_cli` discards output after any non-message event.
  - Open: The Codex half is built, not proven. The only tool event in `tests/unit/test_subscription_provider.py`: `test_unapproved_or_incomplete_stream_never_falls_back` has no ID or text, so it is refused as malformed. No test sends a well-formed one. The Claude half is tested there and in `test_claude_requires_empty_capability_lists`.
- [x] P2-17 The `llm` container has no database, signal socket, body key or data mount, and leaves no transcript on persistent disk.
  - Test: `tests/unit/test_llm_launcher.py`: `test_launcher_uses_fixed_container_boundary`; `tests/unit/test_llm_runner.py`: `test_worker_requires_disposable_runtime`, `test_extra_mount_is_refused`.
- [ ] P2-18 A usage-limit error falls back or queues with backoff; no segment is lost.
  - Open: The halves are tested separately: `tests/unit/test_subscription_provider.py`: `test_fallback_on_provider_unavailability` and `tests/integration/test_extraction_queue_db.py`: `test_lease_retries_and_release_preserve_pending_work`. No dispatcher joins them yet.
- [ ] P2-12 One-click Done, Snooze, Not-a-task, Wrong; Approve, Reject, Edit. Each shows sources and confidence.
  - Open: Built, partly tested. The web tests press Done, Undo, Approve, Reject and Edit; none presses Snooze, Not a task or Wrong, or checks the confidence shown on a candidate. See `tests/unit/test_item_browser.py` and `tests/unit/test_knowledge_browser.py`.
- [ ] P2-13 A correction appears in the next prompt for that conversation or contact and in no other.
  - Open: Corrections are stored and loaded per conversation, but no prompt is built yet. Waits for PR #61 and the extraction wiring.
- [x] P2-14 Search finds items and notes by text, and messages within a filter.
  - Test: `tests/integration/test_search_contents_db.py`: `test_search_scopes_body_decryption_and_excludes_disabled_derivatives`.
- [ ] P2-15 The compose smoke test asserts the expected items exist after ingesting the corpus.
  - Open: Waits for PR #61 and the extraction wiring.

## PRs
1. `llm-providers` + redaction + `llm` container. 2. `extraction` pipeline and validation. 3. `items` + state machine. 4. `resolution-dedupe-scoring`. 5. `knowledge-candidates` + notes. 6. `eval-harness` + baseline; then mark the `eval` check required (a repo setting, not a PR). 7. `items-ui`. 8. `knowledge-ui-contacts`. 9. `corrections`. 10. `search`.

## Risks
- `FakeLLM` can be tuned to the corpus and look perfect. Its numbers must not be read as quality.
- Real models may ignore the schema; a failed segment is surfaced, not guessed.
