# Defensive review 4

Reviewed head `48c1cf5f0e9774e1274f1b3796e9e777a7847cfc`.

1. **Medium — `relance/crm/corrections.py:92`**
   The excerpt limit is enforced after PostgreSQL returns the entire ciphertext and the web process decrypts it. A large cited message can make an owner action allocate and decrypt a large body while holding the conversation lock, even though the body is ineligible for feedback. Apply a ciphertext byte ceiling in SQL before returning the excerpt, then retain the 600-character check after decryption.

2. **Medium — `relance/db/migrations/versions/correction_sources.py:21`**
   The classification manifest retains `quote_author_key` and `quote_ts_ms` after ingest clears those fields on quote erasure. Its only declared cascade follows item deletion, and the design allows redacted items to survive source erasure. Use an opaque revision marker that changes on edit and quote removal, and make source erasure clear or invalidate the affected classification manifest.

3. **Low — `relance/extraction/redaction.py:125`**
   Redaction validates field lengths before substitution. The replacement string can be longer than the matched identifier, so an accepted example can exceed its field limit in the outgoing request. Revalidate redacted examples and omit any that exceed the limits. Preserve the final serialized request size check.

The capture query checks the full union of cited and uncited dependencies against the saved classification manifest. Equal counts and a matching revision for every current source reject missing, partial, stale, and legacy manifests. The browser runs the item action and correction write in the same authorized transaction. The attached tests cover rollback on session expiry and invalidation after an uncited edit or erasure.

The supplied loader checks consent and saved source revisions at read time. The supplied change establishes no live extraction writer or dispatch-time authorization boundary. CI results are taken from the attached evidence.

VERDICT: pass
