-- Read-only login for Grafana on the dispatcher request log.
-- Grafana shows every request of the local LLM worker on the dashboard "Local worker: every request"
-- (grafana/make-localworker-requests-dashboard.py). It reads dispatcher.request_log in database llm_dispatcher
-- through a PostgreSQL datasource whose uid is axiworker-pg unless you pass --pg-uid to the generator.
--
-- Run it as an admin (for example postgres) on the primary of your PostgreSQL server, connected to llm_dispatcher;
-- safe to run again:
--     psql -h db.example.com -U postgres -d llm_dispatcher -v ON_ERROR_STOP=1 -f grafana-reader.sql
-- Roles and their settings are cluster-wide. On a replicated cluster they travel to the standbys with the WAL: run it on the
-- primary only.
--
-- THE PASSWORD IS NEVER IN THIS FILE. The role is created without one, so it cannot log in until you set it. Afterwards:
--   1. in psql, connected as the admin:   \password grafana_llm_read      (psql hashes it to SCRAM-SHA-256 before sending)
--   2. write the same password into a file on the Grafana host, for example /etc/grafana/secrets/llm-dispatcher-read.pass
--      (root:grafana, mode 0640); Grafana reads it through $__file{} in the datasource provisioning file.
--
-- What the role can do: connect (CONNECTION LIMIT 5, Grafana keeps at most 4 open), SELECT on what llm_dispatcher_read can read.
-- It gets those rights only through membership of llm_dispatcher_read (CONNECT on the database, USAGE on schema dispatcher and
-- SELECT on the tables). The SELECT grant on dispatcher.request_log itself is in dispatcher/schema.sql, not here.
-- Every statement is cut after 15 s and every session is read-only by default.

\set ON_ERROR_STOP on

DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'grafana_llm_read') THEN
        CREATE ROLE grafana_llm_read LOGIN INHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS CONNECTION LIMIT 5;
    END IF;
END
$$;

-- The same settings on every run, also on a role that existed before.
ALTER ROLE grafana_llm_read WITH LOGIN INHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS CONNECTION LIMIT 5;
ALTER ROLE grafana_llm_read SET statement_timeout = '15s';
ALTER ROLE grafana_llm_read SET idle_in_transaction_session_timeout = '30s';
ALTER ROLE grafana_llm_read SET default_transaction_read_only = on;

-- llm_dispatcher_read is the NOLOGIN role of schema.sql (part 1) that holds the read rights.
GRANT llm_dispatcher_read TO grafana_llm_read;

-- Check (read-only): the role, its limits, and whether it can read the request log (no row there = the table is not created yet).
SELECT r.rolname, r.rolcanlogin, r.rolconnlimit, (r.rolpassword IS NOT NULL) AS has_password, s.setconfig
FROM pg_authid r LEFT JOIN pg_db_role_setting s ON s.setrole = r.oid AND s.setdatabase = 0
WHERE r.rolname = 'grafana_llm_read';
SELECT c.oid::regclass AS "table", has_table_privilege('grafana_llm_read', c.oid, 'SELECT') AS can_select,
       has_table_privilege('grafana_llm_read', c.oid, 'INSERT') AS can_insert
FROM pg_class c WHERE c.oid = to_regclass('dispatcher.request_log');
