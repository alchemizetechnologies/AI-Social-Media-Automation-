BEGIN;

ALTER TABLE public.publishing_destinations
    ADD COLUMN story_intent_at TIMESTAMPTZ,
    ADD COLUMN story_intent_generation INTEGER,
    ADD COLUMN story_external_state VARCHAR(32),
    ADD COLUMN story_provider_post_id VARCHAR(255),
    ADD COLUMN story_ack_metadata JSONB,
    ADD COLUMN story_acknowledged_at TIMESTAMPTZ;

-- Conservatively classify only existing Facebook Story rows already requiring
-- review or showing an in-flight Story marker. Instagram and Feed rows remain untouched.
UPDATE public.publishing_destinations
SET story_external_state = 'uncertain'
WHERE platform = 'facebook' AND content_intent = 'story'
  AND story_external_state IS NULL
  AND (story_status = 'reconciliation_required'
       OR story_status = 'publishing'
       OR story_container_id IS NOT NULL)
  AND story_remote_id IS NULL;

ALTER TABLE public.publishing_destinations
    ADD CONSTRAINT ck_fb_story_intent_scope CHECK (
        (platform = 'facebook' AND content_intent = 'story') OR
        (story_intent_at IS NULL AND story_intent_generation IS NULL AND story_external_state IS NULL
         AND story_provider_post_id IS NULL AND story_ack_metadata IS NULL AND story_acknowledged_at IS NULL)),
    ADD CONSTRAINT ck_fb_story_external_state CHECK (
        platform <> 'facebook' OR content_intent <> 'story' OR story_external_state IS NULL
        OR story_external_state IN ('intent_persisted','photo_upload_started','photo_uploaded',
            'story_publish_started','provider_acknowledged','confirmed','uncertain')),
    ADD CONSTRAINT ck_fb_story_intent_generation CHECK (
        platform <> 'facebook' OR content_intent <> 'story' OR story_intent_generation IS NULL
        OR story_intent_generation > 0),
    ADD CONSTRAINT ck_fb_story_ack_metadata CHECK (
        platform <> 'facebook' OR content_intent <> 'story' OR story_ack_metadata IS NULL
        OR (jsonb_typeof(story_ack_metadata) = 'object'
            AND octet_length(story_ack_metadata::text) <= 1536
            AND (story_ack_metadata - ARRAY['http_status','fields','identifiers','success']) = '{}'::jsonb
            AND (NOT (story_ack_metadata ? 'success')
                 OR jsonb_typeof(story_ack_metadata->'success') = 'boolean'))),
    ADD CONSTRAINT ck_fb_story_intent_timestamp CHECK (
        platform <> 'facebook' OR content_intent <> 'story' OR story_external_state IS NULL
        OR story_intent_at IS NOT NULL OR story_external_state IN ('confirmed','uncertain')),
    ADD CONSTRAINT ck_fb_story_unresolved_retry CHECK (
        platform <> 'facebook' OR content_intent <> 'story' OR story_external_state IS NULL
        OR story_external_state NOT IN ('intent_persisted','photo_upload_started','photo_uploaded',
            'story_publish_started','provider_acknowledged','uncertain')
        OR status <> 'retry_wait'),
    ADD CONSTRAINT ck_fb_story_confirmed_id CHECK (
        platform <> 'facebook' OR content_intent <> 'story' OR story_external_state <> 'confirmed'
        OR (story_remote_id IS NOT NULL AND story_status = 'published' AND story_published_at IS NOT NULL)),
    ADD CONSTRAINT ck_fb_story_ack_timestamp CHECK (
        platform <> 'facebook' OR content_intent <> 'story' OR story_acknowledged_at IS NULL
        OR story_external_state IN ('provider_acknowledged','confirmed'));

CREATE INDEX ix_fb_story_external_recovery
    ON public.publishing_destinations (story_external_state, story_intent_at, lease_expires_at, id)
    WHERE platform = 'facebook' AND content_intent = 'story'
      AND story_external_state IS NOT NULL;

COMMIT;
