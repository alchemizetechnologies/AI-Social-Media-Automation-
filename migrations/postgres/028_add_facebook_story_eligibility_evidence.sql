BEGIN;
CREATE TABLE IF NOT EXISTS public.facebook_story_eligibility_evidence (
    id VARCHAR(36) PRIMARY KEY,
    internal_user_id VARCHAR(36) NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
    page_credential_id VARCHAR(36) NOT NULL REFERENCES public.facebook_page_credentials(id) ON DELETE CASCADE,
    page_id VARCHAR(255) NOT NULL,
    credential_key_version SMALLINT NOT NULL,
    pages_show_list VARCHAR(16) NOT NULL,
    pages_read_engagement VARCHAR(16) NOT NULL,
    pages_manage_posts VARCHAR(16) NOT NULL,
    pages_read_user_content VARCHAR(16) NOT NULL,
    verified_tasks VARCHAR(512) NOT NULL,
    verified_at TIMESTAMPTZ NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    provenance VARCHAR(64) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT ck_fb_story_evidence_expiry CHECK (expires_at > verified_at),
    CONSTRAINT uq_fb_story_evidence_credential UNIQUE (page_credential_id)
);
CREATE INDEX IF NOT EXISTS ix_fb_story_evidence_owner_page
    ON public.facebook_story_eligibility_evidence(internal_user_id, page_id);
COMMIT;
