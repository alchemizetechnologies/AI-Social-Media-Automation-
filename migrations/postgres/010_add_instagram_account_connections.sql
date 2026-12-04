BEGIN;

DO $$
BEGIN
    IF to_regclass('public.users') IS NULL THEN
        RAISE EXCEPTION
            'Expected public.users from migration 005 before applying migration 010.';
    END IF;
    IF to_regclass('public.posts') IS NULL THEN
        RAISE EXCEPTION 'Expected public.posts to exist.';
    END IF;
    IF to_regclass('public.backend_sessions') IS NULL THEN
        RAISE EXCEPTION
            'Expected public.backend_sessions from migration 004.';
    END IF;
    IF NOT EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'posts'
          AND column_name = 'owner_user_id'
    ) THEN
        RAISE EXCEPTION
            'Expected posts.owner_user_id from migration 005.';
    END IF;
    IF NOT EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'backend_sessions'
          AND column_name IN (
              'session_id_hash',
              'internal_user_id',
              'expires_at',
              'revoked_at'
          )
        GROUP BY table_schema, table_name
        HAVING count(*) = 4
    ) THEN
        RAISE EXCEPTION
            'Expected owner-bound backend session columns from migrations 004 and 005.';
    END IF;
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conrelid = 'public.backend_sessions'::regclass
          AND conname = 'uq_backend_sessions_session_owner'
          AND contype = 'u'
    ) THEN
        RAISE EXCEPTION
            'Expected uq_backend_sessions_session_owner from migration 008.';
    END IF;
END;
$$;

CREATE TABLE IF NOT EXISTS public.instagram_account_credentials (
    id VARCHAR(36) PRIMARY KEY,
    internal_user_id VARCHAR(36) NOT NULL
        REFERENCES public.users (id) ON DELETE RESTRICT,
    instagram_user_id VARCHAR(255) NOT NULL,
    instagram_username VARCHAR(255) NULL,
    account_type VARCHAR(32) NULL,
    encrypted_access_token BYTEA NULL,
    token_expires_at TIMESTAMPTZ NULL,
    granted_permissions JSONB NOT NULL DEFAULT '[]'::jsonb,
    encryption_key_version SMALLINT NOT NULL DEFAULT 1,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_instagram_account_credentials_user_account
        UNIQUE (internal_user_id, instagram_user_id),
    CONSTRAINT ck_instagram_account_credentials_account_id_nonempty
        CHECK (length(instagram_user_id) > 0),
    CONSTRAINT ck_instagram_account_credentials_key_version_positive
        CHECK (encryption_key_version > 0),
    CONSTRAINT ck_instagram_account_credentials_active_token_consistency
        CHECK (
            (is_active AND encrypted_access_token IS NOT NULL)
            OR
            (NOT is_active AND encrypted_access_token IS NULL)
        )
);

CREATE INDEX IF NOT EXISTS ix_instagram_account_credentials_owner_active
    ON public.instagram_account_credentials (internal_user_id, is_active);

ALTER TABLE public.posts
    ADD COLUMN IF NOT EXISTS instagram_account_id VARCHAR(255) NULL;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conrelid = 'public.posts'::regclass
          AND conname = 'ck_posts_instagram_account_requires_owner'
    ) THEN
        ALTER TABLE public.posts
            ADD CONSTRAINT ck_posts_instagram_account_requires_owner
            CHECK (
                instagram_account_id IS NULL
                OR owner_user_id IS NOT NULL
            );
    END IF;

    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conrelid = 'public.posts'::regclass
          AND conname = 'fk_posts_owner_instagram_account'
    ) THEN
        ALTER TABLE public.posts
            ADD CONSTRAINT fk_posts_owner_instagram_account
            FOREIGN KEY (owner_user_id, instagram_account_id)
            REFERENCES public.instagram_account_credentials
                (internal_user_id, instagram_user_id)
            ON DELETE RESTRICT;
    END IF;
END;
$$;

CREATE INDEX IF NOT EXISTS ix_posts_owner_instagram_account_id
    ON public.posts (owner_user_id, instagram_account_id);

CREATE TABLE IF NOT EXISTS public.instagram_oauth_connection_states (
    state_hash VARCHAR(64) PRIMARY KEY,
    internal_user_id VARCHAR(36) NOT NULL
        REFERENCES public.users (id) ON DELETE RESTRICT,
    session_id_hash VARCHAR(64) NOT NULL
        REFERENCES public.backend_sessions (session_id_hash) ON DELETE CASCADE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    expires_at TIMESTAMPTZ NOT NULL,
    consumed_at TIMESTAMPTZ NULL,
    CONSTRAINT fk_instagram_oauth_connection_state_session_owner
        FOREIGN KEY (session_id_hash, internal_user_id)
        REFERENCES public.backend_sessions (session_id_hash, internal_user_id)
        ON DELETE CASCADE,
    CONSTRAINT ck_instagram_oauth_connection_state_hash
        CHECK (length(state_hash) = 64),
    CONSTRAINT ck_instagram_oauth_connection_state_expiry
        CHECK (expires_at > created_at)
);

CREATE INDEX IF NOT EXISTS ix_instagram_oauth_connection_states_expires_at
    ON public.instagram_oauth_connection_states (expires_at);

COMMIT;
