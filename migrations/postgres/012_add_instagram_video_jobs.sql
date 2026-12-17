BEGIN;

ALTER TABLE public.posts
    ADD CONSTRAINT uq_posts_instagram_video_job_binding
    UNIQUE (id, owner_user_id, instagram_account_id, media_asset_id, platform, media_type);

CREATE TABLE public.instagram_video_jobs (
    post_id INTEGER PRIMARY KEY,
    owner_user_id VARCHAR(36) NOT NULL,
    account_id VARCHAR(255) NOT NULL,
    asset_id UUID NOT NULL,
    platform VARCHAR(50) NOT NULL DEFAULT 'instagram',
    media_type VARCHAR(16) NOT NULL,
    binding VARCHAR(64) NOT NULL,
    state VARCHAR(32) NOT NULL,
    generation INTEGER NOT NULL,
    container_id VARCHAR(255),
    capability_hash VARCHAR(64) UNIQUE,
    expires_at TIMESTAMPTZ,
    due_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    error_code VARCHAR(64),
    CONSTRAINT fk_instagram_video_post
        FOREIGN KEY (post_id, owner_user_id, account_id, asset_id, platform, media_type)
        REFERENCES public.posts
            (id, owner_user_id, instagram_account_id, media_asset_id, platform, media_type)
        ON UPDATE RESTRICT ON DELETE RESTRICT,
    CONSTRAINT fk_instagram_video_account
        FOREIGN KEY (owner_user_id, account_id)
        REFERENCES public.instagram_account_credentials (internal_user_id, instagram_user_id)
        ON UPDATE RESTRICT ON DELETE RESTRICT,
    CONSTRAINT fk_instagram_video_asset
        FOREIGN KEY (asset_id, owner_user_id, media_type)
        REFERENCES public.media_assets (id, owner_user_id, media_type)
        ON UPDATE RESTRICT ON DELETE RESTRICT,
    CONSTRAINT ck_instagram_video_platform CHECK (platform = 'instagram'),
    CONSTRAINT ck_instagram_video_account CHECK (length(account_id) BETWEEN 1 AND 64),
    CONSTRAINT ck_instagram_video_type CHECK (media_type IN ('video', 'reel')),
    CONSTRAINT ck_instagram_video_generation CHECK (generation > 0),
    CONSTRAINT ck_instagram_video_due CHECK (
        (state IN ('queued','creating','processing','publishing')) = (due_at IS NOT NULL)
    ),
    CONSTRAINT ck_instagram_video_capability CHECK (
        (state IN ('creating','processing')) = (capability_hash IS NOT NULL)
        AND (capability_hash IS NULL OR expires_at IS NOT NULL)
    ),
    CONSTRAINT ck_instagram_video_container CHECK (
        state NOT IN ('processing','publishing','published') OR container_id IS NOT NULL
    ),
    CONSTRAINT ck_instagram_video_state CHECK (
        state IN ('queued','creating','processing','publishing','failed',
                  'reconciliation_required','published')
    )
);
CREATE INDEX ix_instagram_video_due ON public.instagram_video_jobs (state, due_at);

COMMIT;
