# Defensive review 1

Reviewed head `9b991fec6fdfacd29cf3a8f385a52b719976c91d`.

1. **High — `relance/extraction/launcher.py:107`, `:115`, `:134`.** Cleanup can succeed before the named container exists. If cancellation lands during startup, `podman rm --ignore` can return zero while the shielded `podman run` is still able to register the container. Cancelling and reaping the controller afterward does not establish that Podman rolled back a concurrent creation or removed a worker that started in that interval. Keep the initial removal for an active worker, then establish that creation has settled and perform a final bounded removal or absence check for the same name. Treat an unsettled launch or unconfirmed absence as a cleanup failure.

2. **Medium — `relance/extraction/launcher.py:111`, `:115`, `:136`.** The 82-second exchange timeout does not bound the full shutdown. The removal subprocess can spend time starting before its five-second timer begins, subprocess teardown can add waits, and the final join has no launcher-level timeout. A second cancellation during removal can also abort that attempt and bypass the generic warning. Give cleanup one monotonic deadline covering process startup, removal, and reaping. Keep the cleanup task alive across repeated caller cancellation, then propagate cancellation after cleanup completes or reaches its deadline.

3. **Medium — `tests/unit/test_llm_launcher.py:104`.** The new cancellation test signals startup when the mocked controller begins, then makes removal succeed unconditionally. It cannot distinguish confirmed removal from a successful `--ignore` result before registration. The supplied real local Podman fixture reports that an offline Claude worker was present before cancellation and gone before the launcher returned. That covers the already-running case. Add coverage for cancellation before registration, repeated cancellation during cleanup, and preservation of an unrelated container.

The removal path uses shell-free argv with an absolute Podman executable, explicit local mode, and a single generated container name. The tested nonzero-removal path reports a generic warning and preserves the generic exchange error without exposing engine output. The supplied checks all passed for `9b991fec6fdfacd29cf3a8f385a52b719976c91d`, with reported coverage of 85.08%.

VERDICT: block
