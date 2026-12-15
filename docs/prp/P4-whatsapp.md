# P4: WhatsApp

## Scope
Channel tag end to end, export importer, bridge adapter behind a flag.

## Non-goals
Any outbound WhatsApp code. Media import. A whatsmeow or Baileys client. The Business API.

## Acceptance criteria
- [ ] P4-01 Items from WhatsApp show `[WA]` in UI and highlights and take the same commands.
- [ ] P4-02 The parser handles iOS and Android variants, 12/24 h clocks, day-first and month-first dates, multi-line bodies, system lines and media placeholders. An ambiguous date order asks in the UI and never guesses.
- [ ] P4-03 Importing the same file twice adds nothing; a longer later export adds only the new messages; identical repeated lines are kept.
- [ ] P4-04 Import writes only into a conversation you chose and enabled; the upload never touches persistent disk (tmpfs) and is not kept.
- [ ] P4-05 The bridge adapter is off by default, reads Matrix events only, and is tested against a simulator. UI and docs say "untested against the live service".
- [ ] P4-06 Invariant 1: a static test proves the tree has no WhatsApp or Matrix send, and a `[WA]` command sends only to your Signal self chat.
- [ ] P4-07 Cross-channel merge is suggested, never automatic.

## PRs
1. `channel-tag`. 2. `export-parser` + synthetic exports. 3. `export-import` + UI. 4. `bridge-adapter` + simulator. 5. `cross-channel-merge-suggestions`.

## Risks
- The export format is unverified; check one real export before trusting it.
- Ban risk for the bridge; stated in `HUMAN_STEPS.md`.
