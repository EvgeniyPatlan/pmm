-- Lab roles, the app database and the faults schema. Idempotent; run by lab.sh pg up as postgres.
-- Passwords come from the environment of the psql process, never from its command line.
\set ON_ERROR_STOP on
\getenv pmm_pass PG_PMM_PASS
\getenv app_pass PG_APP_PASS
\getenv repl_pass PG_REPL_PASS

SELECT 'CREATE ROLE pmm LOGIN' WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'pmm') \gexec
ALTER ROLE pmm PASSWORD :'pmm_pass';
GRANT pg_monitor TO pmm;

-- Load and fault sessions run as app: the sampler leaves out the sessions of its own user, pmm.
SELECT 'CREATE ROLE app LOGIN' WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'app') \gexec
ALTER ROLE app PASSWORD :'app_pass';

SELECT 'CREATE ROLE replicator LOGIN REPLICATION' WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'replicator') \gexec
ALTER ROLE replicator PASSWORD :'repl_pass';

CREATE EXTENSION IF NOT EXISTS pg_stat_statements;

SELECT 'CREATE DATABASE app OWNER app' WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'app') \gexec

\connect app
CREATE SCHEMA IF NOT EXISTS faults AUTHORIZATION app;
-- One row per fault that writes: 1 lock (hot row), 2 idle_xact, 3 replica (primary writes while replay is paused).
CREATE TABLE IF NOT EXISTS faults.hot (id int PRIMARY KEY, v bigint NOT NULL DEFAULT 0);
ALTER TABLE faults.hot OWNER TO app;
INSERT INTO faults.hot (id) SELECT generate_series(1, 3) ON CONFLICT DO NOTHING;
