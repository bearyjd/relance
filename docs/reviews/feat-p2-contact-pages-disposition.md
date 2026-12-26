# Contact pages review findings

Round one reported that the contact page checked privacy dependencies without checking citations.
The `crm.item_source_privacy` view in migration 0008 unions citations and dependencies. The
integration test now erases a source used by two different items, one through each relation,
and verifies both summaries are immediately hidden before a redaction consumer runs.

The index and detail pages lock the current contacts and enabled conversations through rendering.
Contact identity merge and undo already take exclusive contact locks. The browser has narrowly
scoped SQL functions for VIP changes and manual notes. Direct writes to note, preference and sink
tables are removed. The note requires a conversation selected by the owner, and the vault delivery
row is committed with the note. Synthetic database coverage checks the actual owner session,
restricted role, scope mismatch and a failed queue insert.
