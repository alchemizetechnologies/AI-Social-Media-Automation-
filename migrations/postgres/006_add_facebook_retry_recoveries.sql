BEGIN;

DO $$
BEGIN
    IF to_regclass('public.posts') IS NULL THEN
        RAISE EXCEPTION 'Expected PostgreSQL table public.posts to exist.';
    END IF;
END;
$$;

CREATE TABLE IF NOT EXISTS public.facebook_retry_recoveries (
    id SERIAL PRIMARY KEY,
    post_id INTEGER NOT NULL
        REFERENCES public.posts (id) ON DELETE RESTRICT,
    prior_facebook_publish_started_at TIMESTAMPTZ NOT NULL,
    recovered_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    operator_name VARCHAR(255) NOT NULL
);

CREATE INDEX IF NOT EXISTS ix_facebook_retry_recoveries_post_id
    ON public.facebook_retry_recoveries (post_id);

COMMIT;
