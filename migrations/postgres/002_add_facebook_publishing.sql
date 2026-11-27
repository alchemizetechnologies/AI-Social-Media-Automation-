BEGIN;

DO $$
BEGIN
    IF to_regclass('public.posts') IS NULL THEN
        RAISE EXCEPTION 'Expected PostgreSQL table public.posts to exist.';
    END IF;
END;
$$;

ALTER TABLE public.posts
    ADD COLUMN IF NOT EXISTS facebook_post_id VARCHAR(255),
    ADD COLUMN IF NOT EXISTS facebook_permalink VARCHAR(2048),
    ADD COLUMN IF NOT EXISTS facebook_publish_started_at TIMESTAMPTZ;

CREATE UNIQUE INDEX IF NOT EXISTS uq_posts_facebook_post_id
    ON public.posts (facebook_post_id)
    WHERE facebook_post_id IS NOT NULL;

COMMIT;
