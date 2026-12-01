BEGIN;

DO $$
BEGIN
    IF to_regclass('public.users') IS NULL THEN
        RAISE EXCEPTION 'Expected PostgreSQL table public.users to exist.';
    END IF;
    IF to_regclass('public.backend_sessions') IS NULL THEN
        RAISE EXCEPTION 'Expected PostgreSQL table public.backend_sessions to exist.';
    END IF;
    IF to_regclass('public.posts') IS NULL THEN
        RAISE EXCEPTION 'Expected PostgreSQL table public.posts to exist.';
    END IF;
    IF to_regclass('public.facebook_page_credentials') IS NULL THEN
        RAISE EXCEPTION
            'Expected PostgreSQL table public.facebook_page_credentials to exist.';
    END IF;
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conrelid = 'public.facebook_page_credentials'::regclass
          AND conname = 'uq_facebook_page_credentials_user_page'
          AND contype = 'u'
    ) THEN
        RAISE EXCEPTION
            'Expected unique owner/Page constraint on public.facebook_page_credentials.';
    END IF;
    IF NOT EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'backend_sessions'
          AND column_name = 'internal_user_id'
    ) THEN
        RAISE EXCEPTION
            'Expected backend_sessions.internal_user_id from migration 005.';
    END IF;
    IF NOT EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'backend_sessions'
          AND column_name = 'session_id_hash'
    ) OR NOT EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'backend_sessions'
          AND column_name = 'expires_at'
    ) OR NOT EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'backend_sessions'
          AND column_name = 'revoked_at'
    ) THEN
        RAISE EXCEPTION
            'Expected the backend session columns from migrations 004 and 005.';
    END IF;
    IF NOT EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'posts'
          AND column_name = 'owner_user_id'
    ) THEN
        RAISE EXCEPTION 'Expected posts.owner_user_id from migration 005.';
    END IF;
    IF NOT EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'facebook_page_credentials'
          AND column_name = 'encrypted_access_token'
    ) OR NOT EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'facebook_page_credentials'
          AND column_name = 'encryption_key_version'
    ) THEN
        RAISE EXCEPTION
            'Expected credential columns from migration 007.';
    END IF;
END;
$$;

ALTER TABLE public.facebook_page_credentials
    ADD COLUMN IF NOT EXISTS page_name VARCHAR(255),
    ADD COLUMN IF NOT EXISTS is_active BOOLEAN NOT NULL DEFAULT TRUE;

ALTER TABLE public.facebook_page_credentials
    ALTER COLUMN encrypted_access_token DROP NOT NULL;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conrelid = 'public.facebook_page_credentials'::regclass
          AND conname = 'ck_facebook_page_credentials_active_token_consistency'
    ) THEN
        ALTER TABLE public.facebook_page_credentials
            ADD CONSTRAINT ck_facebook_page_credentials_active_token_consistency
            CHECK (
                (is_active AND encrypted_access_token IS NOT NULL)
                OR
                (NOT is_active AND encrypted_access_token IS NULL)
            );
    END IF;
END;
$$;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conrelid = 'public.backend_sessions'::regclass
          AND conname = 'uq_backend_sessions_session_owner'
          AND contype = 'u'
    ) THEN
        ALTER TABLE public.backend_sessions
            ADD CONSTRAINT uq_backend_sessions_session_owner
            UNIQUE (session_id_hash, internal_user_id);
    END IF;
END;
$$;

ALTER TABLE public.posts
    ADD COLUMN IF NOT EXISTS facebook_page_id VARCHAR(255);

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conrelid = 'public.posts'::regclass
          AND conname = 'ck_posts_facebook_page_requires_owner'
    ) THEN
        ALTER TABLE public.posts
            ADD CONSTRAINT ck_posts_facebook_page_requires_owner
            CHECK (
                facebook_page_id IS NULL
                OR owner_user_id IS NOT NULL
            );
    END IF;

    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conrelid = 'public.posts'::regclass
          AND conname = 'fk_posts_owner_facebook_page'
    ) THEN
        ALTER TABLE public.posts
            ADD CONSTRAINT fk_posts_owner_facebook_page
            FOREIGN KEY (owner_user_id, facebook_page_id)
            REFERENCES public.facebook_page_credentials
                (internal_user_id, page_id)
            ON DELETE RESTRICT;
    END IF;
END;
$$;

CREATE INDEX IF NOT EXISTS ix_posts_owner_facebook_page_id
    ON public.posts (owner_user_id, facebook_page_id);

CREATE TABLE IF NOT EXISTS public.facebook_oauth_connection_states (
    state_hash VARCHAR(64) PRIMARY KEY,
    internal_user_id VARCHAR(36) NOT NULL
        REFERENCES public.users (id) ON DELETE RESTRICT,
    session_id_hash VARCHAR(64) NOT NULL
        REFERENCES public.backend_sessions (session_id_hash) ON DELETE CASCADE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    expires_at TIMESTAMPTZ NOT NULL,
    consumed_at TIMESTAMPTZ NULL,
    CONSTRAINT uq_facebook_oauth_connection_state_binding
        UNIQUE (state_hash, internal_user_id, session_id_hash),
    CONSTRAINT fk_facebook_oauth_connection_state_session_owner
        FOREIGN KEY (session_id_hash, internal_user_id)
        REFERENCES public.backend_sessions (session_id_hash, internal_user_id)
        ON DELETE CASCADE,
    CONSTRAINT ck_facebook_oauth_connection_state_hash
        CHECK (length(state_hash) = 64),
    CONSTRAINT ck_facebook_oauth_connection_state_expiry
        CHECK (expires_at > created_at)
);

CREATE INDEX IF NOT EXISTS ix_facebook_oauth_connection_states_expires_at
    ON public.facebook_oauth_connection_states (expires_at);

CREATE TABLE IF NOT EXISTS public.facebook_oauth_pending_connections (
    state_hash VARCHAR(64) PRIMARY KEY,
    internal_user_id VARCHAR(36) NOT NULL,
    session_id_hash VARCHAR(64) NOT NULL,
    encrypted_user_access_token BYTEA NOT NULL,
    encryption_key_version SMALLINT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    expires_at TIMESTAMPTZ NOT NULL,
    CONSTRAINT fk_facebook_oauth_pending_connection_state_binding
        FOREIGN KEY (state_hash, internal_user_id, session_id_hash)
        REFERENCES public.facebook_oauth_connection_states
            (state_hash, internal_user_id, session_id_hash)
        ON DELETE CASCADE,
    CONSTRAINT ck_facebook_oauth_pending_connection_key_version_positive
        CHECK (encryption_key_version > 0),
    CONSTRAINT ck_facebook_oauth_pending_connection_expiry
        CHECK (expires_at > created_at)
);

CREATE INDEX IF NOT EXISTS ix_facebook_oauth_pending_connections_expires_at
    ON public.facebook_oauth_pending_connections (expires_at);

COMMIT;
