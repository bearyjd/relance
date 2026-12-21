# Encrypted owner corrections final review

Reviewed commit `589ab3ba048eb9fbeabe546ee0a9f94798a75e28`.

1. **High — `relance/crm/corrections.py:70`, `relance/crm/corrections.py:17`.** Feedback can be saved against newer source revisions than the item it labels. If an uncited input changes after extraction, the ingest edit leaves the item and its direct citations untouched. `record()` then captures the edited input’s current revision alongside the older classification. When the collector processes the edit, it sees matching revisions and retains the correction. The shared conversation lock makes the capture atomic against ingest mutations, but cannot establish which revisions produced the classification. Persist the complete source revision set when writing the item. Under the same conversation lock, compare that set with current ingest revisions before saving feedback, and skip feedback when any dependency differs.

2. **Low — `tests/integration/test_correction_examples_db.py:82`.** The database test covers real collector cleanup after edits and deletes, but it does not exercise concurrent capture under the shared conversation lock or verify that an over-budget source is omitted in full. Its `wrong_enc` assertion searches for the item summary even though the encrypted field contains the classification `question`. Add coverage for the lock and excerpt boundary, and verify the classification ciphertext against its actual plaintext using the production field binding.

VERDICT: block