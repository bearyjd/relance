-- Relance schema (design). Migrations in P1 are the runtime source of truth. See relance/db/migrations/versions/0001_initial.sql.
-- One Postgres schema per module. No foreign keys across schemas: cross-module
-- columns are soft references kept consistent by events, so a module can move host.
-- *_enc columns are AES-256-GCM ciphertext produced by the application.

CREATE SCHEMA ingest;
CREATE SCHEMA crm;
CREATE SCHEMA knowledge;
CREATE SCHEMA relay;
CREATE SCHEMA core;

-- ---------------------------------------------------------------- ingest

CREATE TABLE ingest.contacts (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    display_name  text NOT NULL,
    created_at    timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE ingest.identities (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    contact_id  uuid NOT NULL REFERENCES ingest.contacts ON DELETE CASCADE,
    channel     text NOT NULL CHECK (channel IN ('signal', 'whatsapp')),
    kind        text NOT NULL CHECK (kind IN ('aci', 'e164', 'wa_name', 'wa_jid')),
    value       text NOT NULL,
    first_seen  timestamptz NOT NULL DEFAULT now(),
    last_seen   timestamptz NOT NULL DEFAULT now(),
    UNIQUE (channel, kind, value)
);

CREATE TABLE ingest.merge_log (
    id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_contact_id   uuid NOT NULL,
    target_contact_id   uuid NOT NULL,
    moved_identity_ids  uuid[] NOT NULL,
    merged_at           timestamptz NOT NULL DEFAULT now(),
    undone_at           timestamptz
);

-- Only conversations the user has enabled ever get a row.
CREATE TABLE ingest.conversations (
    id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    channel            text NOT NULL CHECK (channel IN ('signal', 'whatsapp')),
    external_id        text NOT NULL,
    type               text NOT NULL CHECK (type IN ('direct', 'group')),
    title              text NOT NULL,
    enabled            boolean NOT NULL DEFAULT false,
    knowledge_enabled  boolean NOT NULL DEFAULT false,
    retention_days     integer CHECK (retention_days > 0),
    enabled_at         timestamptz,
    disabled_at        timestamptz,
    UNIQUE (channel, external_id)
);

CREATE TABLE ingest.messages (
    id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    conversation_id     uuid NOT NULL REFERENCES ingest.conversations ON DELETE CASCADE,
    channel             text NOT NULL CHECK (channel IN ('signal', 'whatsapp')),
    from_me             boolean NOT NULL,
    author_identity_id  uuid REFERENCES ingest.identities ON DELETE RESTRICT,
    author_key          text NOT NULL,          -- 'me' or identity id, for uniqueness
    sent_ts_ms          bigint NOT NULL,
    sent_at             timestamptz NOT NULL,
    dedupe_ordinal      integer NOT NULL DEFAULT 0,  -- identical WhatsApp export lines
    kind                text NOT NULL CHECK (kind IN
                          ('text','voice_note','attachment','sticker','poll','contact_card')),
    body_enc            bytea,                  -- NULL once erased
    key_version         integer NOT NULL DEFAULT 1 CHECK (key_version > 0),
    quote_author_key    text,
    quote_ts_ms         bigint,
    mentions_me         boolean NOT NULL DEFAULT false,
    expires_in_seconds  integer CHECK (expires_in_seconds > 0),  -- shown as a badge; not enforced
    edited_at           timestamptz,
    erased_at           timestamptz,
    erased_reason       text CHECK (erased_reason IN ('remote','retention')),
    UNIQUE (conversation_id, author_key, sent_ts_ms, dedupe_ordinal),
    CHECK (from_me = (author_identity_id IS NULL)),
    CHECK (author_key = CASE WHEN from_me THEN 'me' ELSE author_identity_id::text END),
    CHECK (erased_at IS NULL OR body_enc IS NULL)
);
CREATE INDEX messages_conv_time ON ingest.messages (conversation_id, sent_at);

CREATE TABLE ingest.attachments (
    id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    message_id     uuid NOT NULL REFERENCES ingest.messages ON DELETE CASCADE,
    content_type   text NOT NULL,
    size_bytes     bigint,
    is_voice_note  boolean NOT NULL DEFAULT false,
    key_version    integer NOT NULL DEFAULT 1 CHECK (key_version > 0),
    filename_enc   bytea
);

CREATE TABLE ingest.reactions (
    message_id  uuid NOT NULL REFERENCES ingest.messages ON DELETE CASCADE,
    author_key  text NOT NULL,
    emoji       text NOT NULL,
    reacted_at  timestamptz NOT NULL,
    PRIMARY KEY (message_id, author_key)
);

-- A delete that arrives before its message.
CREATE TABLE ingest.tombstones (
    conversation_id  uuid NOT NULL REFERENCES ingest.conversations ON DELETE CASCADE,
    author_key       text NOT NULL,
    sent_ts_ms       bigint NOT NULL,
    created_at       timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (conversation_id, author_key, sent_ts_ms)
);

-- Event stream. IDs only, never text.
CREATE TABLE ingest.events (
    seq              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    type             text NOT NULL,
    conversation_id  uuid,
    message_id       uuid,
    contact_id       uuid,
    created_at       timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE ingest.import_runs (
    id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    conversation_id  uuid NOT NULL REFERENCES ingest.conversations ON DELETE CASCADE,
    file_sha256      text NOT NULL,
    added            integer NOT NULL,
    skipped          integer NOT NULL,
    imported_at      timestamptz NOT NULL DEFAULT now()
);

-- ---------------------------------------------------------------- crm

CREATE TABLE crm.contact_prefs (
    contact_id  uuid PRIMARY KEY,
    vip         boolean NOT NULL DEFAULT false,
    ignored     boolean NOT NULL DEFAULT false
);

CREATE TABLE crm.items (
    id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    ref              bigint GENERATED ALWAYS AS IDENTITY UNIQUE,   -- the "12" in "done 12"
    kind             text NOT NULL CHECK (kind IN
                       ('ask','commitment','question','waiting_on_them','fyi')),
    channel          text NOT NULL CHECK (channel IN ('signal', 'whatsapp')),
    conversation_id  uuid NOT NULL,
    identity_id      uuid,                                        -- the other party
    summary          text NOT NULL,
    due_at           timestamptz,
    due_hint         text,
    confidence       real NOT NULL CHECK (confidence BETWEEN 0 AND 1),
    score            real NOT NULL DEFAULT 0,
    status           text NOT NULL DEFAULT 'open'
                       CHECK (status IN ('open','snoozed','done','dismissed')),
    resolution       text CHECK (resolution IN ('user','auto','withdrawn','aged_out')),
    dismiss_reason   text CHECK (dismiss_reason IN ('not_a_task','wrong')),
    snoozed_until    timestamptz,
    maybe_done       boolean NOT NULL DEFAULT false,
    source_redacted  boolean NOT NULL DEFAULT false,
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now(),
    closed_at        timestamptz,
    CHECK ((status = 'snoozed') = (snoozed_until IS NOT NULL)),
    CHECK ((status = 'done') = (resolution IS NOT NULL)),
    CHECK ((status = 'dismissed') = (dismiss_reason IS NOT NULL))
);
CREATE INDEX items_open ON crm.items (status, score DESC);
CREATE INDEX items_fts ON crm.items USING gin (to_tsvector('simple', summary));

CREATE TABLE crm.item_sources (
    item_id     uuid NOT NULL REFERENCES crm.items ON DELETE CASCADE,
    message_id  uuid NOT NULL,
    PRIMARY KEY (item_id, message_id)
);
CREATE INDEX item_sources_message ON crm.item_sources (message_id);

CREATE TABLE crm.item_events (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    item_id      uuid NOT NULL REFERENCES crm.items ON DELETE CASCADE,
    actor        text NOT NULL CHECK (actor IN ('user','pipeline','system')),
    event        text NOT NULL,
    from_status  text,
    to_status    text,
    at           timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE crm.corrections (
    id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    action              text NOT NULL,
    item_id             uuid REFERENCES crm.items ON DELETE CASCADE,
    conversation_id     uuid NOT NULL,
    identity_id         uuid,
    source_message_ids  uuid[] NOT NULL,
    input_enc           bytea NOT NULL,
    wrong_enc           bytea NOT NULL,
    right_enc           bytea NOT NULL,
    key_version         integer NOT NULL DEFAULT 1 CHECK (key_version > 0),
    created_at          timestamptz NOT NULL DEFAULT now()
);

-- ---------------------------------------------------------------- knowledge

CREATE TABLE knowledge.candidates (
    id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    ref              bigint GENERATED ALWAYS AS IDENTITY UNIQUE,   -- the "5" in "approve 5"
    kind             text NOT NULL CHECK (kind IN
                       ('person_fact','decision','recommendation','link','reference')),
    conversation_id  uuid NOT NULL,
    identity_id      uuid,
    subject          text NOT NULL,
    body             text NOT NULL,
    confidence       real NOT NULL CHECK (confidence BETWEEN 0 AND 1),
    status           text NOT NULL DEFAULT 'pending'
                       CHECK (status IN ('pending','approved','rejected','expired','retracted')),
    created_at       timestamptz NOT NULL DEFAULT now(),
    decided_at       timestamptz
);

CREATE TABLE knowledge.candidate_sources (
    candidate_id  uuid NOT NULL REFERENCES knowledge.candidates ON DELETE CASCADE,
    message_id    uuid NOT NULL,
    PRIMARY KEY (candidate_id, message_id)
);
CREATE INDEX candidate_sources_message ON knowledge.candidate_sources (message_id);

CREATE TABLE knowledge.notes (
    id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    contact_id       uuid,
    candidate_id     uuid REFERENCES knowledge.candidates ON DELETE CASCADE,
    conversation_id  uuid,
    origin           text NOT NULL CHECK (origin IN ('candidate','web','command')),
    subject          text NOT NULL,
    body             text NOT NULL,
    source_redacted  boolean NOT NULL DEFAULT false,
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX notes_fts ON knowledge.notes USING gin (to_tsvector('simple', subject || ' ' || body));

-- note_id is a soft reference so a 'retract' survives the note being purged.
CREATE TABLE knowledge.sink_deliveries (
    id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    note_id       uuid NOT NULL,
    sink          text NOT NULL CHECK (sink IN ('vault','webhook')),
    op            text NOT NULL CHECK (op IN ('upsert','retract')),
    target_ref    text,               -- ID-based, never derived from content after purge
    status        text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','done','failed')),
    attempts      integer NOT NULL DEFAULT 0,
    last_error    text,
    created_at    timestamptz NOT NULL DEFAULT now(),
    delivered_at  timestamptz
);

-- ---------------------------------------------------------------- relay

-- Message text is not stored: only what is needed for loop safety and quote-replies.
CREATE TABLE relay.outbound (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    type        text NOT NULL,
    sent_ts_ms  bigint UNIQUE,
    created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE relay.outbound_refs (
    outbound_id  bigint NOT NULL REFERENCES relay.outbound ON DELETE CASCADE,
    ref_type     text NOT NULL CHECK (ref_type IN ('item','candidate')),
    ref          bigint NOT NULL,
    PRIMARY KEY (outbound_id, ref_type, ref)
);

CREATE TABLE relay.commands (
    received_ts_ms  bigint PRIMARY KEY,   -- replay protection
    verb            text NOT NULL,
    outcome         text NOT NULL,
    at              timestamptz NOT NULL DEFAULT now()
);

-- ---------------------------------------------------------------- core

CREATE TABLE core.settings (
    key         text PRIMARY KEY,
    value       jsonb NOT NULL,
    updated_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE core.web_sessions (
    token_sha256  text PRIMARY KEY,
    created_at    timestamptz NOT NULL DEFAULT now(),
    expires_at    timestamptz NOT NULL,
    revoked_at    timestamptz
);

CREATE TABLE core.audit_log (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    at           timestamptz NOT NULL DEFAULT now(),
    actor        text NOT NULL,
    action       text NOT NULL,
    object_type  text,
    object_id    uuid,                 -- IDs only, so the log survives purge without content
    detail       jsonb NOT NULL DEFAULT '{}'
);

CREATE TABLE core.llm_calls (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    at          timestamptz NOT NULL DEFAULT now(),
    provider    text NOT NULL,
    model       text NOT NULL,
    purpose     text NOT NULL,
    tokens_in   integer,
    tokens_out  integer,
    redactions  integer NOT NULL DEFAULT 0,
    status      text NOT NULL
);
