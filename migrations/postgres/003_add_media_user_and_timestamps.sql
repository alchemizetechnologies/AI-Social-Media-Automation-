BEGIN;

DO $$
BEGIN
    IF to_regclass('public.posts') IS NULL THEN
        RAISE EXCEPTION 'Expected PostgreSQL table public.posts to exist.';
    END IF;
END;
$$;

ALTER TABLE public.posts
    ADD COLUMN IF NOT EXISTS user_id VARCHAR(255),
    ADD COLUMN IF NOT EXISTS user_name VARCHAR(255),
    ADD COLUMN IF NOT EXISTS media_type VARCHAR(16) NOT NULL DEFAULT 'unknown',
    ADD COLUMN IF NOT EXISTS media_url TEXT,
    ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS published_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS instagram_status VARCHAR(50),
    ADD COLUMN IF NOT EXISTS facebook_status VARCHAR(50);

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conrelid = 'public.posts'::regclass
          AND conname = 'posts_media_type_check'
    ) THEN
        ALTER TABLE public.posts
            ADD CONSTRAINT posts_media_type_check
                CHECK (media_type IN ('unknown', 'image', 'video', 'reel'));
    END IF;
END;
$$;

CREATE INDEX IF NOT EXISTS ix_posts_user_created_at
    ON public.posts (user_id, created_at DESC, id DESC);

COMMIT;
