# Status

As of 25 December 2026, `main` at `2e7dfb4`. Every check that runs on `main` passed there. `guard` runs only on
pull requests.

**In short:** Relance can store Signal conversations you choose, import WhatsApp exports, search them,
keep notes, run commands from Note to Self, send highlights there, erase old message text, purge a
person or conversation, log your security-relevant actions, and make encrypted backups. **It has only ever run on fictional data.** It finds
open loops and drafts replies **only in the simulator**, with a rule-based stand-in for a model. On a
real account extraction stays off. There, the only item a message creates by itself is "Voice note from" a contact.

**The build has stopped here.** Every roadmap item that does not wait for the owner is merged. The
definition of done in the brief is not met: three acceptance criteria are open, one of them waived in part. See
[what needs you](#blocked-needs-the-owner).

## Done in this run

Forty-seven pull requests merged from 22 to 25 December, from #58 to #106: forty-three with code or tests, below,
and the documents in #77, #92, #98 and #106. #106 also added the
[website](https://bearyjd.github.io/relance/). The first sixteen:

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

Since [#77](https://github.com/bearyjd/relance/pull/77):

| PR | What it added |
|---|---|
| [#61](https://github.com/bearyjd/relance/pull/61) | Writer that turns extraction output into items and note candidates in one transaction |
| [#82](https://github.com/bearyjd/relance/pull/82), [#87](https://github.com/bearyjd/relance/pull/87) | Extraction in the simulator's worker, with the owner's current corrections as examples |
| [#85](https://github.com/bearyjd/relance/pull/85) | Safety tests over the whole pipeline (P2-01 to P2-05, P2-08, P2-09) |
| [#88](https://github.com/bearyjd/relance/pull/88) | A reported withdrawal never closes an item; a Still open button |
| [#84](https://github.com/bearyjd/relance/pull/84), [#86](https://github.com/bearyjd/relance/pull/86) | `draft N` in the simulator, and the end-to-end demo `demo.sh` |
| [#78](https://github.com/bearyjd/relance/pull/78), [#89](https://github.com/bearyjd/relance/pull/89) | No edited sources or disguised links in highlights; one link rule for commands too |
| [#83](https://github.com/bearyjd/relance/pull/83) | Fixes for a linked labelling directory and merge marks, and a check for sends on GET |
| [#79](https://github.com/bearyjd/relance/pull/79) | Message text erased 90 days after it was stored |
| [#74](https://github.com/bearyjd/relance/pull/74), [#91](https://github.com/bearyjd/relance/pull/91) | Purge of a contact or conversation |
| [#81](https://github.com/bearyjd/relance/pull/81) | Hardened Compose services, with a test for each setting |
| [#90](https://github.com/bearyjd/relance/pull/90) | `age`-encrypted backups, and a restore into an isolated copy |
| [#80](https://github.com/bearyjd/relance/pull/80) | Audit log, shown as Activity log. Also closes a hole in every database function: see [below](#a-security-fix-to-know-about) |
| [#93](https://github.com/bearyjd/relance/pull/93) | Tests for P1-07, P1-13, P2-12 and P2-16 |
| [#95](https://github.com/bearyjd/relance/pull/95) | A test that the gateway, which holds every message before the allowlist applies, keeps no trace of one. No leak was found |
| [#94](https://github.com/bearyjd/relance/pull/94) | Voice note items, and "maybe done" from your reaction, both without a model |
| [#96](https://github.com/bearyjd/relance/pull/96) | Today ordered by the item score |
| [#97](https://github.com/bearyjd/relance/pull/97) | The notes volume renamed, so that `down -v` removes it |
| [#99](https://github.com/bearyjd/relance/pull/99) | An ntfy notice when messages on their way may have been lost |
| [#100](https://github.com/bearyjd/relance/pull/100) | Search finds pending note candidates |
| [#101](https://github.com/bearyjd/relance/pull/101), [#102](https://github.com/bearyjd/relance/pull/102) | Simulator only: a 2 minute wait for a VIP or urgent text, and a daily limit on model calls |
| [#103](https://github.com/bearyjd/relance/pull/103) | The 30 day review window no longer depends on a session's time zone |
| [#104](https://github.com/bearyjd/relance/pull/104) | The labelling page refuses a `data` that is a link |

Reviews in this run were done by fresh Claude agents, not by Codex or any other independent model family.
A pull request got at most three rounds; the owner allowed up to three more each for #61, #74, #80 and #95. The reports are
not in `reviews/`; open findings and accepted limits are listed below and in [WAIVERS](reviews/WAIVERS.md).

| Phase | Criteria with a passing test | Open |
|---|---|---|
| [P1 Ingest](prp/P1-ingest.md) | 16 of 16 | none |
| [P2 CRM and knowledge](prp/P2-crm-knowledge.md) | 18 of 18 | none |
| [P3 Relay and commands](prp/P3-relay-commands.md) | 11 of 12 | P3-11, waived in part |
| [P4 WhatsApp](prp/P4-whatsapp.md) | 7 of 7 | none |
| [P5 Hardening](prp/P5-hardening.md) | 9 of 11 | P5-10, P5-11 |

Each criterion names its test or the reason it is open. `tests/unit/test_docs.py` checks that, this table, and the
settings, files, links and tests that the documents name. It cannot tell whether a sentence is true.

### A security fix to know about

Until migration 0031 (#80), a service that had been taken over could run its own code as the owner of the
database. PostgreSQL looks among temporary objects first unless a function says otherwise, and none did. In a test
on the branch of #80, the web role created a temporary type called `uuid`, called the purge function, and so
deleted the new audit log. This needs SQL access as a service role; no web page is known to give it. Every
database function now looks at temporary objects last, and
`tests/integration/test_audit_db.py`: `test_every_function_looks_for_temporary_objects_last` holds later
migrations to it.

## Blocked: needs the owner

| What | State | Waiting on it |
|---|---|---|
| External provider dispatch | Undecided. A database lock cannot guarantee that consent still holds at the instant text is handed to another program. Accept that, or require an enforceable limit first | Any real model, and so extraction and drafts on a real account |
| [#13](https://github.com/bearyjd/relance/pull/13), fix for two high-severity gaps in the merge checks | Changes gate files, so only the owner can merge it. Until then both gaps are open on `main` (see [Known defects](#known-defects-on-main)) | No feature, but trust in green checks: merge it before other pull requests |
| P5-10 and P5-11 | P5-10 asks that the documents match the code. Names are tested, sentences were only read. P5-11 waits for P5-10 | The definition of done: accept P5-10 as it is, or say what more it needs |
| Real accounts | Only the owner can link Signal, export a WhatsApp chat or run a bridge: [HUMAN_STEPS](HUMAN_STEPS.md) | Every item under [Untested](#untested-against-real-services) |

Also open: dependency updates [#15](https://github.com/bearyjd/relance/pull/15) and
[#73](https://github.com/bearyjd/relance/pull/73), and [#17](https://github.com/bearyjd/relance/pull/17),
an older docs change that this page replaces.

## Known defects on `main`

None is fixed. The first two are **high**, as #13 rates them; the rest are medium or lower.

| Defect | Effect |
|---|---|
| **High:** the `invariants` job runs the base branch's tests in an environment built from the pull request's own `pyproject.toml` and `uv.lock` | A pull request can add a package that makes those tests pass. #13 fixes it |
| **High:** `guard` accepts any change to `Containerfile`, the Compose files or `.env` | A pull request can make the smoke test build and check a stand-in instead of Relance. #13 fixes it |
| **Medium:** the `test` job took 14 min 33 s on `14533dc`, and its limit is 15 minutes. Runs on `main` on 24 and 25 December took about 7 to 14.5 minutes | A slow run fails without a real error and blocks merging. The limit is in a workflow file, so only the owner can raise it: see [Changing a gate](HUMAN_STEPS.md#changing-a-gate) |
| **Medium:** if signal-cli confirms your account but refuses to start receiving, the gateway counts every new try as lost messages (#99) | With an ntfy topic, `Relance: intake interrupted, check Signal` comes every hour until signal-cli is repaired |
| **Medium:** the short wait knows only a few ways to name a deadline (#101): "by Friday" and "by 5pm", but not "by next week", "by Oct 5" or "this Friday" | Such a message waits the normal 10 minutes. Simulator only |
| **Medium:** no test fails if urgent text in an older, already processed message shortens the wait (#101) | The code is right today, but a later change could break it unnoticed |
| `ci/protect-main.sh` does not list the `eval` check | Running it makes `eval` optional. HUMAN_STEPS.md says how to put it back |

Not built from [DESIGN.md](DESIGN.md): extraction and drafts with a real model. The webhook sink is waived: the owner chose vault-only output.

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
4. **Backup and restore of real data.** The smoke test restores fictional data into a second project. The
   steps for a new machine, and the timer that repeats backups, have no test. Try a restore before you rely on it.
5. **Purge and retention at real size.** Tested on databases built for the tests only.
6. **A real WhatsApp export.** The format, the English system phrases and the date variants come from
   documentation.
7. **ntfy**, for both the link alert and the ping.
8. **Upgrade of a database with real data.** The written steps were run once, from revision 0015 to 0023,
   on a simulator stack with no conversations stored. `main` is now at 0035. The step that moves notes to the
   renamed volume was run on its own, with one fictional note.
9. **Any language model.** Claude, Codex, Ollama and OpenAI-compatible providers were tested with
   responses written by hand. Eval numbers, items and drafts come from the rule-based `FakeLLM` and say
   nothing about real quality.
10. **The WhatsApp bridge.** The adapter was tested against an in-process simulator. How a homeserver
    pages and how a bridge marks deletions and timers are assumptions taken from specifications and source.
11. **Obsidian or another vault reader** opening the notes.
12. **Rootful Docker** for the live, bridge and labelling overlays, and the Codex or Claude worker container
    with a real sign-in.
13. **Memory and CPU limits** under real load. No service restarts by itself after it is killed.
14. **`release.yml`,** which has never run. It runs on a `v*` tag.
