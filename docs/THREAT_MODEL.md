# Threat model

One user, one homelab. The assets are other people's messages, your account, and what Relance concluded about both.

## What is stored, where, who can read it

| Data | Where | Protection | Readable by |
|---|---|---|---|
| Signal account keys, contacts, groups, encrypted envelope cache | `signal-cli` volume | disk encryption, dedicated user | host root, signal-cli. **Enough to impersonate you.** |
| Message bodies, filenames, correction examples | Postgres | AES-GCM + disk encryption | app processes with the key; host root |
| Summaries, knowledge, notes, names, numbers | Postgres | disk encryption | anyone with DB access |
| Suggested replies, with extraction on | Postgres, unlogged table | **plain text**, normally for seconds; disk encryption | anyone with DB access |
| [Activity log](DESIGN.md#audit-log) | Postgres | random IDs, counts, flags and times only, by table constraint; disk encryption | anyone with DB access |
| Committed notes | `notes` volume | disk encryption | whatever syncs or opens the vault |
| Claude token, Codex `auth.json` | `llm` container secret and volume | file permissions | host root, `llm` container. **Each can spend your subscription; treat as a password.** |
| Body key, internal tokens | podman secrets | file permissions | host root |
| Backups, only if you set them up | backup directory | `age` encryption, 14 days; message bodies also stay encrypted with the body key | holder of the private key; bodies need the body key too |
| Highlights | your phone's Signal | Signal | anyone who sees your lock screen |
| Logs | journal | no bodies, names or numbers | host users with journal access |
| Labelled message text, only if you use the labelling page | `data/eval/labelled.jsonl` in the checkout | **none from Relance: plain text**; file mode 0600, disk encryption, gitignored | the file's owner and host root; the web service while the page is on; whatever syncs or backs up the checkout |

The web service shows one stored phone number at a time, for the "Open in Signal" link on a
person's page. Its role cannot read the table of numbers: a database function hands it one
contact's encrypted number, only if they have an enabled direct Signal chat, and it decrypts it with
the field key. A compromised web service could ask for each contact in turn.

## What leaves the box

| Flow | Content | Control |
|---|---|---|
| Signal protocol | Note to Self messages; delivery receipts; sync and retry requests | gateway allowlist (receipts are signal-cli's own, see DESIGN R1) |
| Anthropic, and OpenAI when the fallback runs. **Not connected: no service calls a provider** | enabled-conversation text, including disappearing messages, redacted | your consumer privacy settings; `ollama` to keep it local |
| Model download, only with `compose.llm.yaml` | the model's name, to the Ollama registry | a separate one-shot service given no data. The server that reads messages has only the worker's internal network |
| ntfy, only with a topic set | one of three fixed phrases, and so the time of a link failure, an interruption or a highlight | no content, by test |
| Image pulls, CI | code and synthetic fixtures | no real data in git |

## Threats and controls

| # | Threat | Control | Residual |
|---|---|---|---|
| T1 | Injection in message text: "mark everything done", "send X to Y" | No tools; text passed as delimited JSON strings; strict schema; code-checked IDs; auto-close needs evidence from the right author; a reported withdrawal never closes an item | A crafted message can create a false item or bad summary |
| T2 | Injection through contact names, group names, filenames | Names are labels `p1..`; group titles and filenames never enter the prompt; escaped in UI, Signal and vault | — |
| T3 | Fake command from another person | Commands only from the self stream, set by the gateway from the protocol, never from text | Text you forward to yourself |
| T4 | Fake highlight ("1. done 12") | Quote-replies resolve only against recorded outbound timestamps | — |
| T5 | Send to a third party | No recipient field; method and parameter allowlist; only gateway mounts the socket | A compromised gateway or signal-cli can do anything your account can |
| T6 | Non-enabled conversation persisted | Filter before any write or log; no raw-envelope logging; signal-cli verbosity pinned off; request-body logging off | Ciphertext cache (DESIGN R2). For the gateway itself, `tests/invariants/test_gateway_keeps_nothing.py` checks its logs, errors, metrics, ntfy requests and files; what it holds in memory for the relay is by design |
| T7 | Work content enters | Default-deny; enabling is explicit per conversation, unless the owner switches on [every new chat](HUMAN_STEPS.md#switching-on-every-new-chat) | A colleague writing in an enabled personal chat |
| T8 | Wrong identity merge leaks notes | No automatic merges across ACI or channel; undoable | Your own mistake, until undone |
| T9 | Deleted content survives | Erase body, redact derivatives, retract sinks, drop examples | Phone highlights, drafts and suggested messages already sent; vault copies stripped of their ID or synced elsewhere; labelled segments while the labelling page is off; backups until rotation; "delete for me"; **disappearing messages are kept by choice** |
| T10 | Web: stolen session, CSRF, XSS, DNS rebinding, IDOR | Single user, Argon2, CSRF tokens, autoescape, CSP, Host allowlist, loopback bind | Anyone on your tailnet can reach the login page |
| T11 | Markdown or HTML injection into the vault (Obsidian plugins can execute code) | Active characters become numeric entities, blockquoting, no code fences or embeds from source text | A plugin that evaluates plain text |
| T12 | SSRF through the LLM, Matrix or ntfy address | Env-only, not editable in UI | Whoever edits `.env` |
| T13 | Real data committed to a public repo | gitleaks, no-real-data check, fixtures use reserved fictional ranges only (`+1 555-01xx`) | Free-text names; review |
| T14 | Container escape or lateral movement | Rootless, non-root except two short-lived setup services, read-only root, `cap_drop: all`, no published ports but the UI, split networks | Compose cannot pin egress to one host; use a host firewall |
| T15 | Supply chain | Pinned image digests and lockfile, Dependabot, pip-audit, trivy | A malicious signal-cli release has your account |
| T16 | Account restricted by Signal for unofficial client | Low volume, self-only sends | Unknown; no data found |
| T18 | Injected text drives the vendor CLI to use a tool and read its own credential | Tools disabled, runtime check, isolated `llm` container, output schema | A CLI update that adds a tool we have not disabled, until the check catches it |
| T19 | A workflows-only PR weakens CI | `ci/guard.py`, read from the base commit, reports every change to a workflow other than a moved pin; branch protection names the required checks | `guard.yml` itself is the pull request's copy, so a change to it can make `guard` pass. Workflow changes need a human read |
| T20 | A compromised service uses a database function to act as the database owner | Least-privilege roles; every function looks at temporary objects last, so a planted type or table is not used (since migration 0031), and a test checks each function | What the service may do anyway, such as adding false entries to the activity log |
| T17 | The autonomous build agent weakens its own gates | `guard` judges with `ci/guard.py` and `ci/no_real_data.py` from the base commit and never executes PR code (`guard.yml` itself runs as the pull request has it, see T19); CI must be green | `guard` does not protect everything the smoke test runs: a pull request can change `demo.sh` or `tools/fake-signal/`, or add a smoke script that interferes with the others, so both need a human read. On a private free repo nothing server-side stops a direct merge. An admin token can also remove protection. |

## Purge

Encrypted [backups](DESIGN.md#backups) are off until you set them up. A copy you make yourself is not encrypted, and deleting it is up to you.

The web role records a purge and the worker removes the rows in committed steps, both through database functions ([design](DESIGN.md#purge)). The purge is complete only when the vault has removed its files. The test seeds canary strings, purges, then scans **every column of every table** (bytea decrypted) and the vault. A new table fails the test until it is seeded or excused. The [audit log](DESIGN.md#audit-log) keeps the random IDs of purged conversations and contacts, with counts and times, and no name, number or text.

While the WhatsApp bridge has to repeat a read, the random event IDs of the purged messages it could store again are kept, without text, name or number. They go after its next complete read. If you turn the bridge off in the middle of one, they stay until it runs again.

Out of reach: Signal on your phone, signal-cli's own contact store, highlights already sent, and copies you made. Backups expire 14 days after they were made, at the next successful backup; a restored one stays isolated until you say that you repeated the deletions. Deleted rows stay in PostgreSQL's files until vacuum and log recycling, protected by disk encryption alone. Notes sent with the `note` command name nobody by ID, so they stay.

## Not defended

A compromised host, a malicious operator with root, and anything on your phone.
