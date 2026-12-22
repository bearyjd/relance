# Knowledge lifecycle review 8

Reviewed commit: `f17f7afe6261d4737af2a25d08d1efa3f31a6072`

Reviewed `f17f7afe6261d4737af2a25d08d1efa3f31a6072` against the supplied Relance checklist and design. Findings are based on static review of the supplied material.

1. **Medium — Cancellation can interrupt response disposal.** `relance/knowledge/proposals.py:108`, `relance/knowledge/dispatch.py:72`. The normal path obtains a deferred handle under the lock and starts reading after the connection context exits. Late submission handles are retained and closed. Response cleanup still has two gaps. If the caller is cancelled again while `settle()` waits, cleanup can exit before retaining the response task or closing its handle. If the response has already failed when caller cancellation wins, the `response.done()` guard can skip retrieving its exception. Close the handle in a non-awaiting `finally` and register every response task for outcome consumption before any cancellable cleanup wait, including tasks that are already done.

2. **Medium — A candidate can cross its expiry deadline between suppression and refresh.** `relance/knowledge/proposals.py:245`. `_lapsed()` now runs before `_refresh()`, so the prior ordering issue is fixed. A boundary race remains because suppression and the subsequent freshness check read the clock separately. A matching row can still be live during suppression and expire before the freshness check. The code then falls through to insertion, recreating a candidate whose unchanged evidence should have been suppressed. Capture one review cutoff after acquiring the relevant locks and use it for matching, suppression and refresh eligibility.

3. **Medium — Expiry suppression uses a narrower revision than approval.** `relance/knowledge/proposals.py:285`, `relance/db/migrations/versions/candidate_lifecycle.py:72`. Approval and refresh compare the edit timestamp and quote metadata, while offer history records only the edit timestamp. A quote retraction can change the model-visible input without changing that timestamp, so expiry suppression can discard a proposal based on a revision the owner never reviewed. Record and compare the full source revision, with an explicit compatibility rule for older offers.

4. **Medium — The dispatch lock cannot guarantee consent at external handoff.** `relance/knowledge/dispatch.py:28`, `relance/knowledge/proposals.py:121`. The session check observes local connection state before the write. If the lock is lost between that check and handoff, the write can still disclose the prompt. The later generation check protects candidate storage after the disclosure has already happened. I rate this medium for this head because the supplied caller inventory shows production dispatch is unwired and the subscription transports do not implement the boundary. Keep dispatch unwired until the handoff has an enforceable consent boundary or the owner explicitly accepts the residual risk.

VERDICT: pass
