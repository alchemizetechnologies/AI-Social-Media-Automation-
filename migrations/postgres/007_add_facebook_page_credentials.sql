BEGIN;

DO $$
BEGIN
    IF to_regclass('public.users') IS NULL THEN
        RAISE EXCEPTION 'Expected PostgreSQL table public.users to exist.';
    END IF;
END;
$$;

CREATE TABLE IF NOT EXISTS public.facebook_page_credentials (
    id VARCHAR(36) PRIMARY KEY,
    internal_user_id VARCHAR(36) NOT NULL
        REFERENCES public.users (id) ON DELETE RESTRICT,
    page_id VARCHAR(255) NOT NULL,
    encrypted_access_token BYTEA NOT NULL,
    encryption_key_version SMALLINT NOT NULL DEFAULT 1,
    token_expires_at TIMESTAMPTZ NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_facebook_page_credentials_user_page
        UNIQUE (internal_user_id, page_id),
    CONSTRAINT ck_facebook_page_credentials_key_version_positive
        CHECK (encryption_key_version > 0)
);

COMMIT;
