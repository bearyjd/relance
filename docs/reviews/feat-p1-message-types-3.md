- **High | `relance/ingest/message_types.py:148–160`, `relance/ingest/store.py:462–470`**
  The reaction parser accepts arbitrary short text as an emoji and writes it to PostgreSQL in plaintext. Removal rows also retain that value. This allows private message content to bypass encrypted body storage. Validate additions as a single supported Unicode emoji sequence before binding the value to SQL. For removals, persist only the actor, target, ordering timestamp, and removal state.

- **Medium | `relance/ingest/store.py:115–128,254–261`, `relance/db/migrations/versions/reaction_removals.py:9–14`**
  Writer readiness checks table privileges but never checks the new columns. A writer connected to revision `0001` can report ready and then fail ordinary message admission when it queries `author_aci`. Gate readiness on the required schema revision or columns, and verify the upgrade using the production writer role. The documented absence of a legacy tombstone writer makes the rename reasonable. If existing deployments contain legacy rows, validate and canonicalize those keys during the upgrade.

- **Medium | `relance/ingest/store.py:244–252,413–430`**
  The edit guard protects fixed placeholders for voice notes, contacts, stickers, and polls. Attachment-to-attachment edits still derive a replacement body from incoming attachment records while retaining the original attachment rows. This can pair the original file with a caption from a different attachment or overwrite a caption with the synthetic `[attachment]` placeholder. Normalize edits as explicit body updates and validate attachment metadata against the original when the pinned daemon includes it in an edit.

- **Medium | `relance/ingest/message_types.py:36–48`, `relance/ingest/store.py:324–331`**
  Stripping MIME parameters removes the usual filename parameter. The remaining type and subtype still accept arbitrary vendor tokens and are stored in plaintext. Map recognized media types to fixed values and use a generic value for unrecognized types, or encrypt the original type if fidelity is required.

- **Medium | `relance/ingest/store.py:421–430,447–469`**
  Edit and reaction ordering accept any timestamp in the storage range. If a far-future payload timestamp reaches ingest, it can suppress later valid updates. Enforce the pinned protocol’s mutation-time rules against trusted envelope timing before advancing stored state. Keep removal precedence for equal-time reactions.

Given the pinned inbound authorization contract, the admin-delete path is scoped to the envelope’s group and rejects sent sync transcripts. Target resolution fails closed on ambiguity, including erased rows. The current diff emits dependent quote invalidations even for disabled conversations. Release verification should confirm that consumers apply those invalidations and exclude inactive reactions. The lifecycle test now uses a valid delete timestamp for delete-before-delivery coverage, though its earlier-timestamp assertion still checks only the return value, which is also `None` when a tombstone is written.

VERDICT: block