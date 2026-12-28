-- nvr.sh PostgreSQL mode: roles, database app and the extension the recorder reads. Idempotent; run as postgres.
-- Passwords come from the environment of the psql process, never from its command line.
\set ON_ERROR_STOP on
\getenv app_pass PG_APP_PASS
\getenv obs_pass PG_OBS_PASS

-- Load and fault sessions run as app; the recorder runs as obs (pg_monitor only) and connects to database postgres.
SELECT 'CREATE ROLE app LOGIN' WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'app') \gexec
ALTER ROLE app PASSWORD :'app_pass';
SELECT 'CREATE ROLE obs LOGIN CONNECTION LIMIT 10' WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'obs') \gexec
ALTER ROLE obs PASSWORD :'obs_pass';
GRANT pg_monitor TO obs;

CREATE EXTENSION IF NOT EXISTS pg_stat_statements;

SELECT 'CREATE DATABASE app OWNER app' WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'app') \gexec
