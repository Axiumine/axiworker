-- Audit log of the LLM dispatcher: every deadline expiry and every cancellation.
-- Written for PostgreSQL 16 or newer. Clients may connect to the server directly or through a proxy in front of a
-- cluster leader (for example db.example.com:5432). Use TLS: `sslmode=verify-ca` (or `verify-full` when the server certificate carries the
-- host name) against the server certificate or its CA certificate, see the README, section "Audit log", Connection.
-- Metadata only: never prompt text, answers, keys or tokens.
--
-- Applied by an admin in three steps (CREATE DATABASE cannot run inside a transaction):
--   1. roles (cluster-wide)        2. database        3. objects inside llm_dispatcher (this file, part 3)
--
-- Part 1 (as postgres, in any database):
--   CREATE ROLE llm_dispatcher_owner NOLOGIN;
--   CREATE ROLE llm_dispatcher LOGIN CONNECTION LIMIT 10 PASSWORD '<SCRAM-SHA-256 verifier, never the password>';
--   ALTER ROLE llm_dispatcher SET lc_messages = 'C';
--   ALTER ROLE llm_dispatcher SET statement_timeout = '5s';
--   ALTER ROLE llm_dispatcher SET idle_in_transaction_session_timeout = '30s';
--   CREATE ROLE llm_dispatcher_read NOLOGIN;            -- for Grafana / reports later
-- Part 2:
--   CREATE DATABASE llm_dispatcher OWNER llm_dispatcher_owner;
-- Part 3 (connected to llm_dispatcher):

REVOKE ALL ON DATABASE llm_dispatcher FROM PUBLIC;
GRANT CONNECT ON DATABASE llm_dispatcher TO llm_dispatcher, llm_dispatcher_read;
-- A backup role that dumps every database needs its own CONNECT here, because PUBLIC lost it above. Without it that dump fails for this
-- database. Uncomment and use the name of your backup role (it must exist, or the statement fails):
-- GRANT CONNECT ON DATABASE llm_dispatcher TO <backup_role>;

-- The queue column accepts any queue name the config allows (letters, digits, underscore, up to 32). Databases created from an older copy of
-- this file keep their old check (queue IN ('REVIEW', 'LIGHT')); that is fine for a LIGHT-only setup and needs no migration.
CREATE SCHEMA IF NOT EXISTS dispatcher AUTHORIZATION llm_dispatcher_owner;

CREATE TABLE IF NOT EXISTS dispatcher.request_events (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    ts           timestamptz NOT NULL,                 -- when the event happened (dispatcher clock)
    logged_at    timestamptz NOT NULL DEFAULT now(),   -- when the row reached the database (late = spooled)
    event        text NOT NULL CHECK (event IN (
                     'deadline_expired',       -- deadline passed (queued: never sent; running: aborted)
                     'cancel_requested',       -- explicit cancel by the caller (DELETE /v1/requests/<id>)
                     'client_disconnected',    -- caller closed the connection
                     'upstream_aborted')),     -- dispatcher aborted the model's work for one of the above
    stage        text NOT NULL CHECK (stage IN ('queued', 'running')),
    request_id   uuid NOT NULL,                        -- also returned to the caller as X-Request-Id
    client_id    text NOT NULL CHECK (length(client_id) <= 200),
    queue        text NOT NULL CHECK (queue ~ '^[A-Za-z0-9_]{1,32}$'),
    model        text CHECK (length(model) <= 200),
    priority     smallint CHECK (priority BETWEEN 1 AND 3),
    enqueued_at  timestamptz,
    deadline_at  timestamptz,
    waited_ms    integer,                              -- time spent in the queue
    ran_ms       integer,                              -- time spent at the model (running stage)
    tokens_out   integer,                              -- tokens already generated when aborted
    http_status  smallint,                             -- status returned to the caller, if any
    detail       text CHECK (length(detail) <= 500),
    host         text NOT NULL CHECK (length(host) <= 100)
);
CREATE INDEX IF NOT EXISTS request_events_ts ON dispatcher.request_events (ts);
CREATE INDEX IF NOT EXISTS request_events_client_ts ON dispatcher.request_events (client_id, ts);
CREATE UNIQUE INDEX IF NOT EXISTS request_events_once ON dispatcher.request_events (request_id, event, stage);
ALTER TABLE dispatcher.request_events OWNER TO llm_dispatcher_owner;

-- writer: insert only. Use plain `ON CONFLICT DO NOTHING` (no conflict target): the unique index request_events_once
-- makes spool replays idempotent; a conflict target `(request_id, event, stage)` would need SELECT on those columns.
GRANT USAGE ON SCHEMA dispatcher TO llm_dispatcher, llm_dispatcher_read;
GRANT INSERT ON dispatcher.request_events TO llm_dispatcher;
GRANT SELECT ON dispatcher.request_events TO llm_dispatcher_read;

-- ---------------------------------------------------------------------------------------------------------------------------
-- Part 4: the per-request log (each request, with its wait in the queue, the time to deliver the
-- answer and the speed of prefill and of generation, shown in Grafana). Idempotent; connected to llm_dispatcher, applied by an admin
-- AFTER part 3 and BEFORE `audit.request_log` is set to true in the dispatcher's config (without the table the dispatcher drops those
-- rows and counts them in dispatcher_audit_events_rejected_total; the audit events are not affected).
--
-- One row per request that entered a queue and has ended, whatever the outcome. Numbers and ids only: never a prompt, an answer, a key.
--   waited_ms     time in the queue                                total_ms  = waited_ms + ran_ms (what the caller saw)
--   ran_ms        time at the model until the answer was complete (= delivery time); empty when the request never reached the model
--   prompt_tokens llama-server timings.prompt_n: prompt tokens actually processed (the cached part is NOT in it)
--   prompt_cached_tokens   timings.cache_n: prompt tokens served from the prompt cache
--   completion_tokens      timings.predicted_n: tokens generated
--   prefill_tps / decode_tps   timings.prompt_per_second / predicted_per_second (tokens per second); empty when no tokens of that kind
--   prompt_ms / predicted_ms   timings.prompt_ms / predicted_ms (time the model spent on each phase)
-- When the answer carries no `timings` the token counts come from `usage` and the speeds and the two *_ms columns are empty.
-- outcome: served (2xx answer), error (upstream error, or a 4xx/5xx relayed), dropped (deadline, cancel, caller gone, shutdown).
-- ---------------------------------------------------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS dispatcher.request_log (
    id                   bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    ts                   timestamptz NOT NULL,                 -- when the request ended (dispatcher clock)
    logged_at            timestamptz NOT NULL DEFAULT now(),   -- when the row reached the database (late = spooled)
    request_id           uuid NOT NULL,                        -- also returned to the caller as X-Request-Id
    client_id            text NOT NULL CHECK (length(client_id) <= 200),
    queue                text NOT NULL CHECK (queue ~ '^[A-Za-z0-9_]{1,32}$'),
    model                text CHECK (length(model) <= 200),    -- the alias the caller used
    priority             smallint CHECK (priority BETWEEN 1 AND 3),
    stream               boolean NOT NULL,
    outcome              text NOT NULL CHECK (outcome IN ('served', 'error', 'dropped')),
    http_status          smallint,                             -- status returned to the caller, if any
    enqueued_at          timestamptz NOT NULL,
    waited_ms            integer,
    ran_ms               integer,
    total_ms             integer,
    prompt_tokens        integer,
    prompt_cached_tokens integer,
    completion_tokens    integer,
    prefill_tps          real,
    decode_tps           real,
    prompt_ms            real,
    predicted_ms         real,
    host                 text NOT NULL CHECK (length(host) <= 100)
);
CREATE INDEX IF NOT EXISTS request_log_ts ON dispatcher.request_log (ts);
CREATE INDEX IF NOT EXISTS request_log_client_ts ON dispatcher.request_log (client_id, ts);
CREATE UNIQUE INDEX IF NOT EXISTS request_log_once ON dispatcher.request_log (request_id);
ALTER TABLE dispatcher.request_log OWNER TO llm_dispatcher_owner;

-- writer: insert only. Plain `ON CONFLICT DO NOTHING` (no conflict target), as for request_events: the unique index request_log_once makes
-- spool replays idempotent; a conflict target `(request_id)` would need SELECT on that column.
GRANT USAGE ON SCHEMA dispatcher TO llm_dispatcher, llm_dispatcher_read;
GRANT INSERT ON dispatcher.request_log TO llm_dispatcher;
GRANT SELECT ON dispatcher.request_log TO llm_dispatcher_read;

-- Retention: the table grows by one row per request (about 200 bytes each: 100,000 requests a day are about 20 MB). Nothing deletes old rows by itself. An admin
-- (or a scheduled job) running as llm_dispatcher_owner or a superuser keeps 90 days:
--   DELETE FROM dispatcher.request_log WHERE ts < now() - interval '90 days';
-- (for a large backlog delete in slices, for example `... AND id IN (SELECT id FROM dispatcher.request_log WHERE ts < now() - interval '90 days'
--  ORDER BY id LIMIT 50000)`, and VACUUM afterwards). request_events is separate and has its own retention (see the README).
