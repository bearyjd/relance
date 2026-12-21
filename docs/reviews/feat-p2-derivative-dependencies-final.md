# Derivative privacy dependencies final review

Reviewed commit `b530f2ecd1142ef53b7d2b49807219fd7f530cd7`.

Review of `b530f2ecd1142ef53b7d2b49807219fd7f530cd7` found no high or critical issue in the supplied diff. The CRM visibility and revision queries read the same citation-and-dependency union as durable redaction. The browser test confirms that erasing an uncited dependency hides the summary and invalidates an earlier owner action while the cited message remains available.

1. **Low** — `relance/db/migrations/versions/derivative_dependencies.py:13`. Revision `0008` creates empty dependency tables. An existing derivative that incorporated uncited context would retain that text after the context is erased, because neither relation links it to the erased message. The supplied material shows no producer that created such rows. If an upgrade or restore can contain them, rebuild them from verified provenance or redact them when that provenance is unavailable.
2. **Low** — `relance/extraction/redactions.py:54`. Durable redaction matches links present when the erasure event is processed. A derivative committed afterward with a dependency on the erased message could miss durable redaction once the cursor has advanced. Before enabling a writer, check current authorization and revisions for every dependency and serialize that check and commit against source changes. Commit the derivative, dependencies and acknowledgement together.
3. **Low** — `tests/integration/test_derived_redactions.py:187`. The uncited-input test checks candidate status and note body but leaves the candidate’s stored subject and body unverified. A regression that retracts the candidate and leaves its text in storage would pass. Assert that both candidate fields are scrubbed and that the unrelated candidate retains its text.

VERDICT: pass