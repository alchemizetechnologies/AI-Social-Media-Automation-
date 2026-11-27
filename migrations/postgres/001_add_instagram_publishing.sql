BEGIN;

DO $$
BEGIN
    IF to_regclass('public.posts') IS NULL THEN
        RAISE EXCEPTION 'Expected PostgreSQL table public.posts to exist.';
    END IF;
END;
$$;

ALTER TABLE public.posts
    ADD COLUMN IF NOT EXISTS instagram_container_id VARCHAR(255),
    ADD COLUMN IF NOT EXISTS instagram_media_id VARCHAR(255),
    ADD COLUMN IF NOT EXISTS instagram_permalink VARCHAR(2048),
    ADD COLUMN IF NOT EXISTS instagram_publish_started_at TIMESTAMPTZ;

CREATE UNIQUE INDEX IF NOT EXISTS uq_posts_instagram_media_id
    ON public.posts (instagram_media_id)
    WHERE instagram_media_id IS NOT NULL;

COMMIT;
