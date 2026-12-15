# Claude Code prompt: Relance (plan once, then build to the end)

> **Owner amendments (2026-12-15), which override the text below:** invariant 5 (disappearing messages are kept); LLM calls use the owner's Claude and Codex subscriptions through their command-line tools, with no API keys; readings R1-R4 in `DESIGN.md` are accepted. See `DECISIONS.md`.

**How to run it**

1. Create an empty repo named `relance` and open it inside one of your podman agent containers. Give the container a GitHub token scoped to this one repo, plus the Codex CLI. Give it no Signal or WhatsApp credentials.
2. Session 1, plan mode: `claude --permission-mode plan`, then paste everything below the line. Answer its questions and approve the plan.
3. Session 2, autonomous: `claude --dangerously-skip-permissions`, then say: `Plan approved. Execute docs/prp/ per the Autonomous build section. Do not stop until a stop condition is met.`
4. When it finishes, follow `docs/HUMAN_STEPS.md` (link the device, pick conversations, label the eval set).

---

You are designing and then building **Relance**, a self-hosted personal follow-up CRM and knowledge tool. It ingests my Signal messages (and later WhatsApp), works out who asked me for what and what I have not yet done, distills durable knowledge, and gives me a web UI plus a Signal "Note to Self" control channel.

This prompt has two modes:
- **Plan mode (now):** produce the design docs and PRPs listed under "Phase 0", ask me every open question in one batch, and wait for approval. This is the only approval gate.
- **Autonomous mode (after I say "Plan approved"):** build every phase end to end without asking me anything, following "Autonomous build" below, until the definition of done or a stop condition is reached.

## Problem
I get a huge volume of messages every day. I lose track of (a) requests people made of me, (b) commitments I made ("I'll send that Monday"), and (c) threads where the other person is waiting on me. I want a trustworthy inbox of open loops, not another chat client.

## Naming and repo layout
One repo named `relance` (AGPL-3.0), a monorepo. Ingest, CRM, knowledge, relay and web UI are internal modules (`relance/ingest`, `relance/crm`, `relance/knowledge`, `relance/relay`, `relance/web`), not separate repos or brands. Do not reuse the names of my other projects. PRPs live in `docs/prp/`, one per phase.

## Hard constraints
- Self-hosted on my homelab, rootless podman, compose-compatible. No third-party SaaS in the message path except an LLM call, which must be swappable for a local model (Ollama or any OpenAI-compatible endpoint) by config. Keep a "redact before sending" hook.
- AGPL-3.0, public repo. No secrets and no personal data in git, ever. `.env.example` only. All fixtures are synthetic.
- Python 3.12 + FastAPI, Postgres, server-rendered web UI (HTMX unless you justify otherwise), mobile-friendly.
- Message store encrypted at rest (disk encryption documented at minimum; pgcrypto for message bodies if practical).
- Official or work content must not enter this system. Default-deny ingest: only conversations I explicitly enable are stored. Messages from non-enabled conversations are dropped before they touch disk.
- Web UI reachable only over Tailscale/VPN or behind SSO. No public exposure by default.

## Invariants (never weaken these; they are the safety case)
These are enforced in code and by tests in `tests/invariants/`. In autonomous mode you may add to that directory but never delete, skip, loosen or mark as expected-failure anything in it, and never edit CI workflows to make a failing check pass.
1. **Outbound allowlist.** The relay is the only code path that can send. It can send only via Signal, only to my own account (Note to Self). Any other recipient, any group, any WhatsApp send raises. Enforced at the adapter layer, not by convention.
2. **Default-deny ingest.** A message from a conversation that is not on the allowlist is never persisted, logged or sent to an LLM.
3. **No loop.** Messages the relay sent are tagged and never re-ingested as asks or knowledge.
4. **Commands are data-safe.** Only a fixed grammar of commands in Note to Self is executed. Message text from other people is never interpreted as a command and is passed to the LLM only as quoted, delimited data. Extraction output is schema-validated; an LLM response can create or update Items and Knowledge candidates and nothing else (no sends, no settings changes, no deletes).
5. **Deletes propagate.** Remote deletes remove the stored body and flag derived items. *(Amended by the owner 2026-12-15: disappearing messages are kept after their timer and treated like any other message. The original wording also erased them.)*
6. **Purge works.** Purging a contact or conversation removes messages, items, notes and embeddings, with a test that proves nothing remains.
7. **No real data in git.** A CI check fails on anything that looks like a real phone number, a signal-cli data directory, or a `.env` file.

## Architecture
```
Signal app (phone, primary)
   | linked device (QR link)
signal-cli (daemon, JSON-RPC, own container + volume)
   |
ChannelAdapter interface  <-- SignalAdapter, WhatsAppExportAdapter, WhatsAppBridgeAdapter
   |
Ingest service -> normalized Message table (channel-agnostic) + event stream
   |
Extraction pipeline (one pass, two outputs):
   1. thread/segment grouping
   2. LLM extraction ->
        Items: {kind: ask|commitment|question|waiting_on_them|fyi, who, summary,
                due_hint, source_message_ids, confidence}
        Knowledge candidates: {kind: person_fact|decision|recommendation|link|reference,
                subject, text, source_message_ids, confidence}
   3. resolution detection (I replied, I said done, they withdrew)
   4. dedupe/merge, scoring (age, sender importance, explicit deadline)
   |
Postgres: contacts, conversations, messages, items, item_events,
          knowledge_candidates, notes, settings, corrections, audit_log
   |
   +-- Web UI: Today, Waiting-on-me, Waiting-on-them, Knowledge review queue,
   |     Contacts (items and notes side by side), Search, Settings
   +-- Relay -> Signal Note to Self: highlights out, commands in
   +-- Knowledge sinks: Markdown vault (Obsidian-compatible), webhook
   +-- Scheduler: digests, stale nudges, link health check (alerts via ntfy)
```

## Two consumers, one ingest layer
Ingest is a standalone service with a read API and an event stream. The CRM consumer and the knowledge consumer sit on top and can each be disabled or moved to another host without touching the other. Knowledge is toggled per conversation, cites source message IDs, goes through a review queue before a note is committed, and obeys the same allowlist and retention rules. Contact notes and CRM items cross-link by contact ID.

## Surfaces
- **Web UI:** the primary workspace. One-click Done / Snooze / Not-a-task / Wrong on items; Approve / Reject / Edit on knowledge candidates. Every item and note shows its source messages and confidence.
- **Highlights relay to Note to Self:** daily digest (top N open loops, oldest first, plus anything due today); instant alert for a new ask from a VIP contact or with an explicit deadline; stale nudge; batched knowledge candidates awaiting approval; weekly review. Per-type rules: schedule, thresholds, VIP list, quiet hours, a hard daily cap, batching.
- **Commands in Note to Self:** each highlight is compact, numbered, and deep-links to the web UI. I reply `done 12`, `snooze 12 tue`, `why 12`, `who Dana`, `open`, `digest`, `approve 5`, `reject 5`, `note <text>`, `find <query>`, `ignore <contact>`, `draft 12` (returns a suggested reply for me to copy and send myself), or quote-reply to a highlight with the same verbs. One-line acknowledgement per command. Unrecognized text is ignored.
- **Signal Note to Self is the single control plane for all channels.** WhatsApp-origin items appear there tagged `[WA]` and take the same commands. WhatsApp never sends anything in any phase.
- Highlights carry summaries and names only by default, not message bodies, since they show on my lock screen. Configurable.

## Design questions to resolve in the design doc (recommendation and trade-off for each)
1. **Signal access.** signal-cli as a linked device. Verify against current signal-cli docs and report what you found on: the linking flow, whether pre-link history is available, linked-device inactivity expiry, the linked-device cap, and account risk of an unofficial client.
2. **Message types.** Attachments, voice notes, reactions, edits, deletes, disappearing messages, groups, stories, calls. Specify handling for each.
3. **Extraction quality.** Labeled eval set format (JSONL), precision/recall script, the extraction prompt and structured-output schema.
4. **Correction loop.** My corrections are stored and fed back as few-shot examples.
5. **Identity.** Numbers and UUIDs to contacts, number changes, duplicate merge, cross-channel merge (same person on Signal and WhatsApp).
6. **Threat model.** What is stored, where, who can read it, what leaves the box, prompt injection via message text, purge.
7. **WhatsApp route.** Compare (a) chat export import, (b) mautrix-whatsapp bridge into Matrix, (c) whatsmeow or Baileys as a linked device. Document ban risk. Default: exports first, bridge second, read-only always. Never the Business API.

## Phase 0 (plan mode, the only gate)
Write, then stop:
1. `docs/DESIGN.md`, `docs/THREAT_MODEL.md`, `docs/SCHEMA.sql`, `docs/EVAL.md`, the Item and Knowledge state machines.
2. One PRP per phase in `docs/prp/` (`P1-ingest.md` … `P5-hardening.md`), each with scope, non-goals, acceptance criteria written as testable statements, the PR breakdown (small PRs, each independently green), and risks.
3. `docs/prompts/review.md`: the adversarial Codex review prompt (see below).
4. A single batch of questions for me: which conversations to enable first, LLM provider (cloud vs local) and model, how the UI is exposed, digest time and quiet hours, VIP list approach, vault path or webhook for knowledge, retention period. Give a default for each. In autonomous mode, any unanswered question uses the default and is recorded in `docs/DECISIONS.md`.

## Autonomous build (after "Plan approved")

### Ground rules
- Work through the PRPs in order: P1, P2, P3, P4, P5. Do not ask me anything. When a decision is needed, pick the option most consistent with the design doc, record it in `docs/DECISIONS.md` with a one-line reason, and continue.
- You have no access to my Signal or WhatsApp accounts and must not try to get it. Everything is built and tested against simulators and synthetic data (below). Never put real names, numbers or messages in the repo.
- Keep a running `docs/STATUS.md`: phase, PRs merged, PRs open, findings waived, what is blocked. Update it on every merge so I can read progress at a glance.
- Commit small. Conventional commits. One concern per PR.

### Test doubles to build first (P1, PR 1 to 3)
- **`tools/fake-signal`:** a container that speaks the same JSON-RPC surface of signal-cli that Relance uses (receive stream, send, sync messages for Note to Self, edits, remote deletes, reactions, disappearing timers, group messages, link-state changes). Pin the real signal-cli version you modeled and record the API shapes in `docs/signal-cli-contract.md` so drift is detectable later. Also write the contract tests so they can be pointed at a real signal-cli by env var; I will run that after linking.
- **Synthetic corpus:** a generator for a few thousand realistic messages across about 40 fictional contacts and groups with planted ground truth: asks, commitments, questions, resolved and unresolved loops, deadlines, knowledge-worthy facts, noise, plus adversarial messages (prompt injection attempts, fake commands, messages that imitate relay highlights). Deterministic by seed.
- **`FakeLLM` provider:** deterministic, rule-based, used in CI so tests need no network or key. The real providers (OpenAI-compatible, Ollama) sit behind the same interface with recorded-response tests.
- **Synthetic WhatsApp exports** in the real export text format, including multi-line messages, media placeholders, and locale date variants.

### Per-PR loop (run this for every PR)
1. Branch `feat/<phase>-<slug>` from `main`.
2. Implement with tests. Run the full local check (`make check`: lint, types, unit, integration against fake-signal, invariants) until green.
3. Adversarial review: `codex exec "$(cat docs/prompts/review.md) Target: git diff main...HEAD"`. Save output to `docs/reviews/<branch>-<n>.md`.
4. Fix every critical and high finding. Medium findings: fix, or record in `docs/reviews/WAIVERS.md` with a reason. Re-run Codex. Maximum 3 rounds; if high findings remain after round 3, stop work on that PR, label it `needs-human`, write up the disagreement, and move to the next PR that does not depend on it.
5. Push, open the PR with `gh pr create` (body: what, why, acceptance criteria met, review rounds, waivers).
6. `gh pr merge --auto --squash`. The merge happens only when all required checks are green. If CI fails, read the logs, fix, push. Maximum 5 CI fix attempts per PR, then `needs-human` and move on.
7. After merge: pull `main`, update `docs/STATUS.md`, next PR.
If the Codex CLI is unavailable or errors, do not skip review silently: spawn a fresh subagent with no context except `docs/prompts/review.md` and the diff, mark the review as "fallback reviewer" in the PR body, and continue.

### The Codex review prompt (`docs/prompts/review.md`) must tell the reviewer to
Assume the author is wrong, ignore style, and attack: the outbound allowlist (any path that sends to anyone but me); default-deny ingest (any path where a non-enabled conversation touches disk, logs or the LLM); prompt injection through message text, contact names, group names and attachment filenames; command parsing (spoofed commands, quote-reply confusion, relay loop); identity merge errors and their privacy impact; delete and purge completeness; secrets and real data in git; web UI auth, CSRF, IDOR; LLM output handling; retention; container and compose hardening; and any test that was weakened in the diff. Output: numbered findings with severity, exploit sketch and concrete fix.

### CI/CD workflows (`.github/workflows/`, built in P1 PR 1, before any feature code)
- `ci.yml` (required): ruff, mypy, pytest unit, integration against fake-signal and Postgres services, `tests/invariants/`, coverage floor, container builds, compose smoke test (bring the stack up, ingest the synthetic corpus, assert expected items exist, assert no send to any recipient but self).
- `security.yml` (required): gitleaks, pip-audit, bandit or semgrep, trivy on images, the no-real-data check.
- `eval.yml` (required from P2): run extraction on the synthetic corpus with `FakeLLM`, fail if precision or recall drops below the committed baseline; publish the numbers as a PR comment.
- `guard.yml` (required): fail if a PR deletes or skips anything under `tests/invariants/`, lowers the coverage floor or eval baseline, or edits `.github/workflows/` together with non-workflow code.
- `codex-review.yml` (optional): adversarial review in CI as a second opinion. Verify the current supported way to run Codex in GitHub Actions before writing it; if it needs a secret I have not set, leave it disabled with a note in `docs/HUMAN_STEPS.md`.
- `release.yml`: on tag, build and push images to GHCR, generate SBOM and changelog.
- Set up with `gh`: enable auto-merge, protect `main` (required checks above, linear history, no force push, no direct pushes). If branch protection is not available on the repo, say so in `docs/STATUS.md` and enforce the same gate yourself by never merging without green checks.
- Dependabot or Renovate config, grouped updates.

### Phase scope in autonomous mode
- **P1 Ingest:** test doubles, CI, schema and migrations, SignalAdapter, default-deny allowlist, message-type handling, deletes and timers, identity, minimal web UI (conversations, messages, allowlist settings), link health check with ntfy alert, the link runbook.
- **P2 CRM + knowledge together:** shared extraction pipeline with both outputs, resolution detection, dedupe and scoring, eval harness and baseline, real LLM providers behind the interface, redaction hook, Items UI, knowledge review queue, contact pages, correction loop with few-shot feedback, search.
- **P3 Relay and commands:** Note-to-Self command grammar and parser, all highlight types with rules, quiet hours, caps and batching, deep links, loop prevention, vault and webhook sinks, scheduler.
- **P4 WhatsApp:** channel tag end to end; the export importer fully built and tested (idempotent re-import, dedupe against earlier imports); a bridge adapter (per the design decision) built behind a feature flag, off by default, tested only against a simulator and clearly marked untested against the live service. No outbound WhatsApp code exists at all.
- **P5 Hardening:** backups and restore test, retention jobs, purge tools, audit log, metrics and health endpoints, structured logs with message bodies excluded, rate limits, compose hardening (read-only root, dropped caps, non-root users, no published ports beyond the UI), upgrade notes, full docs.

### Stop conditions
Stop and write a clear note at the top of `docs/STATUS.md` when: all phases are merged and the definition of done is met; or every remaining PR is blocked or `needs-human`; or an invariant cannot be satisfied without changing the design; or a step would require a real account, a real credential, or real message data; or you find real personal data in the repo (stop immediately, do not push).

### Definition of done
- `main` is green; every PRP acceptance criterion is checked off or listed as waived with a reason.
- `podman compose up` on a clean machine brings up the stack against fake-signal; the end-to-end demo script ingests the synthetic corpus, shows items and knowledge candidates in the UI, posts a digest to the fake Note to Self, and executes `done`, `snooze` and `approve` commands.
- `docs/HUMAN_STEPS.md` lists exactly what I must do, in order: switch compose from fake-signal to real signal-cli; link the device (QR); run the contract tests against real signal-cli and paste failures back to you; enable conversations; set the LLM provider and key or local model; set ntfy topic; label the eval set (with a small labeling UI or script you provide); optional WhatsApp export import; optional bridge pairing with the risk stated.
- `docs/STATUS.md` ends with an honest list of what is untested against real services and what you would check first.
