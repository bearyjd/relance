# P5: Hardening

## Scope
Purge, retention, audit log, backups and restore, metrics and health, structured logs, rate limits, compose hardening, labelling UI, upgrade notes, docs.

## Non-goals
Multi-user, high availability, public exposure.

## Acceptance criteria
- [ ] P5-01 Invariant 6: after purging a contact or conversation, no canary remains in any table (decrypted), the vault or the fake webhook. The test enumerates tables dynamically.
- [ ] P5-02 A purge interrupted midway completes on restart.
- [ ] P5-03 Retention erases bodies after the configured days and keeps items and notes.
- [ ] P5-04 Backup is `age`-encrypted, restore into an empty database passes the smoke test, and old backups are removed after 14 days.
- [ ] P5-05 Logs from a full corpus run contain no body, name or number.
- [ ] P5-06 Health and metrics endpoints expose counts and states only.
- [ ] P5-07 Login and command rate limits hold.
- [ ] P5-08 A test asserts compose uses non-root users, read-only roots, dropped capabilities, `no-new-privileges` and no published port but the UI.
- [ ] P5-09 The labelling UI writes valid eval JSONL into `data/eval/` only.
- [ ] P5-10 `HUMAN_STEPS.md`, upgrade notes and the `STATUS.md` list of untested items exist and match the code.
- [ ] P5-11 Every acceptance criterion in P1–P5 is checked or waived with a reason.

## PRs
1. `purge`. 2. `retention`. 3. `audit-log`. 4. `backup-restore`. 5. `observability`. 6. `rate-limits`. 7. `compose-hardening`. 8. `labelling-ui`. 9. `docs-and-human-steps`.

## Risks
- signal-cli's JVM and volume may resist a read-only root; give it tmpfs and record what stays writable.
- Purge cannot reach messages already on your phone or backups before rotation.
