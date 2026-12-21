# Extraction contract and eval tests final review

Reviewed commit `e998bc34e2f5ffb49e29fdc51cf481ee6045efbf`.

1. **Medium** `tests/unit/test_ingest_route_boundaries.py:73` — The database-error privacy assertions depend on pytest’s configured log capture level. At the default `WARNING` level, a regression that logs exception text at `INFO` or `DEBUG` can pass. Set `caplog` to capture the ingest logger at `DEBUG` during the requests and retain the marker checks against logs and both output streams.

2. **Medium** `tests/unit/test_eval_baseline.py:29` — The false-close regression appears only alongside a recall regression. The comparison test can pass if the false-close check runs only after an item metric has already failed. Add a case where `false_close_rate` alone exceeds its baseline and assert that it is the sole reported regression.

3. **Low** `tests/unit/test_ingest_route_boundaries.py:39` — The authorization checks prove that missing and invalid credentials return `401` without calling the store. The test would still pass if a route rejected valid credentials whenever the store could return a normal events or messages payload. Add authenticated `200` assertions with synthetic results for both routes.

4. **Low** `tests/unit/test_eval_baseline.py:103` — The successful report test checks the field names, metrics, and regression list but leaves the values of `provider` and `segments` unchecked. A success-only regression could write incorrect run metadata and still pass. Assert that the provider is `fake` and that the segment count matches the synthetic corpus.

VERDICT: pass