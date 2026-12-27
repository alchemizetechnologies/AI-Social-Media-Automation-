BEGIN;

DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM public.publishing_destinations
        WHERE content_intent = 'story'
           OR story_media_kind IS NOT NULL
           OR story_container_id IS NOT NULL
           OR story_remote_id IS NOT NULL
           OR story_status IS NOT NULL
           OR story_published_at IS NOT NULL
           OR story_expires_at IS NOT NULL
           OR story_last_checked_at IS NOT NULL
           OR story_error_code IS NOT NULL
           OR story_error_detail IS NOT NULL
    ) THEN
        RAISE EXCEPTION 'Refusing destructive Story rollback: Story records exist.';
    END IF;
END $$;

DROP INDEX IF EXISTS public.ix_publishing_story_status;
ALTER TABLE public.publishing_destinations
    DROP CONSTRAINT IF EXISTS ck_publishing_story_status,
    DROP CONSTRAINT IF EXISTS ck_publishing_story_fields,
    DROP CONSTRAINT IF EXISTS ck_publishing_content_intent,
    DROP COLUMN IF EXISTS story_error_detail,
    DROP COLUMN IF EXISTS story_error_code,
    DROP COLUMN IF EXISTS story_last_checked_at,
    DROP COLUMN IF EXISTS story_expires_at,
    DROP COLUMN IF EXISTS story_published_at,
    DROP COLUMN IF EXISTS story_status,
    DROP COLUMN IF EXISTS story_remote_id,
    DROP COLUMN IF EXISTS story_container_id,
    DROP COLUMN IF EXISTS story_media_kind,
    DROP COLUMN IF EXISTS content_intent;

ALTER TABLE public.publishing_groups
    DROP CONSTRAINT IF EXISTS ck_publishing_group_content_intent,
    DROP COLUMN IF EXISTS content_intent;

ALTER TABLE public.posts
    DROP CONSTRAINT IF EXISTS ck_posts_content_intent,
    DROP COLUMN IF EXISTS content_intent;

COMMIT;
