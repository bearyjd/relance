# Defensive review 4

Reviewed head `a4998c23b9e110e5184e14db04309f383fbdf333`.

1. **Medium — `relance/extraction/window.py:188`. A single eligible message can exceed the prompt budget.** The ingest limit counts characters, while the prompt limit counts ASCII-escaped JSON bytes. A body below 12,000 characters can exceed 128 KiB because a supplementary Unicode character takes 12 bytes in that serialization. A one-message batch then fails with a generic size error even after all optional data is removed. Splitting cannot recover it. Use the same serialization to assess whether each fresh source can fit by itself, and return a typed error with the affected source ID when it cannot.

2. **Medium — `relance/extraction/window.py:183`. Removed context can still cause a size rejection.** The fit loop removes messages and open items but keeps their participant aliases in the measured request. It prunes those aliases only after the loop succeeds. Near the limit, unused aliases can cause extra context to be dropped or cause a fresh batch to be rejected even though its final serialized form would fit. Recompute the participant list before each size check and verify the final request against the same budget.

3. **Low — `relance/extraction/window.py:138`. Unknown assignees are distinct in the prompt but ambiguous in the returned mapping.** The owner and the unknown-assignee alias both resolve to `None` in `Window.participants`. A future evidence validator that compares resolved values could treat an unknown assignee as the owner. No result writer appears in the supplied change. Preserve distinct typed values for owner and unknown, and require a known assignee for party-based evidence checks.

4. **Low — `relance/extraction/reader.py:61`. The oversized-source contract can be lost at the reader boundary.** `oversized_ids` defaults to an empty list, and the reader only verifies the conversation and presence of requested IDs. If the response omits the marker while returning an omitted body, the caller receives a generic unavailable-window error without the affected ID. Require the marker field and validate that it contains distinct requested IDs and agrees with which requested bodies are absent.

The supplied diff puts the enabled-policy check, message reads, and quote lookup in one read-only repeatable-read transaction scoped to the requested conversation. The quote checks require a unique earlier target and remove the link if that target is trimmed. The ingest response omits oversized bodies, and the existing owner lookup retains its filter, ordering, and decoding behavior. The attached exact-head checks passed. This review used only the supplied material.

VERDICT: pass
