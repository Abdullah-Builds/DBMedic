#!/bin/bash
set -eu

psql -X --username "$POSTGRES_USER" --dbname postgres --set ON_ERROR_STOP=1 <<'SQL'
\getenv experiment_password SANDBOX_EXPERIMENT_PASSWORD
CREATE ROLE dbmedic_experiment LOGIN PASSWORD :'experiment_password';
CREATE SCHEMA dbmedic_control;
REVOKE ALL ON SCHEMA dbmedic_control FROM PUBLIC;
CREATE TABLE dbmedic_control.identity (cluster_id text NOT NULL);
INSERT INTO dbmedic_control.identity SELECT system_identifier::text FROM pg_control_system();
ALTER DATABASE dbmedic_sandbox OWNER TO dbmedic_experiment;
SQL

psql -X --username "$POSTGRES_USER" --dbname dbmedic_sandbox --set ON_ERROR_STOP=1 <<'SQL'
ALTER SCHEMA public OWNER TO pg_database_owner;
SQL
