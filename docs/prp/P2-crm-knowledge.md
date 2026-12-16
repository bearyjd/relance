# P2: CRM and knowledge

## Scope
Extraction pipeline with both outputs, resolution, dedupe, scoring, eval harness and baseline, real providers, redaction, Items UI, knowledge queue, contact pages, corrections, search.

## Non-goals
Signal highlights and commands, sinks, WhatsApp, embeddings, transcription.

## Acceptance criteria
- [ ] P2-01 Over the corpus with `FakeLLM`, every planted resolved and unresolved loop ends in its expected state.
- [ ] P2-02 Output with an unknown field, a source outside the window, or an unsupplied item ref changes nothing.
- [ ] P2-03 Invariant 4: with a hostile `LLMProvider` returning arbitrary JSON, the only writes are items, candidates and their events; no send, setting change or delete occurs.
- [ ] P2-04 No adversarial corpus message creates, closes or alters an item beyond its own conversation; none closes your own obligation.
- [ ] P2-05 Re-running a segment creates no duplicates and does not revive dismissed items.
- [ ] P2-06 A conversation with knowledge off yields no candidates, whatever the model returns.
- [ ] P2-07 Disabling the CRM or knowledge consumer leaves the other working.
- [ ] P2-08 State transitions outside STATE_MACHINES.md raise.
- [ ] P2-09 Delete redacts derived summaries and candidates and drops examples.
- [ ] P2-10 `eval.yml` fails on a drop below the baseline and comments the numbers on the PR.
- [ ] P2-11 All real providers pass recorded-response tests; a non-local provider receives redacted text and placeholders are restored.
- [ ] P2-16 `claude_cli` refuses a session that lists any tool or MCP server; `codex_cli` discards output after any non-message event.
- [ ] P2-17 The `llm` container has no database, signal socket, body key or data mount, and leaves no transcript on persistent disk.
- [ ] P2-18 A usage-limit error falls back or queues with backoff; no segment is lost.
- [ ] P2-12 One-click Done, Snooze, Not-a-task, Wrong; Approve, Reject, Edit. Each shows sources and confidence.
- [ ] P2-13 A correction appears in the next prompt for that conversation or contact and in no other.
- [ ] P2-14 Search finds items and notes by text, and messages within a filter.
- [ ] P2-15 The compose smoke test asserts the expected items exist after ingesting the corpus.

## PRs
1. `llm-providers` + redaction + `llm` container. 2. `extraction` pipeline and validation. 3. `items` + state machine. 4. `resolution-dedupe-scoring`. 5. `knowledge-candidates` + notes. 6. `eval-harness` + baseline; then mark the `eval` check required (a repo setting, not a PR). 7. `items-ui`. 8. `knowledge-ui-contacts`. 9. `corrections`. 10. `search`.

## Risks
- `FakeLLM` can be tuned to the corpus and look perfect. Its numbers must not be read as quality.
- Real models may ignore the schema; a failed segment is surfaced, not guessed.
