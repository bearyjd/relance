# P3: Relay and commands

## Scope
Command grammar and parser, all highlight types and rules, quiet hours, caps, batching, deep links, loop prevention, vault and webhook sinks, scheduler.

## Non-goals
Sending to anyone else, in any form. Natural-language commands.

## Acceptance criteria
- [ ] P3-01 Every verb in DESIGN has parse and execute tests, typed and quote-replied; each gets a one-line acknowledgement.
- [ ] P3-02 A fuzzed non-matching string executes nothing and gets no reply.
- [ ] P3-03 Commands from any conversation but your own chat never execute, including every adversarial corpus case.
- [ ] P3-04 Invariant 3: replaying every relay output back into the gateway creates no message, item, candidate or command.
- [ ] P3-05 A repeated or >24 h old command is not executed.
- [ ] P3-06 Digest: top N oldest first plus due today. Instant alert for VIP ask or explicit deadline. Stale nudge, candidate batch, weekly review.
- [ ] P3-07 Under a simulated clock: nothing is sent in quiet hours, the daily cap holds, batching coalesces, DST changes neither duplicate nor skip a digest.
- [ ] P3-08 With default settings no highlight contains message body text or a URL taken from a message.
- [ ] P3-09 `draft N` returns text to your own chat only.
- [ ] P3-10 Vault output neutralises embeds, remote images, HTML and code fences; a path-traversal subject stays inside the vault.
- [ ] P3-11 Webhook posts are HMAC-signed; retraction removes vault files and posts a retract.
- [ ] P3-12 The end-to-end demo shows items and candidates, posts a digest to the fake Note to Self, and runs `done`, `snooze`, `approve`.

## PRs
1. `command-grammar`. 2. `command-exec` + quote-reply. 3. `loop-prevention`. 4. `highlights` + rules. 5. `scheduler`. 6. `ntfy-ping` + notifySelf setting. 7. `vault-sink`. 8. `webhook-sink`. 9. `demo-script`.

## Risks
- Whether a Note to Self message notifies your phone cannot be tested without it.
- Signal length limits: highlights are capped at 1,800 characters.
