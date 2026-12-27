BEGIN;

DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM public.publishing_destinations
        WHERE platform = 'facebook' AND content_intent = 'story'
          AND (story_external_state IS NOT NULL OR story_provider_post_id IS NOT NULL
               OR story_ack_metadata IS NOT NULL OR story_acknowledged_at IS NOT NULL
               OR story_intent_at IS NOT NULL OR story_intent_generation IS NOT NULL)
    ) THEN
        RAISE EXCEPTION 'Refusing destructive rollback: Facebook Story intent or acknowledgement evidence exists.';
    END IF;
END $$;

DROP INDEX IF EXISTS public.ix_fb_story_external_recovery;
ALTER TABLE public.publishing_destinations
    DROP CONSTRAINT IF EXISTS ck_fb_story_confirmed_id,
    DROP CONSTRAINT IF EXISTS ck_fb_story_ack_timestamp,
    DROP CONSTRAINT IF EXISTS ck_fb_story_intent_scope,
    DROP CONSTRAINT IF EXISTS ck_fb_story_unresolved_retry,
    DROP CONSTRAINT IF EXISTS ck_fb_story_intent_timestamp,
    DROP CONSTRAINT IF EXISTS ck_fb_story_ack_metadata,
    DROP CONSTRAINT IF EXISTS ck_fb_story_intent_generation,
    DROP CONSTRAINT IF EXISTS ck_fb_story_external_state,
    DROP COLUMN IF EXISTS story_acknowledged_at,
    DROP COLUMN IF EXISTS story_ack_metadata,
    DROP COLUMN IF EXISTS story_provider_post_id,
    DROP COLUMN IF EXISTS story_external_state,
    DROP COLUMN IF EXISTS story_intent_generation,
    DROP COLUMN IF EXISTS story_intent_at;

COMMIT;
