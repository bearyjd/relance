# Status

As of 22 December 2026, `main` at `aeed523`. All checks on that commit passed.

**In short:** Relance can store Signal conversations you choose, import WhatsApp exports, search them,
keep notes, run commands from Note to Self and send highlights there. It has only ever run on
fictional data. **It does not yet find open loops by itself:** extraction is off, so no items or note
candidates are created from messages. It also cannot purge, expire old bodies or make backups. The
definition of done in the brief is not met.

## Done in this run

Sixteen pull requests merged on 22 December. Every required check was green on each merged commit.

| PR | What it added |
|---|---|
| [#58](https://github.com/bearyjd/relance/pull/58), [#66](https://github.com/bearyjd/relance/pull/66) | Note to Self commands: grammar, execution, one-line answers |
| [#59](https://github.com/bearyjd/relance/pull/59) | Ollama and OpenAI-compatible providers. No service uses them |
| [#60](https://github.com/bearyjd/relance/pull/60), [#65](https://github.com/bearyjd/relance/pull/65) | WhatsApp export parser and import |
| [#62](https://github.com/bearyjd/relance/pull/62) | Relay service, with loop and replay protection |
| [#64](https://github.com/bearyjd/relance/pull/64) | Worker: event collection, erasures, snooze wake, ageing and expiry |
| [#67](https://github.com/bearyjd/relance/pull/67), [#71](https://github.com/bearyjd/relance/pull/71) | Scheduled highlights, and an optional ntfy ping without content |
| [#69](https://github.com/bearyjd/relance/pull/69) | Markdown vault, with removal when a source is deleted |
| [#68](https://github.com/bearyjd/relance/pull/68), [#72](https://github.com/bearyjd/relance/pull/72) | Merge suggestions across channels, and the `[WA]` mark |
| [#76](https://github.com/bearyjd/relance/pull/76) | Read-only Matrix bridge adapter, off by default |
| [#63](https://github.com/bearyjd/relance/pull/63) | Labelling page for a private eval set, off by default |
| [#70](https://github.com/bearyjd/relance/pull/70), [#75](https://github.com/bearyjd/relance/pull/75) | Lasting rate limits; content-free logs, metrics and a visible queue |

Reviews in this run were done by fresh Claude Opus and Sonnet agents instead of Codex, with at most
three rounds per pull request. They are not independent of the author's model family. Their reports
are not in `reviews/`; open findings are listed below and in [WAIVERS](reviews/WAIVERS.md).

| Phase | Criteria with a passing test | Open |
|---|---|---|
| [P1 Ingest](prp/P1-ingest.md) | 12 of 16 | 4 |
| [P2 CRM and knowledge](prp/P2-crm-knowledge.md) | 8 of 18 | 10 |
| [P3 Relay and commands](prp/P3-relay-commands.md) | 8 of 12 | 4, one of them partly waived |
| [P4 WhatsApp](prp/P4-whatsapp.md) | 7 of 7 | 0 |
| [P5 Hardening](prp/P5-hardening.md) | 3 of 11 | 8 |

Each criterion names its test or the reason it is open.

## Blocked: needs the owner

| What | State | Waiting on it |
|---|---|---|
| External provider dispatch | Undecided. A database lock cannot guarantee that consent still holds at the instant text is handed to another program. Accept that, or require an enforceable limit first | Any real model |
| [#61](https://github.com/bearyjd/relance/pull/61), extraction proposal writer | Parked after three review rounds with one high finding (rewording the same evidence can bring back rejected knowledge) and five medium | Extraction wiring, the pipeline invariant tests (P2-01 to P2-05), drafts, the end-to-end demo |
| [#74](https://github.com/bearyjd/relance/pull/74), purge | Blocked after three review rounds with two high findings: a bridged one-to-one room is not purged whole, and it conflicts with `main` | Everything under Skipped |
| [#13](https://github.com/bearyjd/relance/pull/13), fix for two high-severity gaps in the merge checks | Changes gate files, so only the owner can merge it. Until then both gaps are open on `main` (see [Known defects](#known-defects-on-main)) | No feature, but trust in green checks: merge it before other pull requests |

Also open: dependency updates [#15](https://github.com/bearyjd/relance/pull/15) and
[#73](https://github.com/bearyjd/relance/pull/73), and [#17](https://github.com/bearyjd/relance/pull/17),
an older docs change that this page replaces.

## Skipped

These depended on #74, directly or through each other, and were not started:

- Retention of message bodies (P5-03). **Bodies are kept without limit until it exists.**
- Audit log. The table exists and nothing writes to it.
- Encrypted backups and a tested restore (P5-04).
- Compose hardening and its test (P5-08).

The webhook sink is not skipped but waived: the owner chose vault-only output.

## Known defects on `main`

None is fixed. The first two are **high**, as #13 rates them; the rest are medium or lower. Most were found
in review, the last two while checking these documents.

| Defect | Effect |
|---|---|
| **High:** the `invariants` job runs the base branch's tests in an environment built from the pull request's own `pyproject.toml` and `uv.lock` | A pull request can add a package that makes those tests pass. #13 fixes it |
| **High:** `guard` accepts any change to `Containerfile`, the Compose files or `.env` | A pull request can make the smoke test build and check a stand-in instead of Relance. #13 fixes it |
| No test sends a well-formed Codex tool event to the output check | P2-16 is not proven. The code does refuse such output, and no service uses it yet |
| A candidate highlight uses the stored subject even if the source message was edited afterwards (#67) | Text a sender edited away can reach Note to Self. No candidates are created today |
| Links in some Indic scripts, or with certain invisible characters, are not replaced in highlights (#67) | P3-08 is not met |
| Three filters that choose what a highlight announces have no test (#67) | A regression would go unnoticed |
| A merged contact's "Into" line can show an imported identity's marks as the Signal contact's (#68) | Confusing when choosing which merge to undo |
| With `compose.labelling.yaml`, a link at `data` or `data/eval` is followed (#63) | Message text could land outside the checkout. HUMAN_STEPS.md warns about it |
| The static send test would miss a WhatsApp gateway that sends on a plain GET (#72) | `main` has no such code |
| `podman compose down -v` leaves the `vault` volume (seen with podman-compose 1.5.0) | Notes stay on disk as plain text. podman takes `vault` for the existing `vault-db`, so the volume never gets the project's label. HUMAN_STEPS.md gives the extra command; renaming the volume would fix it |
| `ci/protect-main.sh` does not list the `eval` check | Running it makes `eval` optional. HUMAN_STEPS.md says how to put it back |

Parts of [DESIGN.md](DESIGN.md) that are not built: extraction dispatch and automatic closing of items,
the daily call budget, `draft`, few-shot use of corrections, the voice note item, "maybe done" from a
reaction, an alert when Relance restarts, purge, retention, backups and the audit log.

## Repository

| Item | State |
|---|---|
| `main` protection | 11 required checks including `guard` and `eval`, up-to-date branches, linear history, no force push, admins included |
| Phase 0, P1 and earlier P2 work | merged in #1 to #57. The last fixes in #2 were never re-reviewed: `reviews/feat-p1-ci-and-guards-disposition.md` |
| Releases | none. Publishing waits for the owner's approval in the `release` environment |

Earlier handoffs are in this file's git history.

## Untested against real services

**Relance has never run against a real account, message, model or server.** The one exception is a probe
of the Claude and Codex command-line tools on 15 December 2026, recorded in DESIGN.md. Check first what
comes first here:

1. **signal-cli and a linked Signal account.** Linking, the daemon options, the socket permissions, the
   live Compose overlay and the read-only contract check have only run against `fake-signal`, which
   encodes our reading of signal-cli. Delivery of real messages, edits, deletes and group events is
   unproven.
2. **Note to Self on a phone.** Whether commands arrive in the expected shape, and whether highlights
   notify you, with or without `RELANCE_SIGNAL_NOTIFY_SELF`.
3. **Tailscale Serve** in front of the web page, and signing in from a phone.
4. **A real WhatsApp export.** The format, the English system phrases and the date variants come from
   documentation.
5. **ntfy**, for both the link alert and the ping.
6. **Upgrade of a database with real data,** and any restore from a copy. The upgrade steps, copy
   included, were run once from revision 0015 to 0023 on a simulator stack with no conversations stored.
7. **Any language model.** Claude, Codex, Ollama and OpenAI-compatible providers were tested with
   responses written by hand. Eval numbers come from the rule-based `FakeLLM` and say nothing about
   real quality.
8. **The WhatsApp bridge.** The adapter was tested against an in-process simulator. How a homeserver
   pages and how a bridge marks deletions and timers are assumptions taken from specifications and source.
9. **Obsidian or another vault reader** opening the notes.
10. **Rootful Docker** for the optional overlays, and the Codex or Claude worker container with a real
    sign-in.
11. **`release.yml`,** which has never run. It runs on a `v*` tag.
