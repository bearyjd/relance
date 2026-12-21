# CRM decision policy final review

Reviewed commit `73098d2b4a39984d09593d0e50577bf0458967e4`.

Reviewed the supplied diff for `73098d2b4a39984d09593d0e50577bf0458967e4` against the supplied Relance design and invariants. The findings concern deduplication decisions and owner-review recommendations. The scoring helper uses the explicit owner date for urgency and UTC elapsed time for age. No high or critical finding identified.

1. **Medium** `relance/crm/dedupe.py:64` — Shared message IDs can collapse distinct obligations. A single message can contain two asks of the same kind for the same counterparty. If the first ask is open, the unique-overlap branch returns `merge` for the second. If the first was dismissed, the subset check returns `ignore`. Either decision can hide an outstanding ask. Preserve overlap as a candidate signal and require an obligation-specific match before merging or suppressing a proposal.

2. **Medium** `relance/crm/dedupe.py:60` — Conflicting match signals return the same `ignore` disposition used to suppress known proposals. A legitimate follow-up can refer to one open item while citing a message already associated with another. The reference-conflict branch discards the proposal, and the equal-overlap branch has the same outcome. Return a distinct ambiguous disposition with candidate references so the proposal can be retained for review.

3. **Medium** `relance/crm/resolution.py:41` — Freshness and authorship checks do not establish that the cited evidence applies to the referenced obligation. When the owner completes one of two open asks in a conversation, a model proposal that cites that update against the other ask can still produce `maybe_done`. The helper only returns a recommendation, but the suggestion can mislead the owner. Require a fresh, correctly authored citation with a verified link to the specific obligation, such as a reply to one of its source messages. Present unlinked evidence as uncertain.

VERDICT: pass