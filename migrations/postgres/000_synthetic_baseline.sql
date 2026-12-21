-- Disposable integration-test baseline only. Never run against production.
BEGIN;
CREATE TABLE public.posts (
    id integer PRIMARY KEY,
    caption text,
    image_url varchar(500),
    platform varchar(50),
    status varchar(50),
    user_id varchar(255)
);
CREATE TABLE public.backend_sessions (
    session_id_hash varchar(64) PRIMARY KEY,
    user_id varchar(255) NOT NULL,
    internal_user_id varchar(36) NOT NULL,
    expires_at timestamptz NOT NULL,
    revoked_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP
);
COMMIT;
