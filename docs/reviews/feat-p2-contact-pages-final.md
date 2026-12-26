# Final defensive review

Reviewed commit: `1a73d10e42b999a193e865854560901fe1093b18`

Reviewed the supplied diff and surrounding code for commit `1a73d10e42b999a193e865854560901fe1093b18`.

1. **Medium — `relance/web/contacts.py:130`. The item deep link can resolve through a source erased while the request waits for the conversation lock.** The visibility query evaluates source privacy in the same SQL statement that acquires `FOR SHARE`. PostgreSQL can take that statement’s snapshot before the erasure commits. If ingest changes the message while holding the conversation lock without updating the conversation row, the waiting statement can still use its earlier view of the message after acquiring the lock. The later detail query can omit the erased summary while the response still reveals the item-to-contact association and opens the contact’s notes. Acquire the conversation lock first, then recheck the item’s identity, enabled scope, and source privacy in a separate statement before rendering.

2. **Medium — `relance/web/contacts.py:93`. Unscoped notes bypass the documented conversation-consent rule.** The detail query admits `web` and `command` notes with a null `conversation_id` whenever the contact has any visible conversation. The new web writer requires a scope, so this affects any existing or independently written rows that meet the read predicate. Require a matching authorized conversation for manual notes and explicitly handle existing unscoped rows before displaying them.

3. **Medium — `relance/web/contacts.py:76`. The conversation display limit silently limits access to saved records.** Only the first 50 conversations by UUID enter the scope used to select notes and items. A contact with more than 50 enabled conversations can have saved notes disappear from the page, and a valid item deep link can open a contact page that omits its own conversation and item. Paginate the scope explicitly, expose navigation to the remaining conversations, and include the authorized originating conversation when following a deep link.

4. **Low — `tests/integration/test_contact_pages_db.py:92`. The tests leave key authorization boundaries unverified.** The erasure assertions run after deletion has completed, leaving the lock-wait case in finding 1 uncovered. The expiry test proves the final check raises and rolls back its in-transaction expiry update. It does not verify browser response suppression when expiry occurs during rendering. Add coverage at those transaction boundaries, and test note rejection for an existing enabled conversation belonging to a different contact.

The supplied grants revoke `PUBLIC` execution on all four definer functions and grant the web role access to the three intended entry points. The restricted-role test exercises those entry points and checks that direct note insertion, sink insertion, and preference updates are denied. The sink-failure test also confirms that a rejected vault delivery leaves no note row.

The supplied local `make check` passed. Required GitHub CI remains a separate, mandatory post-publication gate.

VERDICT: pass
