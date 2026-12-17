-- Cluster-wide roles for the appointment scheduling service.
-- Runs once, as the Postgres superuser, from /docker-entrypoint-initdb.d,
-- before schema.sql. Role passwords come from the container environment
-- (APP_RW_PASSWORD, APP_RO_PASSWORD) through psql's \getenv, so none are
-- hardcoded here. Roles belong to the whole cluster, so the test database
-- (created by tests/conftest.py) reuses them and only loads schema.sql.

\set ON_ERROR_STOP on

\getenv app_rw_password APP_RW_PASSWORD
\getenv app_ro_password APP_RO_PASSWORD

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
