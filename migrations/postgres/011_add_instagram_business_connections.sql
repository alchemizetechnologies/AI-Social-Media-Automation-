BEGIN;

DO $$
BEGIN
    IF to_regclass('public.users') IS NULL THEN
        RAISE EXCEPTION
            'Expected public.users before applying migration 011.';
    END IF;
    IF to_regclass('public.instagram_account_credentials') IS NULL THEN
        RAISE EXCEPTION
            'Expected instagram_account_credentials from migration 010.';
    END IF;
    IF to_regclass('public.posts') IS NULL THEN
        RAISE EXCEPTION 'Expected public.posts to exist.';
    END IF;
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conrelid = 'public.posts'::regclass
          AND conname = 'fk_posts_owner_instagram_account'
          AND contype = 'f'
    ) THEN
        RAISE EXCEPTION
            'Expected fk_posts_owner_instagram_account from migration 010.';
    END IF;
END;
$$;

CREATE TABLE IF NOT EXISTS public.instagram_business_connections (
    id VARCHAR(36) PRIMARY KEY,
    internal_user_id VARCHAR(36) NOT NULL
        REFERENCES public.users (id) ON DELETE RESTRICT,
    client_business_id VARCHAR(255) NOT NULL,
    config_id VARCHAR(255) NOT NULL,
    encrypted_system_user_token BYTEA NULL,
    encryption_key_version SMALLINT NOT NULL DEFAULT 1,
    token_expiry_kind VARCHAR(8) NOT NULL,
    token_expires_at TIMESTAMPTZ NULL,
    token_version INTEGER NOT NULL DEFAULT 1,
    connection_status VARCHAR(24) NOT NULL DEFAULT 'active',
    last_disconnected_at TIMESTAMPTZ NULL,
    last_revoked_at TIMESTAMPTZ NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_instagram_business_connections_owner_business_config
        UNIQUE (internal_user_id, client_business_id, config_id),
    CONSTRAINT uq_instagram_business_connections_id_owner
        UNIQUE (id, internal_user_id),
    CONSTRAINT ck_instagram_business_connections_business_id_nonempty
        CHECK (length(client_business_id) > 0),
    CONSTRAINT ck_instagram_business_connections_config_id_nonempty
        CHECK (length(config_id) > 0),
    CONSTRAINT ck_instagram_business_connections_key_version_positive
        CHECK (encryption_key_version > 0),
    CONSTRAINT ck_instagram_business_connections_token_version_positive
        CHECK (token_version > 0),
    CONSTRAINT ck_instagram_business_connections_status
        CHECK (
            connection_status IN (
                'active',
                'disconnected',
                'revoked',
                'reauth_required'
            )
        ),
    CONSTRAINT ck_instagram_business_connections_expiry_kind
        CHECK (
            (token_expiry_kind = 'never' AND token_expires_at IS NULL)
            OR
            (token_expiry_kind = 'finite' AND token_expires_at IS NOT NULL)
        ),
    CONSTRAINT ck_instagram_business_connections_active_token_consistency
        CHECK (
            (connection_status = 'active'
                AND encrypted_system_user_token IS NOT NULL)
            OR
            (connection_status <> 'active'
                AND encrypted_system_user_token IS NULL)
        )
);

CREATE INDEX IF NOT EXISTS ix_instagram_business_connections_owner_status
    ON public.instagram_business_connections (internal_user_id, connection_status);

CREATE TABLE IF NOT EXISTS public.instagram_business_connection_permissions (
    business_connection_id VARCHAR(36) NOT NULL,
    internal_user_id VARCHAR(36) NOT NULL
        REFERENCES public.users (id) ON DELETE RESTRICT,
    permission VARCHAR(128) NOT NULL,
    requested_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    verified_granted_at TIMESTAMPTZ NULL,
    CONSTRAINT pk_instagram_business_connection_permissions
        PRIMARY KEY (business_connection_id, internal_user_id, permission),
    CONSTRAINT fk_instagram_business_connection_permissions_owner
        FOREIGN KEY (business_connection_id, internal_user_id)
        REFERENCES public.instagram_business_connections (id, internal_user_id)
        ON DELETE CASCADE,
    CONSTRAINT ck_instagram_business_connection_permissions_nonempty
        CHECK (length(permission) > 0),
    CONSTRAINT ck_instagram_business_connection_permission_grant_verified
        CHECK (
            verified_granted_at IS NULL
            OR verified_granted_at >= requested_at
        )
);

CREATE INDEX IF NOT EXISTS ix_instagram_business_connection_permissions_owner
    ON public.instagram_business_connection_permissions
        (internal_user_id, business_connection_id);

ALTER TABLE public.instagram_account_credentials
    ADD COLUMN IF NOT EXISTS business_connection_id VARCHAR(36) NULL,
    ADD COLUMN IF NOT EXISTS account_disconnected_at TIMESTAMPTZ NULL;

UPDATE public.instagram_account_credentials
SET account_disconnected_at = COALESCE(updated_at, created_at, CURRENT_TIMESTAMP)
WHERE NOT is_active
  AND account_disconnected_at IS NULL;

ALTER TABLE public.instagram_account_credentials
    DROP CONSTRAINT IF EXISTS
        ck_instagram_account_credentials_active_token_consistency;

ALTER TABLE public.instagram_account_credentials
    ADD CONSTRAINT ck_instagram_account_credentials_active_token_consistency
    CHECK (
        (is_active
            AND (
                encrypted_access_token IS NOT NULL
                OR business_connection_id IS NOT NULL
            )
        )
        OR
        (NOT is_active AND encrypted_access_token IS NULL)
    );

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conrelid = 'public.instagram_account_credentials'::regclass
          AND conname =
              'fk_instagram_account_credentials_business_connection_owner'
          AND contype = 'f'
    ) THEN
        ALTER TABLE public.instagram_account_credentials
            ADD CONSTRAINT
                fk_instagram_account_credentials_business_connection_owner
            FOREIGN KEY (business_connection_id, internal_user_id)
            REFERENCES public.instagram_business_connections
                (id, internal_user_id)
            ON DELETE RESTRICT;
    END IF;
END;
$$;

CREATE INDEX IF NOT EXISTS
    ix_instagram_account_credentials_business_connection
    ON public.instagram_account_credentials
        (internal_user_id, business_connection_id, is_active);

COMMIT;
