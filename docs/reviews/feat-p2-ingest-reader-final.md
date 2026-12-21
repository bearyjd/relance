# Ingest reader final review

Reviewed commit `39638fdebe92951645e9c8c073bc518a842406a1`.

Reviewed the supplied diff for commit `39638fdebe92951645e9c8c073bc518a842406a1`. No high or critical findings.

- **Origin and credentials.** Plain HTTP is limited to `ingest` and the named loopback hosts. The client rejects URL userinfo and whitespace or control characters in bearer tokens, disables redirects and environment proxy settings, and makes only the three scoped GET requests. The `ingest` hostname relies on the documented private Compose network.
- **Conversation policy.** The new route uses the existing bearer authorization check and returns policy only for enabled conversations. It preserves `knowledge_enabled: false` for an enabled conversation and returns 404 for disabled or absent conversations.
- **Body and sequence validation.** The reader limits response size and request time, rejects unexpected content encoding, and checks JSON and record shape before returning data. Event sequences must strictly increase from the requested cursor, and event and message batches must fit the requested limit.
- **Mixed versions.** The documented rollout puts ingest first. An older server’s policy 404 yields no policy, and a nonempty legacy message batch missing `edited_at` fails validation. The reader supplies neither a permissive policy default nor default edit metadata.

The review was static. The supplied tests do not directly cover a legacy message batch missing `edited_at` or a sequence regression within a batch.

VERDICT: pass