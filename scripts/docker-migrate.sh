#!/bin/sh
set -eu
psql_run() { PGPASSWORD="$POSTGRES_PASSWORD" psql -h "$POSTGRES_HOST" -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v ON_ERROR_STOP=1 "$@"; }
psql_run -c 'CREATE TABLE IF NOT EXISTS docker_migration_history (filename text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())'
psql_run -c "CREATE TABLE IF NOT EXISTS docker_test_cluster_identity (marker text PRIMARY KEY, database_name text NOT NULL, admin_role text NOT NULL, runtime_role text NOT NULL, created_at timestamptz NOT NULL DEFAULT now()); INSERT INTO docker_test_cluster_identity(marker,database_name,admin_role,runtime_role) VALUES ('docker-socialmedia-test-v1', current_database(), current_user, 'socialmedia_test_runtime') ON CONFLICT (marker) DO NOTHING"
psql_run -c "DO \$\$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'socialmedia_test_runtime') THEN CREATE ROLE socialmedia_test_runtime LOGIN PASSWORD '${RUNTIME_PASSWORD}' NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS; ELSE ALTER ROLE socialmedia_test_runtime LOGIN PASSWORD '${RUNTIME_PASSWORD}' NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS; END IF; END \$\$;"
psql_run -c "DO \$\$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'socialmedia_runtime') THEN CREATE ROLE socialmedia_runtime NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS; END IF; END \$\$;"
psql_run -c 'GRANT CONNECT ON DATABASE socialmedia_test TO socialmedia_test_runtime; GRANT USAGE ON SCHEMA public TO socialmedia_test_runtime; GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO socialmedia_test_runtime; GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO socialmedia_test_runtime; REVOKE CREATE ON SCHEMA public FROM socialmedia_test_runtime'
for file in migrations/postgres/*.sql; do
  name=$(basename "$file")
  # Campaign Budget Management is paused. Never apply migration 019 implicitly;
  # it requires an explicit, separately reviewed deployment decision.
  if [ "$name" = "019_add_campaign_budgets.sql" ] && [ "${APPLY_CAMPAIGN_BUDGET_MIGRATION:-0}" != "1" ]; then
    continue
  fi
  applied=$(psql_run -Atqc "SELECT 1 FROM docker_migration_history WHERE filename = '$name'")
  if [ "$applied" != "1" ]; then psql_run -f "$file"; psql_run -c "INSERT INTO docker_migration_history(filename) VALUES ('$name') ON CONFLICT DO NOTHING"; fi
done
psql_run -c 'DO $$ DECLARE identity_kind text; sequence_name text; BEGIN SELECT is_identity INTO identity_kind FROM information_schema.columns WHERE table_schema='"'"'public'"'"' AND table_name='"'"'posts'"'"' AND column_name='"'"'id'"'"'; sequence_name := pg_get_serial_sequence('"'"'public.posts'"'"', '"'"'id'"'"'); IF identity_kind <> '"'"'YES'"'"' AND sequence_name IS NULL THEN CREATE SEQUENCE IF NOT EXISTS public.posts_id_seq; ALTER TABLE public.posts ALTER COLUMN id SET DEFAULT nextval('"'"'public.posts_id_seq'"'"'); sequence_name := '"'"'public.posts_id_seq'"'"'; END IF; EXECUTE format('"'"'SELECT setval(%L, COALESCE((SELECT max(id) FROM public.posts), 0) + 1, false)'"'"', sequence_name); END $$;'
psql_run -c 'GRANT USAGE ON SCHEMA public TO socialmedia_test_runtime; GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO socialmedia_test_runtime; GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO socialmedia_test_runtime; ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO socialmedia_test_runtime; ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO socialmedia_test_runtime; REVOKE CREATE ON SCHEMA public FROM socialmedia_test_runtime'
