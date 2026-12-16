-- Schema, roles and grants for the appointment scheduling service.
-- Runs once, as the Postgres superuser, from /docker-entrypoint-initdb.d.
-- Role passwords come from the container environment (APP_RW_PASSWORD,
-- APP_RO_PASSWORD) through psql's \getenv, so none are hardcoded here.

\set ON_ERROR_STOP on

\getenv app_rw_password APP_RW_PASSWORD
\getenv app_ro_password APP_RO_PASSWORD

CREATE EXTENSION IF NOT EXISTS btree_gist;

-- ---------------------------------------------------------------------------
-- Roles
-- ---------------------------------------------------------------------------
CREATE ROLE app_rw LOGIN PASSWORD :'app_rw_password';
CREATE ROLE app_ro LOGIN PASSWORD :'app_ro_password';

-- Defense in depth for the read-only role: every transaction is read-only and
-- bounded in time, even if a caller forgets to say so.
ALTER ROLE app_ro SET default_transaction_read_only = on;
ALTER ROLE app_ro SET statement_timeout = '5s';
ALTER ROLE app_rw SET statement_timeout = '15s';
ALTER ROLE app_rw SET timezone = 'UTC';
ALTER ROLE app_ro SET timezone = 'UTC';

REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO app_rw, app_ro;

-- ---------------------------------------------------------------------------
-- Scheduling
-- ---------------------------------------------------------------------------
CREATE TABLE users (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    email        text NOT NULL UNIQUE
                 CHECK (length(email) BETWEEN 3 AND 320 AND position('@' IN email) > 1),
    display_name text NOT NULL CHECK (length(display_name) BETWEEN 1 AND 200),
    timezone     text NOT NULL DEFAULT 'UTC',
    created_at   timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE appointments (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    organizer_id uuid NOT NULL REFERENCES users (id) ON DELETE RESTRICT,
    title        text NOT NULL CHECK (length(title) BETWEEN 1 AND 200),
    description  text CHECK (description IS NULL OR length(description) <= 2000),
    -- Half-open [start, end) in UTC: back-to-back meetings do not overlap.
    during       tstzrange NOT NULL
                 CHECK (NOT isempty(during)
                        AND NOT lower_inf(during) AND NOT upper_inf(during)
                        AND lower_inc(during) AND NOT upper_inc(during)),
    -- IANA zone the appointment was booked in; display only, storage is UTC.
    timezone     text NOT NULL DEFAULT 'UTC',
    status       text NOT NULL DEFAULT 'scheduled'
                 CHECK (status IN ('scheduled', 'cancelled')),
    created_at   timestamptz NOT NULL DEFAULT now(),
    updated_at   timestamptz NOT NULL DEFAULT now(),
    cancelled_at timestamptz,
    CHECK ((status = 'cancelled') = (cancelled_at IS NOT NULL)),
    -- No double-booking for an organizer, enforced by Postgres even under
    -- concurrency. Cancelled appointments free their slot.
    CONSTRAINT appointments_no_organizer_overlap
        EXCLUDE USING gist (organizer_id WITH =, during WITH &&)
        WHERE (status = 'scheduled')
);
CREATE INDEX appointments_during_idx    ON appointments USING gist (during);
CREATE INDEX appointments_organizer_idx ON appointments (organizer_id, lower(during));

CREATE TABLE appointment_members (
    appointment_id uuid NOT NULL REFERENCES appointments (id) ON DELETE CASCADE,
    user_id        uuid NOT NULL REFERENCES users (id) ON DELETE RESTRICT,
    added_at       timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (appointment_id, user_id)
);
CREATE INDEX appointment_members_user_idx ON appointment_members (user_id);

-- ---------------------------------------------------------------------------
-- Agent memory and step log
-- ---------------------------------------------------------------------------
CREATE TABLE conversations (
    id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id    uuid REFERENCES users (id) ON DELETE SET NULL,
    title      text CHECK (title IS NULL OR length(title) <= 200),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE messages (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    conversation_id uuid NOT NULL REFERENCES conversations (id) ON DELETE CASCADE,
    role            text NOT NULL CHECK (role IN ('system', 'user', 'assistant', 'tool')),
    content         text,
    tool_calls      jsonb,
    tool_call_id    text,
    created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX messages_conversation_idx ON messages (conversation_id, id);

CREATE TABLE agent_steps (
    id                bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    conversation_id   uuid NOT NULL REFERENCES conversations (id) ON DELETE CASCADE,
    run_id            uuid NOT NULL,
    step_index        integer NOT NULL CHECK (step_index >= 0),
    reasoning_summary text,
    tool_name         text,
    arguments         jsonb,
    result            jsonb,
    latency_ms        integer CHECK (latency_ms IS NULL OR latency_ms >= 0),
    status            text NOT NULL CHECK (status IN ('ok', 'error', 'rejected')),
    error             text,
    created_at        timestamptz NOT NULL DEFAULT now(),
    UNIQUE (run_id, step_index)
);
CREATE INDEX agent_steps_conversation_idx ON agent_steps (conversation_id, id);

-- ---------------------------------------------------------------------------
-- Audit trail and idempotency
-- ---------------------------------------------------------------------------
CREATE TABLE audit_log (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    actor       text NOT NULL CHECK (length(actor) BETWEEN 1 AND 200),
    action      text NOT NULL,
    entity_type text NOT NULL,
    entity_id   uuid,
    before      jsonb,
    after       jsonb,
    created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX audit_log_entity_idx ON audit_log (entity_type, entity_id, id);

CREATE TABLE idempotency_keys (
    scope        text NOT NULL,
    key          text NOT NULL CHECK (length(key) BETWEEN 1 AND 200),
    request_hash text NOT NULL,
    status       text NOT NULL DEFAULT 'in_progress'
                 CHECK (status IN ('in_progress', 'completed')),
    response     jsonb,
    created_at   timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (scope, key)
);

-- ---------------------------------------------------------------------------
-- Grants
-- ---------------------------------------------------------------------------
GRANT SELECT, INSERT, UPDATE, DELETE ON
    users, appointments, appointment_members,
    conversations, messages, agent_steps, idempotency_keys
TO app_rw;
-- The audit trail is append-only for the application.
GRANT SELECT, INSERT ON audit_log TO app_rw;
GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO app_rw;

-- Read-only role: scheduling data only. No audit log, agent memory or
-- idempotency records.
GRANT SELECT ON users, appointments, appointment_members TO app_ro;
