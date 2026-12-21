# Durable extraction queue final review

Reviewed commit `d61704c04526e4a4123273c501905b5f7f69c13b`.

1. **Medium — `relance/extraction/queue.py:90`, `docs/DESIGN.md:138`.** A quote retraction can create pending extraction work for a disabled conversation. The ingest feed deliberately publishes `message.quote_erased` while disabled so derivative redaction can proceed. The queue applies the redaction and then unconditionally upserts a job, including when no pending row existed. This advances the cursor and leaves durable work for an event the disabled-conversation policy says to hide. Make redaction unconditional and have the trusted feed explicitly authorize whether the same event may also enqueue work. Cover the disabled case through the authenticated collector and assert that redaction and cursor advancement commit without a new pending row.

2. **Low — `tests/integration/test_extraction_queue_db.py:48`.** The supplied tests never exercise the queue’s distinct activity and retry timestamps. The scheduling tests cover the timing formulas in isolation, so a queue regression that clears provider backoff on a quote retraction or moves the idle timestamp would pass. Add database assertions that an edit updates activity and resets retry state, a quote retraction preserves both on existing work, and new quote-only work has null activity and a populated retry timestamp.

VERDICT: pass