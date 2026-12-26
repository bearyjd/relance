# P4: WhatsApp

## Scope
Channel tag end to end, export importer, bridge adapter behind a flag.

## Non-goals
Any outbound WhatsApp code. Media import. A whatsmeow or Baileys client. The Business API.

## Acceptance criteria
A ticked criterion names the test on `main` that proves it. An open one gives the reason.

- [x] P4-01 Items from WhatsApp show `[WA]` in UI and highlights and take the same commands.
  - Test: `tests/integration/test_channel_tag_db.py`: `test_whatsapp_commands_behave_like_signal_ones_and_are_marked`, `test_highlights_mark_whatsapp_items_and_candidates`, `test_every_web_view_marks_whatsapp_rows`.
- [x] P4-02 The parser handles iOS and Android variants, 12/24 h clocks, day-first and month-first dates, multi-line bodies, system lines and media placeholders. An ambiguous date order asks in the UI and never guesses.
  - Test: `tests/unit/test_whatsapp_export.py`: `test_every_variant_round_trips`, `test_ambiguous_order_is_reported_then_answered`; `tests/unit/test_import_browser.py`: `test_owner_confirms_dates_and_identity_before_anything_is_stored`. Never checked against a real export.
- [x] P4-03 Importing the same file twice adds nothing; a longer later export adds only the new messages; identical repeated lines are kept.
  - Test: `tests/integration/test_whatsapp_import_db.py`: `test_repeat_and_longer_imports_add_only_new_messages`, `test_generated_exports_import_once`.
- [x] P4-04 Import writes only into a conversation you chose and enabled; the upload never touches persistent disk (tmpfs) and is not kept.
  - Test: `tests/integration/test_whatsapp_import_db.py`: `test_disabled_conversations_refuse_at_every_step`, `test_the_web_role_cannot_write_messages_outside_the_import`; `tests/unit/test_import_browser.py`: `test_held_upload_expires_on_its_own`; `tests/smoke/check_whatsapp_import.sh`. The upload is held in memory, not on tmpfs.
- [x] P4-05 The bridge adapter is off by default, reads Matrix events only, and is tested against a simulator. UI and docs say "untested against the live service".
  - Test: `tests/invariants/test_bridge_reads_only.py`: `test_the_adapter_only_reads`, `test_the_adapter_is_off_by_default`; `tests/unit/test_bridge.py`: `test_the_web_form_exists_only_with_the_flag`; `tests/integration/test_bridge_db.py`.
- [x] P4-06 Invariant 1: a static test proves the tree has no WhatsApp or Matrix send, and a `[WA]` command sends only to your Signal self chat.
  - Test: `tests/invariants/test_no_other_channel_send.py`: `test_no_whatsapp_or_matrix_send_path`, `test_an_introduced_send_is_caught`; `tests/invariants/test_signal_send_shape.py`: `test_addressable_parameters_are_rejected`. `tests/invariants/test_no_send_on_get.py`: `test_every_read_over_http_is_listed` covers a gateway that sends on a plain GET.
- [x] P4-07 Cross-channel merge is suggested, never automatic.
  - Test: `tests/integration/test_merge_suggestions_db.py`: `test_nothing_changes_until_confirmed_and_undo_restores`.

## PRs
1. `channel-tag`. 2. `export-parser` + synthetic exports. 3. `export-import` + UI. 4. `bridge-adapter` + simulator. 5. `cross-channel-merge-suggestions`.

## Risks
- The export format is unverified; check one real export before trusting it.
- Ban risk for the bridge; stated in `HUMAN_STEPS.md`.
