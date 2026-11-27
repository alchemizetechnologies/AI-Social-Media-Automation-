BEGIN;

CREATE TABLE IF NOT EXISTS public.backend_sessions (
    session_id_hash VARCHAR(64) PRIMARY KEY,
    user_id VARCHAR(255) NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    revoked_at TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS ix_backend_sessions_expires_at
    ON public.backend_sessions (expires_at);

COMMIT;
