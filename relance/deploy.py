"""Initialize per-service Compose volumes and launch fixed application entrypoints."""

import hashlib
import json
import os
import secrets
import sys
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import quote
from uuid import UUID

from argon2 import PasswordHasher
from psycopg import sql
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.exc import SQLAlchemyError

from relance.db import backup
from relance.db.limits import LIMITS
from relance.db.migrate import migrate
from relance.extraction.mode import extraction_mode
from relance.logs import configure

ROOT = Path("/run/relance")
UID = 10001
SIMULATOR_OWNER = "00000000-0000-4000-8000-000000000001"
APPS = {
    "web": "relance.web.browser:from_env",
    "ingest": "relance.ingest.app:from_env",
    "gateway": "relance.relay.gateway.app:from_env",
    "worker": "relance.worker:from_env",
    "relay": "relance.relay.app:from_env",
    "vault": "relance.knowledge.vault:from_env",
}


def secret(name: str) -> Path:
    return ROOT / name / "value"


def install_secret(name: str, value: bytes) -> bool:
    path = secret(name)
    if path.exists():
        return False
    with NamedTemporaryFile(dir=path.parent) as output:
        output.write(value)
        output.flush()
        os.fchmod(output.fileno(), 0o400)
        os.fchown(output.fileno(), UID, UID)
        os.fsync(output.fileno())
        try:
            os.link(output.name, path)
        except FileExistsError:
            return False
        sync_secret_directory(path)
    return True


def sync_secret_directory(path: Path) -> None:
    descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def deployment() -> tuple[str, str]:
    mode = os.environ["RELANCE_DEPLOY_MODE"]
    owner = str(UUID(os.environ["RELANCE_SIGNAL_OWNER_ACI"]))
    if (mode, owner == SIMULATOR_OWNER) not in {("simulator", True), ("live", False)}:
        raise ValueError("Signal owner does not match the deployment mode")
    extraction_mode()  # Refuses to start anything if the setting is not allowed here.
    return mode, owner


def initialize() -> None:
    mode, _ = deployment()
    web_hash = os.environ.get("RELANCE_WEB_PASSWORD_HASH", "")
    if not web_hash and mode == "live":
        raise ValueError("Configure an owner password verifier for live Signal")
    for name in (
        "gateway-ingest",
        "gateway-self",
        "gateway-send",
        "gateway-discovery",
        "ingest-read",
        "web-db",
        "ingest-db",
        "worker-db",
        "relay-db",
        "vault-db",
        "backup-db",
    ):
        install_secret(name, secrets.token_hex(32).encode())
    if not secret("web-password").exists() or web_hash:
        value = (web_hash or PasswordHasher().hash("relance-simulator")).encode()
        if (
            not install_secret("web-password", value)
            and secret("web-password").read_bytes() != value
        ):
            raise ValueError("Rotate the mounted web verifier before starting")
    # Named volumes are initially owned by container root on some Compose engines.
    for name in ("socket", "vault"):
        os.chown(ROOT / name, UID, UID)
        (ROOT / name).chmod(0o700)


GRANTS = (
    "GRANT USAGE ON SCHEMA ingest TO relance_ingest, relance_web",
    "GRANT USAGE ON SCHEMA core TO relance_ingest, relance_web",
    "GRANT SELECT ON core.compose_deployment TO relance_ingest, relance_web",
    "GRANT SELECT, INSERT, UPDATE ON core.web_sessions TO relance_web",
    # The rate limit rows come from the migration, so neither role can add or remove one.
    "GRANT SELECT, UPDATE (attempts) ON core.login_attempts TO relance_web",
    # Entries are added only by functions that check them, and no service can change or remove one.
    "GRANT SELECT ON core.audit_log TO relance_web",
    "GRANT EXECUTE ON FUNCTION core.append_audit(text, uuid, jsonb) TO relance_web",
    "GRANT SELECT, INSERT, UPDATE ON ingest.conversations TO relance_web",
    # The switch for new chats. Ingest can only ask the function, which checks it.
    "GRANT SELECT, INSERT, DELETE ON ingest.auto_enable TO relance_web",
    "GRANT SELECT ON ingest.messages TO relance_web",
    "GRANT USAGE ON SCHEMA crm TO relance_web",
    # Settings counts the waiting extraction work of each conversation, and reads nothing else.
    "GRANT SELECT (conversation_id, attempts) ON core.extraction_pending TO relance_web",
    # Settings also says when today's model calls are used up.
    "GRANT SELECT (day, calls, later_day) ON core.model_calls TO relance_web",
    "GRANT SELECT ON crm.items, crm.item_sources, crm.item_source_privacy TO relance_web",
    "GRANT UPDATE (status, snoozed_until, resolution, dismiss_reason, closed_at, updated_at, "
    "maybe_done) ON crm.items TO relance_web",
    "GRANT INSERT ON crm.item_events TO relance_web",
    "GRANT INSERT ON crm.corrections, crm.correction_sources TO relance_web",
    "GRANT USAGE ON SEQUENCE crm.item_events_id_seq TO relance_web",
    "GRANT USAGE ON SCHEMA knowledge TO relance_web",
    "GRANT SELECT ON knowledge.notes, knowledge.candidate_source_privacy TO relance_web",
    "GRANT SELECT (id, display_name) ON ingest.contacts TO relance_web",
    "GRANT SELECT (id, contact_id) ON ingest.identities TO relance_web",
    "GRANT SELECT ON crm.item_classification_sources TO relance_web",
    "GRANT SELECT ON crm.contact_prefs TO relance_web",
    "GRANT EXECUTE ON FUNCTION ingest.web_lock_contacts(uuid[]) TO relance_web",
    # Owner-confirmed merges and their undo move identities. PostgreSQL asks for update rights
    # on one column to lock a row: created_at is read by nothing.
    "GRANT SELECT (channel, first_seen), UPDATE (contact_id) ON ingest.identities TO relance_web",
    "GRANT UPDATE (created_at) ON ingest.contacts TO relance_web",
    "GRANT SELECT, INSERT, UPDATE (undone_at) ON ingest.merge_log TO relance_web",
    "GRANT SELECT, INSERT ON ingest.merge_dismissals TO relance_web",
    "GRANT EXECUTE ON FUNCTION crm.web_set_vip(uuid, boolean) TO relance_web",
    # The owner's profiles of people: read here, written only through the function.
    "GRANT SELECT ON crm.contact_profiles TO relance_web",
    "GRANT EXECUTE ON FUNCTION ingest.web_person_chats(uuid), "
    "crm.web_save_profile(uuid, integer, text, text, text, text[], text, integer, date) "
    "TO relance_web",
    # Who needs no reply, and the number behind a person's short link.
    "GRANT SELECT ON crm.follow_ups TO relance_web",
    "GRANT EXECUTE ON FUNCTION crm.follow_people() TO relance_web",
    # Circles, "we talked", later and the weekly reconnect. One person's number, still
    # encrypted, is for a link that opens their Signal chat.
    "GRANT EXECUTE ON FUNCTION ingest.web_signal_number(uuid), crm.web_set_circle(uuid, text), "
    "crm.web_save_help(uuid, text, text), crm.web_talked(uuid, timestamptz, timestamptz), "
    "crm.web_later(uuid, date, timestamptz), crm.follow_snoozed(date), "
    "crm.reconnect(date, timestamptz), "
    "crm.web_dismiss_reconnect(date, uuid) TO relance_web",
    "GRANT EXECUTE ON FUNCTION knowledge.web_add_contact_note(uuid, uuid, text, text) "
    "TO relance_web",
    # Decisions and notes are written only by knowledge.decide_candidate. Remove any broader
    # write grant an earlier deployment may have applied.
    "REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON knowledge.candidates, knowledge.candidate_events, "
    "knowledge.notes, knowledge.sink_deliveries FROM relance_web",
    "GRANT SELECT ON knowledge.candidates, knowledge.candidate_sources, "
    "knowledge.candidate_dependencies TO relance_web",
    "GRANT EXECUTE ON FUNCTION knowledge.candidate_source_problem(uuid, uuid) TO relance_web",
    "GRANT EXECUTE ON FUNCTION "
    "knowledge.decide_candidate(uuid, bigint, text, bigint, text, text) TO relance_web",
    # Imports write only through these functions, and only to enabled WhatsApp conversations.
    "GRANT SELECT ON ingest.import_runs TO relance_web",
    "GRANT EXECUTE ON FUNCTION ingest.web_import_senders(uuid, text, text[]) TO relance_web",
    "GRANT EXECUTE ON FUNCTION ingest.web_import_messages(uuid, text, text, text, integer, "
    "uuid[], uuid[], bigint[], integer[], text[], bytea[], integer, uuid[]) TO relance_web",
    # The owner confirms a purge through one function. The page shows only that one is running.
    "GRANT EXECUTE ON FUNCTION core.web_purge_scope(text, uuid), "
    "core.web_request_purge(text, uuid, text), "
    "core.web_purge_contacts(integer, integer), "
    "core.web_purge_people(uuid, integer) TO relance_web",
    "GRANT SELECT (id, kind, requested_at, cleared_at, failures) ON core.purges TO relance_web",
    "GRANT SELECT, UPDATE ON ingest.conversations TO relance_ingest",
    "GRANT SELECT ON ingest.auto_enable TO relance_ingest",
    "GRANT EXECUTE ON FUNCTION ingest.auto_enable_chat(text, text, text) TO relance_ingest",
    "GRANT INSERT ON ingest.contacts TO relance_ingest",
    "GRANT SELECT (id, display_name), UPDATE (display_name) ON ingest.contacts TO relance_ingest",
    "GRANT SELECT, INSERT, UPDATE ON ingest.identities, ingest.signal_numbers TO relance_ingest",
    "GRANT SELECT, INSERT, UPDATE ON ingest.messages TO relance_ingest",
    "GRANT SELECT, INSERT, DELETE ON ingest.attachments TO relance_ingest",
    "GRANT SELECT, INSERT, UPDATE, DELETE ON ingest.reactions TO relance_ingest",
    "GRANT SELECT, INSERT ON ingest.tombstones, ingest.events TO relance_ingest",
    "GRANT SELECT, INSERT ON ingest.edit_timestamps TO relance_ingest",
    "GRANT USAGE ON SEQUENCE ingest.events_seq_seq TO relance_ingest",
    # Read and written only while the Matrix bridge adapter is on. The cursor row comes from the
    # migration.
    "GRANT SELECT, INSERT ON ingest.bridge_events TO relance_ingest",
    "GRANT SELECT, UPDATE (since, reads) ON ingest.bridge_cursor TO relance_ingest",
    # The worker writes queue state, system transitions and redactions. Without EXTRACTION_GRANTS
    # it cannot create candidates, nor items except through the voice note rule below. It can never
    # create notes. It reads message revisions to drop stale corrections. A body counts only as
    # present or erased there: this role never needs to decrypt one. Candidate text is readable
    # because expiry looks for text left to trim.
    "GRANT USAGE ON SCHEMA core, ingest, crm, knowledge, relay TO relance_worker",
    # Its only write to messages: erase bodies that are old enough.
    "GRANT EXECUTE ON FUNCTION ingest.expire_bodies(timestamptz, integer, integer) "
    "TO relance_worker",
    # Its only reach into the relay: erase drafts that may no longer be sent.
    "GRANT EXECUTE ON FUNCTION relay.prune_drafts() TO relance_worker",
    "GRANT SELECT ON core.compose_deployment TO relance_worker",
    "GRANT SELECT, UPDATE (seq) ON core.extraction_cursor TO relance_worker",
    "GRANT SELECT, INSERT, UPDATE, DELETE ON core.extraction_pending TO relance_worker",
    "GRANT SELECT (id, conversation_id, body_enc, edited_at, quote_author_key, quote_ts_ms) "
    "ON ingest.messages TO relance_worker",
    "GRANT SELECT (id, conversation_id, kind, status, resolution, dismiss_reason, snoozed_until, "
    "source_redacted, created_at, updated_at, closed_at), "
    "UPDATE (summary, due_at, due_hint, source_redacted, status, snoozed_until, resolution, "
    "dismiss_reason, closed_at, updated_at) ON crm.items TO relance_worker",
    "GRANT SELECT ON crm.item_source_privacy, crm.item_sources, crm.correction_sources "
    "TO relance_worker",
    "GRANT INSERT ON crm.item_events TO relance_worker",
    # The item rules without a model. The worker names messages, and the functions check consent
    # and decide from what is stored.
    "GRANT EXECUTE ON FUNCTION crm.raise_voice_note(uuid), "
    "crm.flag_done_reactions(uuid, uuid[]) TO relance_worker",
    "GRANT SELECT (id, conversation_id, item_id, source_message_ids), DELETE "
    "ON crm.corrections TO relance_worker",
    "GRANT SELECT (id, conversation_id, status, subject, body, original_subject, original_body, "
    "source_redacted, updated_at, decided_at, revision), "
    "UPDATE (subject, body, original_subject, original_body, source_redacted, updated_at, "
    "revision, status, decided_at) ON knowledge.candidates TO relance_worker",
    "GRANT SELECT ON knowledge.candidate_source_privacy TO relance_worker",
    "GRANT INSERT ON knowledge.candidate_events TO relance_worker",
    "GRANT SELECT (id, candidate_id, conversation_id, origin, source_redacted), "
    "UPDATE (subject, body, source_redacted, updated_at) ON knowledge.notes TO relance_worker",
    "GRANT SELECT, INSERT, DELETE ON knowledge.sink_deliveries TO relance_worker",
    # Works through purges the owner has confirmed. The worker cannot start one or choose rows.
    "GRANT EXECUTE ON FUNCTION core.advance_purge(integer), core.postpone_purge() "
    "TO relance_worker",
    # The relay reads and writes only its own tables. Commands go through functions that check
    # consent, return names and summaries, and can finish, snooze, decide, note and ignore.
    # Highlights are written from two more, which return names and summaries only.
    "GRANT USAGE ON SCHEMA core, relay, ingest, crm, knowledge TO relance_relay",
    "GRANT EXECUTE ON FUNCTION ingest.relay_contacts(text), crm.relay_items(bigint, text), "
    "crm.relay_lock_item(bigint, timestamptz, text), "
    "crm.relay_save_item(bigint, timestamptz), "
    "crm.relay_toggle_ignored(uuid), knowledge.relay_add_note(text, text), "
    "knowledge.relay_count_notes(text), knowledge.relay_candidate_channel(bigint), "
    "knowledge.relay_decide_candidate(bigint, text, timestamptz, text) TO relance_relay",
    "GRANT EXECUTE ON FUNCTION core.relay_audit_command(text) TO relance_relay",
    # The follow-up lists: names, tiers and dates. It can skip a reply and set a tier.
    "GRANT EXECUTE ON FUNCTION crm.follow_people(), crm.relay_number_people(uuid[]), "
    "crm.relay_skip(bigint, timestamptz), crm.relay_set_tier(bigint, integer), "
    "crm.relay_put_off(bigint, date) TO relance_relay",
    "GRANT EXECUTE ON FUNCTION crm.relay_talked(bigint, timestamptz), crm.follow_snoozed(date), "
    "crm.follow_vips(), crm.reconnect(date, timestamptz), "
    "crm.relay_dismiss_reconnect(date, bigint) TO relance_relay",
    "GRANT SELECT ON core.compose_deployment TO relance_relay",
    "GRANT SELECT, INSERT (type), UPDATE (sent_ts_ms) ON relay.outbound TO relance_relay",
    "GRANT SELECT, INSERT ON relay.outbound_refs TO relance_relay",
    "GRANT SELECT, INSERT (received_ts_ms, verb, outcome), UPDATE (outcome) "
    "ON relay.commands TO relance_relay",
    "GRANT SELECT, UPDATE (attempts, told_at) ON relay.command_rate TO relance_relay",
    "GRANT SELECT, INSERT, DELETE ON relay.highlights TO relance_relay",
    "GRANT EXECUTE ON FUNCTION relay.open_items(timestamptz, timestamptz), "
    "relay.pending_candidates(timestamptz) TO relance_relay",
    # It asks for a draft and takes the answer, once. It never reads what the draft came from.
    "GRANT EXECUTE ON FUNCTION relay.request_draft(bigint), relay.take_draft() TO relance_relay",
    # A message to one person: the relay asks by their list number and takes the finished text,
    # once. The web UI only asks.
    "GRANT EXECUTE ON FUNCTION relay.relay_request_suggestion(bigint), relay.take_suggestion() "
    "TO relance_relay",
    "GRANT EXECUTE ON FUNCTION crm.web_request_suggestion(uuid) TO relance_web",
    "GRANT SELECT (is_on) ON core.model_switch TO relance_web",
    # The vault reads a note only through a claim that rechecks consent and erasure.
    "GRANT USAGE ON SCHEMA core, knowledge TO relance_vault",
    "GRANT SELECT ON core.compose_deployment TO relance_vault",
    "GRANT SELECT (sink, status, attempts) ON knowledge.sink_deliveries TO relance_vault",
    "GRANT EXECUTE ON FUNCTION knowledge.claim_vault_delivery(timestamptz, boolean), "
    "knowledge.finish_vault_delivery(bigint, timestamptz, text), "
    "knowledge.vault_known_notes() TO relance_vault",
    # A backup reads every table, later ones too, except the sign-ins and unsent drafts, and can
    # change nothing. Bodies stay encrypted: this role's service holds no field key.
    "GRANT USAGE ON SCHEMA core, ingest, crm, knowledge, relay TO relance_backup",
    "GRANT SELECT ON ALL TABLES IN SCHEMA core, ingest, crm, knowledge, relay TO relance_backup",
    "GRANT SELECT ON ALL SEQUENCES IN SCHEMA core, ingest, crm, knowledge, relay TO relance_backup",
    "REVOKE ALL ON core.web_sessions, relay.drafts, relay.suggestions FROM relance_backup",
    "GRANT SELECT ON public.alembic_version TO relance_backup",
)

# What the worker also needs to extract, as (privileges, object). Granted only while the simulator
# extracts, and otherwise revoked again.
EXTRACTION_GRANTS = (
    # Settling locks the conversation, and PostgreSQL asks for update rights on one column to
    # lock a row: disabled_at is read by nothing. The row version ties a lease to its consent.
    (
        "SELECT (id, xmin, channel, enabled, knowledge_enabled, knowledge_generation), "
        "UPDATE (disabled_at)",
        "ingest.conversations",
    ),
    (
        "SELECT (from_me, author_key, sent_at, sent_ts_ms, quote_lost, erased_reason)",
        "ingest.messages",
    ),
    # Whether a waiting message is from a VIP, which shortens its wait.
    ("EXECUTE", "FUNCTION crm.vip_waiting(uuid, uuid[])"),
    # Every model call is counted here first. The row comes from the migration.
    ("SELECT (day, calls, later_day), UPDATE (day, calls, later_day)", "core.model_calls"),
    # Which messages the queue has not collected yet. Events hold no text.
    ("SELECT (seq, message_id)", "ingest.events"),
    (
        "SELECT (ref, identity_id, summary, maybe_done), INSERT (kind, channel, conversation_id, "
        "identity_id, summary, due_at, due_hint, confidence), UPDATE (confidence, maybe_done)",
        "crm.items",
    ),
    ("SELECT, INSERT, UPDATE (origin)", "crm.item_sources"),
    ("INSERT", "crm.item_dependencies"),
    ("SELECT, INSERT, UPDATE", "crm.item_classification_sources, crm.item_extracted_sources"),
    ("SELECT (item_id, actor, event, at)", "crm.item_events"),
    # The owner's corrections are encrypted. Only this reads them back.
    (
        "SELECT (action, input_enc, wrong_enc, right_enc, key_version, created_at)",
        "crm.corrections",
    ),
    (
        "SELECT (kind, created_at), INSERT (kind, conversation_id, subject, body, confidence, "
        "original_subject, original_body)",
        "knowledge.candidates",
    ),
    ("SELECT, INSERT, DELETE", "knowledge.candidate_sources"),
    ("SELECT, INSERT, UPDATE", "knowledge.candidate_dependencies"),
    ("SELECT, INSERT, UPDATE", "knowledge.candidate_extracted_sources"),
    ("SELECT, INSERT", "knowledge.candidate_offers"),
    # Without this no draft can be stored, whatever the relay asks for.
    (
        "EXECUTE",
        "FUNCTION relay.waiting_drafts(), relay.finish_draft(uuid, text), relay.refuse_draft(uuid)",
    ),
    (
        "EXECUTE",
        "FUNCTION relay.waiting_suggestions(), relay.finish_suggestion(uuid, text), "
        "relay.refuse_suggestion(uuid)",
    ),
)


def worker_grants(*, extraction: bool) -> list[str]:
    """Revoke first: revoking a whole-table right also removes the column rights in GRANTS."""
    revoked = [
        f"REVOKE {rights} ON {name} FROM relance_worker" for rights, name in EXTRACTION_GRANTS
    ]
    granted = [f"GRANT {rights} ON {name} TO relance_worker" for rights, name in EXTRACTION_GRANTS]
    return [*revoked, *GRANTS, *(granted if extraction else [])]


def deployment_binding() -> dict[str, str]:
    mode, owner = deployment()
    try:
        key = secret("field").read_bytes()
    except FileNotFoundError:
        raise ValueError("Restore the matching field key before starting") from None
    if len(key) != 32:
        raise ValueError("The field key must be 32 bytes")
    return {"mode": mode, "owner": owner, "field_key_sha256": hashlib.sha256(key).hexdigest()}


def check_binding(url: str, *, keyed: bool = True, isolated: bool = False) -> None:
    """Refuse another deployment's database. A service without the field key skips only the key.

    A restored copy counts as another one until it is released, unless `isolated` allows it.
    """
    if keyed:
        expected = deployment_binding()
    else:
        mode, owner = deployment()
        expected = {"mode": mode, "owner": owner}
    engine = create_engine(
        make_url(url).set(drivername="postgresql+psycopg"),
        hide_parameters=True,
        connect_args=dict(LIMITS),
    )
    try:
        with engine.connect() as connection:
            saved = connection.exec_driver_sql("SELECT value FROM core.compose_deployment").scalar()
    except SQLAlchemyError:
        raise RuntimeError("PostgreSQL deployment binding is unavailable") from None
    finally:
        engine.dispose()
    if isinstance(saved, dict):
        if not isolated and "isolated" in saved:
            raise ValueError("This restored database has not been released")
        ignored = {"isolated"} if keyed else {"isolated", "field_key_sha256"}
        saved = {name: value for name, value in saved.items() if name not in ignored}
    if saved != expected:
        raise ValueError("Database mode, owner or field key does not match its deployment")


def provision(url: str) -> None:
    binding: dict[str, str] = {}

    def before(connection: Connection) -> None:
        exists = connection.exec_driver_sql("SELECT to_regclass('core.settings')").scalar()
        if exists is None:
            install_secret("field", secrets.token_bytes(32))
        binding.update(deployment_binding())
        if exists is None:
            sync_secret_directory(secret("field"))
        if exists is not None:
            saved = connection.exec_driver_sql(
                "SELECT value FROM core.settings WHERE key = 'compose_deployment'"
            ).scalar()
            if isinstance(saved, dict):
                saved.pop("isolated", None)  # A restored copy gets its roles and upgrades too.
            if saved != binding:
                raise ValueError("Database mode, owner or field key does not match its deployment")

    def after(connection: Connection) -> None:
        connection.execute(
            text(
                "INSERT INTO core.settings (key, value) "
                "VALUES ('compose_deployment', CAST(:value AS jsonb)) "
                "ON CONFLICT (key) DO NOTHING"
            ),
            {"value": json.dumps(binding)},
        )
        connection.exec_driver_sql(backup.IDENTIFY)
        connection.exec_driver_sql(
            "CREATE OR REPLACE VIEW core.compose_deployment AS "
            "SELECT value FROM core.settings WHERE key = 'compose_deployment'"
        )
        for service in ("web", "ingest", "worker", "relay", "vault", "backup"):
            role = f"relance_{service}"
            elevated = connection.execute(
                text(
                    "SELECT rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication "
                    "OR rolbypassrls OR NOT rolcanlogin OR EXISTS ("
                    "SELECT 1 FROM pg_auth_members WHERE member = pg_roles.oid) "
                    "FROM pg_roles WHERE rolname = :role"
                ),
                {"role": role},
            ).scalar()
            if elevated:
                raise ValueError("A Compose database role has unexpected privileges")
            if elevated is None:
                connection.exec_driver_sql(
                    sql.SQL("CREATE ROLE {} LOGIN").format(sql.Identifier(role)).as_string()
                )
            password = secret(f"{service}-db").read_text().strip()
            statement = sql.SQL("ALTER ROLE {} PASSWORD {}").format(
                sql.Identifier(role), sql.Literal(password)
            )
            connection.exec_driver_sql(statement.as_string())
        for grant in worker_grants(extraction=extraction_mode() != "disabled"):
            connection.exec_driver_sql(grant)
        # The web UI has no model setting: this tells it whether a request would be answered.
        connection.exec_driver_sql(
            "UPDATE core.model_switch SET is_on = %s", (extraction_mode() != "disabled",)
        )

    try:
        migrate(url, before=before, after=after)
    except SQLAlchemyError:
        raise RuntimeError("PostgreSQL deployment provisioning failed") from None


def database_url(service: str) -> str:
    if service == "migrate":
        role, password = "relance", os.environ.pop("POSTGRES_PASSWORD")
    else:
        role = f"relance_{service}"
        password = secret(f"{service}-db").read_text().strip()
    return f"postgresql://{role}:{quote(password, safe='')}@postgres/relance"


def recovery(command: str, *arguments: str) -> None:
    """The owner's one-shot commands. A failure prints one fixed sentence."""
    try:
        if "RELANCE_DEPLOY_MODE" not in os.environ:
            # The owner decides it: deployment() accepts no other pairing.
            simulated = UUID(os.environ["RELANCE_SIGNAL_OWNER_ACI"]) == UUID(SIMULATOR_OWNER)
            os.environ["RELANCE_DEPLOY_MODE"] = "simulator" if simulated else "live"
        if command == "field-key":
            key = sys.stdin.buffer.read(33)
            if len(key) != 32 or not install_secret("field", key):
                raise backup.BackupError("Give the 32-byte field key, and only to an empty volume")
        elif command == "backup":
            url = database_url("backup")
            check_binding(url, keyed=False)
            name, removed = backup.create(
                url, ROOT / "backups", os.environ["RELANCE_BACKUP_RECIPIENT"], datetime.now(UTC)
            )
            print(f"Backup complete: {name}. Expired backups removed: {removed}")
        elif command == "restore" and len(arguments) == 1:
            keys = backup.identities(sys.stdin.read(4096))
            with (ROOT / "backups" / Path(arguments[0]).name).open("rb") as file:
                backup.restore(database_url("migrate"), file, keys, deployment_binding())
            print("Restore complete. The copy stays isolated until you release it")
        elif command == "release" and arguments == ("--deletions-reapplied",):
            backup.release(database_url("migrate"))
            print("Released. Start every service, then enable your conversations again")
        else:
            raise backup.BackupError(
                "Usage: backup | restore FILE | release --deletions-reapplied | field-key"
            )
    except (backup.BackupError, ValueError, RuntimeError) as error:
        raise SystemExit(str(error)) from None
    except OSError:
        raise SystemExit("A file could not be read or written") from None


def main(service: str, *arguments: str) -> None:
    if service == "initialize":
        initialize()
        return
    if service in {"backup", "restore", "release", "field-key"}:
        recovery(service, *arguments)
        return
    if service in {"web", "ingest", "worker", "relay", "vault", "migrate"}:
        os.environ["DATABASE_URL"] = database_url(service)
    if service == "migrate":
        provision(os.environ["DATABASE_URL"])
        return
    if service in {"web", "ingest", "worker", "relay", "vault"}:
        # Only a worker that extracts holds the field key.
        extracting = service == "worker" and extraction_mode() != "disabled"
        keyed = service in {"web", "ingest"} or extracting
        # Enough to repeat deletions in a restored copy, and nothing that takes in or sends.
        isolated = service in {"web", "worker"}
        check_binding(os.environ["DATABASE_URL"], keyed=keyed, isolated=isolated)
    os.execv(  # noqa: S606 - fixed application entrypoint; no shell
        sys.executable,
        [
            sys.executable,
            "-m",
            "relance.serve",
            service,
            APPS[service],
            os.environ["RELANCE_BIND_HOST"],
        ],
    )


if __name__ == "__main__":
    configure(sys.argv[1])
    main(*sys.argv[1:])
