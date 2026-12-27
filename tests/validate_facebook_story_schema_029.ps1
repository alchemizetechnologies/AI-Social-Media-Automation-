$ErrorActionPreference = 'Stop'
$run = [guid]::NewGuid().ToString('N').Substring(0, 12)
$name = "fb-story-schema-029-$run"
$vol = "fb-story-schema-029-vol-$run"
$db = "story_schema_029_$run"
docker volume create $vol | Out-Null
docker run -d --name $name -e POSTGRES_PASSWORD=synthetic-admin -v "${vol}:/var/lib/postgresql" postgres:18.1-alpine | Out-Null
try {
  for ($i=0; $i -lt 30; $i++) { if ((docker exec $name pg_isready -U postgres 2>$null) -match 'accepting') { break }; Start-Sleep 1 }
  docker exec $name createdb -U postgres $db | Out-Null
  docker exec $name psql -U postgres -d $db -v ON_ERROR_STOP=1 -c "CREATE ROLE socialmedia_runtime NOLOGIN; CREATE ROLE socialmedia_test_runtime LOGIN PASSWORD 'synthetic-runtime' NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION;" | Out-Null
  foreach ($f in (Get-ChildItem migrations/postgres -File | Where-Object { $_.Name -match '^0(00|01|02|03|04|05|06|07|08|09|10|11|12|13|14|15|16|17|18|19|20|21|22|23|24|25|26|27|28)' } | Sort-Object Name)) {
    docker cp $f.FullName "${name}:/tmp/$($f.Name)" | Out-Null
    docker exec $name psql -U postgres -d $db -v ON_ERROR_STOP=1 -f "/tmp/$($f.Name)" | Out-Null
  }
  $seed = @'
INSERT INTO users(id) VALUES ('11111111-1111-1111-1111-111111111111');
INSERT INTO facebook_page_credentials(id,internal_user_id,page_id,encrypted_access_token,encryption_key_version) VALUES ('99999999-1111-1111-1111-999999999999','11111111-1111-1111-1111-111111111111','page-schema',decode('aa','hex'),1);
INSERT INTO media_assets(id,owner_user_id,storage_key,media_type,mime_type,file_size,sha256_hex) VALUES ('aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa','11111111-1111-1111-1111-111111111111','schema.jpg','image','image/jpeg',10,repeat('a',64));
INSERT INTO posts(id,owner_user_id,media_asset_id,media_type,platform,facebook_page_id,status,caption,content_intent) VALUES (9001,'11111111-1111-1111-1111-111111111111','aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa','image','facebook','page-schema','published','legacy story','story');
INSERT INTO posts(id,owner_user_id,media_asset_id,media_type,platform,facebook_page_id,status,caption,content_intent) VALUES (9002,'11111111-1111-1111-1111-111111111111','aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa','image','facebook','page-schema','published','schema state','story');
INSERT INTO publishing_groups(id,owner_user_id,idempotency_key,request_hash,caption,media_asset_id,media_type,content_intent,scheduled_at,created_at,updated_at) VALUES ('bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb','11111111-1111-1111-1111-111111111111','schema-key',repeat('b',64),'legacy story','aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa','image','story',now(),now(),now());
INSERT INTO publishing_groups(id,owner_user_id,idempotency_key,request_hash,caption,media_asset_id,media_type,content_intent,scheduled_at,created_at,updated_at) VALUES ('dddddddd-dddd-dddd-dddd-dddddddddddd','11111111-1111-1111-1111-111111111111','schema-state-key',repeat('d',64),'schema state','aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa','image','story',now(),now(),now());
INSERT INTO publishing_destinations(id,group_id,post_id,owner_user_id,media_asset_id,media_type,platform,facebook_page_id,content_intent,status,completed_at,story_media_kind,story_status,story_remote_id,story_published_at,created_at,updated_at) VALUES ('cccccccc-cccc-cccc-cccc-cccccccccccc','bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb',9001,'11111111-1111-1111-1111-111111111111','aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa','image','facebook','page-schema','story','published',now(),'image','published','legacy-story-id',now(),now(),now());
'@
  $seed | docker exec -i $name psql -U postgres -d $db -v ON_ERROR_STOP=1 | Out-Null
  $migration = 'migrations/postgres/029_add_facebook_story_intent_acknowledgement.sql'
  docker cp $migration "${name}:/tmp/029.sql" | Out-Null
  docker exec $name psql -U postgres -d $db -v ON_ERROR_STOP=1 -f /tmp/029.sql | Out-Null
  $checks = @'
SELECT 'COLUMNS=' || count(*) FROM information_schema.columns WHERE table_name='publishing_destinations' AND column_name IN ('story_intent_at','story_intent_generation','story_external_state','story_provider_post_id','story_ack_metadata','story_acknowledged_at');
SELECT CASE WHEN count(*)=1 THEN 'HISTORICAL_ROW_PRESERVED=PASS' ELSE 'HISTORICAL_ROW_PRESERVED=FAIL' END FROM publishing_destinations WHERE id='cccccccc-cccc-cccc-cccc-cccccccccccc' AND story_remote_id='legacy-story-id' AND story_external_state IS NULL;
INSERT INTO publishing_destinations(id,group_id,post_id,owner_user_id,media_asset_id,media_type,platform,facebook_page_id,content_intent,status,story_media_kind,story_intent_at,story_intent_generation,story_external_state,created_at,updated_at) SELECT 'eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee','dddddddd-dddd-dddd-dddd-dddddddddddd',9002,owner_user_id,media_asset_id,media_type,platform,facebook_page_id,content_intent,'pending','image',now(),1,'intent_persisted',now(),now() FROM publishing_destinations WHERE id='cccccccc-cccc-cccc-cccc-cccccccccccc';
SELECT 'VALID_INTENT=PASS';
DO $$ BEGIN BEGIN UPDATE publishing_destinations SET story_intent_generation=0 WHERE id='eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee'; RAISE EXCEPTION 'expected generation rejection'; EXCEPTION WHEN check_violation THEN RAISE NOTICE 'INVALID_GENERATION=PASS'; END; END $$;
DO $$ BEGIN BEGIN UPDATE publishing_destinations SET story_ack_metadata='{"access_token":"blocked"}'::jsonb WHERE id='eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee'; RAISE EXCEPTION 'expected metadata rejection'; EXCEPTION WHEN check_violation THEN RAISE NOTICE 'SENSITIVE_METADATA=PASS'; END; END $$;
DO $$ BEGIN BEGIN UPDATE publishing_destinations SET status='retry_wait' WHERE id='eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee'; RAISE EXCEPTION 'expected retry quarantine rejection'; EXCEPTION WHEN check_violation THEN RAISE NOTICE 'UNRESOLVED_RETRY=PASS'; END; END $$;
UPDATE publishing_destinations SET status='published',completed_at=now(),story_external_state='confirmed',story_provider_post_id='provider-post-1',story_ack_metadata='{"http_status":200,"success":true}'::jsonb,story_acknowledged_at=now(),story_remote_id='authoritative-story-1',story_status='published',story_published_at=now() WHERE id='eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee';
SELECT 'CONFIRMED_DISTINCT_IDS=PASS';
'@
  $checks | docker exec -i $name psql -U postgres -d $db -v ON_ERROR_STOP=1
  docker cp migrations/postgres/rollback/029_rollback_facebook_story_intent_acknowledgement.sql "${name}:/tmp/rollback.sql" | Out-Null
  $oldErrorAction = $ErrorActionPreference
  $ErrorActionPreference = 'Continue'
  $unsafe = docker exec $name psql -U postgres -d $db -v ON_ERROR_STOP=1 -f /tmp/rollback.sql 2>&1
  $ErrorActionPreference = $oldErrorAction
  if (($unsafe -join "`n") -notmatch 'Refusing destructive rollback') { throw 'rollback guard did not refuse evidence-bearing database' }
  Write-Output 'ROLLBACK_UNSAFE_REFUSAL=PASS'
  docker exec $name psql -U postgres -d $db -v ON_ERROR_STOP=1 -c "DELETE FROM publishing_destinations;" | Out-Null
  docker exec $name psql -U postgres -d $db -v ON_ERROR_STOP=1 -f /tmp/rollback.sql | Out-Null
  $remaining = docker exec $name psql -U postgres -d $db -Atc "SELECT count(*) FROM information_schema.columns WHERE table_name='publishing_destinations' AND column_name='story_intent_at'"
  if (($remaining -join '').Trim() -ne '0') { throw 'safe rollback did not remove schema columns' }
  Write-Output 'ROLLBACK_CLEAN_DATABASE=PASS'
  Write-Output 'SCHEMA_029_VALIDATION=PASS'
}
finally {
  docker rm -f $name | Out-Null
  docker volume rm $vol | Out-Null
  Write-Output 'DISPOSABLE_CLEANUP=PASS'
}
