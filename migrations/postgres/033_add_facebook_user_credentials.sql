CREATE TABLE IF NOT EXISTS public.facebook_user_credentials (
    id VARCHAR(36) PRIMARY KEY,
    internal_user_id VARCHAR(36) NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
    provider_user_id VARCHAR(255) NOT NULL,
    encrypted_access_token BYTEA NOT NULL,
    encryption_key_version SMALLINT NOT NULL DEFAULT 1,
    token_expires_at TIMESTAMPTZ NULL,
    data_access_expires_at TIMESTAMPTZ NULL,
    status VARCHAR(32) NOT NULL DEFAULT 'active',
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    revoked_at TIMESTAMPTZ NULL,
    CONSTRAINT uq_fb_user_credential_owner_provider UNIQUE (internal_user_id, provider_user_id),
    CONSTRAINT ck_fb_user_credential_key_version_positive CHECK (encryption_key_version > 0),
    CONSTRAINT ck_fb_user_credential_status CHECK (status IN ('active','expired','revoked','reconnect_required'))
);
CREATE INDEX IF NOT EXISTS ix_fb_user_credential_owner_status ON public.facebook_user_credentials(internal_user_id,status);
