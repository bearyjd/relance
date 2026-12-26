1. **Medium — Ingest authorization coverage accepts a presence-only check.** `tests/unit/test_ingest_route_boundaries.py:26`  
   Every route is tested with a missing header and the correct bearer token. A guard that accepts any bearer token would pass. For each route, assert that a well-formed incorrect token returns 401 and invokes none of the store’s read methods. Use the valid token to verify that conversation reads pass the requested UUID to the store.

2. **Medium — Database failure assertions allow non-generic diagnostics.** `tests/unit/test_ingest_route_boundaries.py:33`, `tests/unit/test_ingest_route_boundaries.py:48`  
   A 503 response could expose the exception class, SQL context, or other internal details while omitting the literal marker. Assert the complete public error payload for both `OperationalError` and `InvalidProtectedField`. If the failure contract also covers logs, capture those and check that private diagnostics stay out.

3. **Medium — Baseline equality does not establish the aggregate threshold contract.** `tests/unit/test_eval_baseline.py:63`, `tests/unit/test_eval_baseline.py:82`  
   The supplied assertions cover a reported commitment-recall regression and a passing run that exactly matches the baseline. Both a minimum-threshold comparator and an equality-only comparator can satisfy those cases. Add controlled cases at, below, and above the aggregate threshold, with explicit exit-code and regression-list expectations.

4. **Low — The report privacy assertion is shallower on regression.** `tests/unit/test_eval_baseline.py:64`, `tests/unit/test_eval_baseline.py:80`  
   The successful report checks its top-level keys, while the regression report only excludes a top-level `messages` key. A regression report could include fixture text under another key and still pass. Assert the aggregate-only schema on both paths, including field types and regression entries, and check that a distinctive synthetic input marker is absent from both serialized reports.

VERDICT: pass