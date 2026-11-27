BEGIN;

DO $$
BEGIN
    IF to_regclass('public.posts') IS NULL THEN
        RAISE EXCEPTION 'Expected PostgreSQL table public.posts to exist.';
    END IF;
    IF to_regclass('public.backend_sessions') IS NULL THEN
        RAISE EXCEPTION 'Expected PostgreSQL table public.backend_sessions to exist.';
    END IF;
END;
$$;

CREATE TABLE IF NOT EXISTS public.users (
    id VARCHAR(36) PRIMARY KEY,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS public.user_identities (
    id VARCHAR(36) PRIMARY KEY,
    user_id VARCHAR(36) NOT NULL
        REFERENCES public.users (id) ON DELETE RESTRICT,
    provider VARCHAR(32) NOT NULL,
    authority VARCHAR(255) NOT NULL,
    subject VARCHAR(255) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_user_identities_provider_authority_subject
        UNIQUE (provider, authority, subject)
);

CREATE INDEX IF NOT EXISTS ix_user_identities_user_id
    ON public.user_identities (user_id);

ALTER TABLE public.posts
    ADD COLUMN IF NOT EXISTS owner_user_id VARCHAR(36)
        REFERENCES public.users (id) ON DELETE RESTRICT;

ALTER TABLE public.backend_sessions
    ADD COLUMN IF NOT EXISTS internal_user_id VARCHAR(36)
        REFERENCES public.users (id) ON DELETE RESTRICT;

CREATE INDEX IF NOT EXISTS ix_backend_sessions_internal_user_id
    ON public.backend_sessions (internal_user_id);

CREATE INDEX IF NOT EXISTS ix_posts_owner_user_id
    ON public.posts (owner_user_id);

COMMIT;
