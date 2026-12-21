BEGIN;

ALTER TABLE public.publishing_destinations DROP CONSTRAINT ck_publishing_target;

ALTER TABLE public.publishing_destinations ADD CONSTRAINT ck_publishing_target CHECK ((platform = 'facebook' AND facebook_page_id IS NOT NULL AND instagram_account_id IS NULL AND media_type IN ('image','video','reel')) OR (platform = 'instagram' AND instagram_account_id IS NOT NULL AND facebook_page_id IS NULL AND media_type IN ('image','video','reel')));

CREATE TABLE public.facebook_reel_jobs (
    post_id INTEGER NOT NULL,
    owner_user_id VARCHAR(36) NOT NULL,
    facebook_page_id VARCHAR(255) NOT NULL,
    media_asset_id UUID NOT NULL,
    platform VARCHAR(50) DEFAULT 'facebook' NOT NULL,
    media_type VARCHAR(16) DEFAULT 'reel' NOT NULL,
    state VARCHAR(32) DEFAULT 'queued' NOT NULL,
    remote_reel_id VARCHAR(255),
    credential_binding VARCHAR(64),
    content_binding VARCHAR(64),
    upload_url VARCHAR(512),
    upload_started_at TIMESTAMP WITH TIME ZONE,
    upload_attempts INTEGER DEFAULT 0 NOT NULL,
    deadline_at TIMESTAMP WITH TIME ZONE,
    uploaded_bytes BIGINT DEFAULT 0 NOT NULL,
    attempt_count INTEGER DEFAULT 0 NOT NULL,
    generation BIGINT DEFAULT 0 NOT NULL,
    lease_owner VARCHAR(128),
    lease_expires_at TIMESTAMP WITH TIME ZONE,
    due_at TIMESTAMP WITH TIME ZONE DEFAULT now(),
    publish_started_at TIMESTAMP WITH TIME ZONE,
    published_at TIMESTAMP WITH TIME ZONE,
    permalink VARCHAR(2048),
    error_code VARCHAR(64),
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    PRIMARY KEY (post_id),
    CONSTRAINT fk_fb_reel_destination FOREIGN KEY(post_id) REFERENCES public.publishing_destinations (post_id) ON DELETE RESTRICT ON UPDATE RESTRICT,
    CONSTRAINT fk_fb_reel_post FOREIGN KEY(post_id, owner_user_id, facebook_page_id, media_asset_id, platform, media_type) REFERENCES public.posts (id, owner_user_id, facebook_page_id, media_asset_id, platform, media_type) ON DELETE RESTRICT ON UPDATE RESTRICT,
    CONSTRAINT fk_fb_reel_page FOREIGN KEY(owner_user_id, facebook_page_id) REFERENCES public.facebook_page_credentials (internal_user_id, page_id) ON DELETE RESTRICT ON UPDATE RESTRICT,
    CONSTRAINT fk_fb_reel_asset FOREIGN KEY(media_asset_id, owner_user_id, media_type) REFERENCES public.media_assets (id, owner_user_id, media_type) ON DELETE RESTRICT ON UPDATE RESTRICT,
    CONSTRAINT uq_fb_reel_remote UNIQUE (remote_reel_id),
    CONSTRAINT ck_fb_reel_binding CHECK ((credential_binding IS NULL OR length(credential_binding) = 64) AND (content_binding IS NULL OR length(content_binding) = 64)),
    CONSTRAINT ck_fb_reel_upload_url CHECK (upload_url IS NULL OR (remote_reel_id IS NOT NULL AND substr(upload_url, 1, 42) = 'https://rupload.facebook.com/video-upload/')),
    CONSTRAINT ck_fb_reel_upload_marker CHECK (upload_started_at IS NULL OR remote_reel_id IS NOT NULL),
    CONSTRAINT ck_fb_reel_target CHECK (platform = 'facebook' AND media_type = 'reel' AND length(trim(facebook_page_id)) > 0),
    CONSTRAINT ck_fb_reel_state CHECK (state IN ('queued','initializing','uploading','publishing','verifying','published','failed','reconciliation_required','cancelled')),
    CONSTRAINT ck_fb_reel_counters CHECK (generation >= 0 AND attempt_count >= 0 AND upload_attempts BETWEEN 0 AND 3 AND uploaded_bytes BETWEEN 0 AND 300000000),
    CONSTRAINT ck_fb_reel_lease CHECK ((lease_owner IS NULL AND lease_expires_at IS NULL) OR (lease_owner IS NOT NULL AND length(trim(lease_owner)) > 0 AND lease_expires_at IS NOT NULL AND generation > 0 AND state IN ('queued','initializing','uploading','publishing','verifying'))),
    CONSTRAINT ck_fb_reel_due CHECK ((state IN ('queued','initializing','uploading','publishing','verifying')) = (due_at IS NOT NULL)),
    CONSTRAINT ck_fb_reel_remote CHECK ((remote_reel_id IS NULL AND uploaded_bytes = 0 AND state IN ('queued','initializing','failed','cancelled','reconciliation_required')) OR (remote_reel_id IS NOT NULL AND length(trim(remote_reel_id)) > 0 AND state NOT IN ('queued','initializing'))),
    CONSTRAINT ck_fb_reel_attempt CHECK ((publish_started_at IS NOT NULL AND remote_reel_id IS NOT NULL AND state IN ('publishing','verifying','published','reconciliation_required')) OR (publish_started_at IS NULL AND state NOT IN ('publishing','verifying','published'))),
    CONSTRAINT ck_fb_reel_result CHECK ((state = 'published') = (published_at IS NOT NULL) AND (permalink IS NULL OR state = 'published'))
);

CREATE INDEX ix_fb_reel_due ON public.facebook_reel_jobs (due_at, post_id) WHERE due_at IS NOT NULL;

CREATE INDEX ix_fb_reel_lease ON public.facebook_reel_jobs (lease_expires_at) WHERE lease_expires_at IS NOT NULL;

CREATE INDEX ix_fb_reel_page_attempt ON public.facebook_reel_jobs (facebook_page_id, publish_started_at);

COMMIT;
