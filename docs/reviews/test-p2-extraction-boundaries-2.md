1. **Medium** `tests/unit/test_ingest_route_boundaries.py:47`  
   The database failure checks constrain the HTTP response but leave application logs and captured output unchecked. A handler could log the synthetic exception detail or corrupt-body marker and still pass every assertion. Assert that both markers are absent from application logs, stdout, and stderr while retaining the existing response checks.

2. **Medium** `tests/unit/test_ingest_route_boundaries.py:46`  
   Each rejected request checks only its route’s expected store method. A rejected policy request could call `database.messages` after the message route’s assertions have finished and still pass. Check that rejected requests leave the entire store mock’s call history unchanged.

3. **Medium** `tests/unit/test_eval_baseline.py:89`  
   The successful report test requires measured metrics to equal the baseline exactly, even though the comparison test explicitly accepts improvements. A legitimate improvement would fail the suite despite a successful CLI result. Exercise equality and improvement separately, and check that an improved report preserves the measured values and lists no regressions.

4. **Medium** `tests/unit/test_eval_baseline.py:70`  
   The failing report test checks only the top-level metric keys and requires one known regression to appear. Extra fixture text nested under a valid metric key or appended to the regression list would pass. Assert the full expected aggregate payload for the controlled failing case, including the exact regression list.

5. **Low** `tests/unit/test_eval_baseline.py:32`  
   The comparator test never lowers precision. A comparator that ignores precision regressions would pass the supplied assertions. Add an isolated precision decrease and require `items.ask.precision` to be the sole regression.

VERDICT: pass