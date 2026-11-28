#!/bin/bash
set -e

psql --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
  --set=monitor_user="$POSTGRES_MONITOR_USER" \
  --set=monitor_database="$POSTGRES_DB" \
  --set=monitor_password="$POSTGRES_MONITOR_PASSWORD" <<'SQL'
SELECT format('CREATE ROLE %I LOGIN PASSWORD %L', :'monitor_user', :'monitor_password')
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = :'monitor_user')
\gexec
ALTER ROLE :"monitor_user" LOGIN PASSWORD :'monitor_password';
GRANT CONNECT ON DATABASE :"monitor_database" TO :"monitor_user";
GRANT pg_monitor TO :"monitor_user";
GRANT SELECT ON TABLE
  pg_catalog.pg_stat_activity,
  pg_catalog.pg_stat_database,
  pg_catalog.pg_stat_bgwriter
TO :"monitor_user";
SQL
