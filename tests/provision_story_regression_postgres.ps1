param([string]$ContainerName,[string]$DatabaseName,[int]$Port=55451)
$ErrorActionPreference='Stop'
if (-not $ContainerName -or -not $DatabaseName) { throw 'ContainerName and DatabaseName are required.' }
$adminSql = @"
DO `$`$ BEGIN
 IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='socialmedia_runtime') THEN CREATE ROLE socialmedia_runtime NOLOGIN; END IF;
 IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='socialmedia_test_runtime') THEN CREATE ROLE socialmedia_test_runtime LOGIN PASSWORD 'runtime-pass' NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION; ELSE ALTER ROLE socialmedia_test_runtime LOGIN PASSWORD 'runtime-pass' NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION; END IF;
 IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='story_reconciliation_operator') THEN CREATE ROLE story_reconciliation_operator LOGIN PASSWORD 'operator-pass' IN ROLE facebook_image_reconciler NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION; END IF;
END `$`$;
GRANT CONNECT ON DATABASE "$DatabaseName" TO socialmedia_test_runtime, story_reconciliation_operator;
GRANT USAGE ON SCHEMA public TO socialmedia_test_runtime, story_reconciliation_operator;
GRANT CREATE ON SCHEMA public TO story_reconciliation_operator;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO socialmedia_test_runtime;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO socialmedia_test_runtime;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO socialmedia_test_runtime;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO socialmedia_test_runtime;
REVOKE CREATE ON SCHEMA public FROM socialmedia_test_runtime;
GRANT SELECT, INSERT, UPDATE, DELETE, TRIGGER ON ALL TABLES IN SCHEMA public TO story_reconciliation_operator;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO story_reconciliation_operator;
ALTER TABLE public.publishing_destinations OWNER TO story_reconciliation_operator;
"@
$adminSql | docker exec -i $ContainerName psql -U postgres -d $DatabaseName -v ON_ERROR_STOP=1
if ($LASTEXITCODE -ne 0) { throw 'Disposable permission provisioning failed.' }
$env:STORY_PG_URL="postgresql+psycopg://socialmedia_test_runtime:runtime-pass@127.0.0.1:$Port/$DatabaseName"
$env:STORY_OPERATOR_DATABASE_URL="postgresql+psycopg://story_reconciliation_operator:operator-pass@127.0.0.1:$Port/$DatabaseName"
$preflight = @"
SELECT current_database() AS database_name, current_user AS runtime_user, current_schema() AS schema_name;
SELECT has_schema_privilege(current_user,'public','USAGE') AS schema_usage;
SELECT has_table_privilege(current_user,'public.backend_sessions','SELECT,INSERT,UPDATE,DELETE') AS backend_sessions_rw;
SELECT has_table_privilege(current_user,'public.publishing_destinations','SELECT,INSERT,UPDATE,DELETE') AS destinations_rw;
SELECT has_sequence_privilege(current_user,'public.posts_id_seq','USAGE,SELECT') AS posts_sequence_access;
SELECT pg_has_role(current_user,'facebook_image_reconciler','member') AS is_reconciler;
"@
$preflight | docker exec -i $ContainerName psql -U socialmedia_test_runtime -d $DatabaseName -v ON_ERROR_STOP=1
if ($LASTEXITCODE -ne 0) { throw 'Runtime permission preflight failed.' }
Write-Output 'DISPOSABLE_RUNTIME_PERMISSION_PREFLIGHT=PASS'
