#!/bin/sh
set -eu

psql_run() {
  PGPASSWORD="$POSTGRES_PASSWORD" psql -h "$POSTGRES_HOST" -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v ON_ERROR_STOP=1 "$@"
}

psql_run -c 'CREATE TABLE IF NOT EXISTS docker_migration_history (filename text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())'
psql_run -c "DO \$\$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'socialmedia_runtime') THEN CREATE ROLE socialmedia_runtime NOLOGIN; END IF; END \$\$;"

for file in migrations/postgres/*.sql; do
  name=$(basename "$file")
  applied=$(psql_run -Atqc "SELECT 1 FROM docker_migration_history WHERE filename = '$name'")
  if [ "$applied" != "1" ]; then
    psql_run -f "$file"
    psql_run -c "INSERT INTO docker_migration_history(filename) VALUES ('$name') ON CONFLICT DO NOTHING"
  fi
done

exec uvicorn main:app --host 0.0.0.0 --port 8000 --proxy-headers --forwarded-allow-ips '*'
