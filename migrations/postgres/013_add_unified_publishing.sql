BEGIN;

CREATE TABLE public.publishing_groups (
    id UUID NOT NULL,
    owner_user_id VARCHAR(36) NOT NULL,
    idempotency_key VARCHAR(128) NOT NULL,
    request_hash VARCHAR(64) NOT NULL,
    caption VARCHAR(2200) NOT NULL,
    media_asset_id UUID NOT NULL,
    media_type VARCHAR(16) NOT NULL,
    scheduled_at TIMESTAMP WITH TIME ZONE NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    cancelled_at TIMESTAMP WITH TIME ZONE,
    completed_at TIMESTAMP WITH TIME ZONE,
    PRIMARY KEY (id),
    CONSTRAINT uq_publishing_owner_key
        UNIQUE (owner_user_id, idempotency_key),
    CONSTRAINT uq_publishing_group_binding
        UNIQUE (id, owner_user_id, media_asset_id, media_type),
    CONSTRAINT fk_publishing_group_asset
        FOREIGN KEY (media_asset_id, owner_user_id, media_type)
        REFERENCES public.media_assets (id, owner_user_id, media_type)
        ON DELETE RESTRICT ON UPDATE RESTRICT,
    CONSTRAINT ck_publishing_request
        CHECK (length(trim(idempotency_key)) > 0 AND length(request_hash) = 64),
    CONSTRAINT ck_publishing_group_end
        CHECK (cancelled_at IS NULL OR completed_at IS NULL),
    FOREIGN KEY (owner_user_id)
        REFERENCES public.users (id) ON DELETE RESTRICT
);
CREATE INDEX ix_publishing_group_due ON public.publishing_groups (scheduled_at, id) WHERE cancelled_at IS NULL AND completed_at IS NULL;
CREATE INDEX ix_publishing_history ON public.publishing_groups (owner_user_id, created_at, id);

CREATE TABLE public.publishing_destinations (
    id UUID NOT NULL,
    group_id UUID NOT NULL,
    post_id INTEGER NOT NULL,
    owner_user_id VARCHAR(36) NOT NULL,
    media_asset_id UUID NOT NULL,
    media_type VARCHAR(16) NOT NULL,
    platform VARCHAR(50) NOT NULL,
    facebook_page_id VARCHAR(255),
    instagram_account_id VARCHAR(255),
    status VARCHAR(32) DEFAULT 'pending' NOT NULL,
    attempt_count INTEGER DEFAULT 0 NOT NULL,
    claim_generation BIGINT DEFAULT 0 NOT NULL,
    lease_owner VARCHAR(128),
    lease_expires_at TIMESTAMP WITH TIME ZONE,
    claimed_at TIMESTAMP WITH TIME ZONE,
    submitted_at TIMESTAMP WITH TIME ZONE,
    next_retry_at TIMESTAMP WITH TIME ZONE,
    error_code VARCHAR(64),
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    cancelled_at TIMESTAMP WITH TIME ZONE,
    completed_at TIMESTAMP WITH TIME ZONE,
    PRIMARY KEY (id),
    CONSTRAINT uq_publishing_platform
        UNIQUE (group_id, platform),
    CONSTRAINT uq_publishing_post
        UNIQUE (post_id),
    CONSTRAINT fk_publishing_group
        FOREIGN KEY (group_id, owner_user_id, media_asset_id, media_type)
        REFERENCES public.publishing_groups (id, owner_user_id, media_asset_id, media_type)
        ON DELETE RESTRICT ON UPDATE RESTRICT,
    CONSTRAINT fk_publishing_facebook_post
        FOREIGN KEY (post_id, owner_user_id, facebook_page_id, media_asset_id, platform, media_type)
        REFERENCES public.posts (id, owner_user_id, facebook_page_id, media_asset_id, platform, media_type)
        ON DELETE RESTRICT ON UPDATE RESTRICT,
    CONSTRAINT fk_publishing_instagram_post
        FOREIGN KEY (post_id, owner_user_id, instagram_account_id, media_asset_id, platform, media_type)
        REFERENCES public.posts (id, owner_user_id, instagram_account_id, media_asset_id, platform, media_type)
        ON DELETE RESTRICT ON UPDATE RESTRICT,
    CONSTRAINT ck_publishing_target
        CHECK ((platform = 'facebook' AND facebook_page_id IS NOT NULL
               AND instagram_account_id IS NULL AND media_type IN ('image','video'))
            OR (platform = 'instagram' AND instagram_account_id IS NOT NULL
               AND facebook_page_id IS NULL AND media_type IN ('image','video','reel'))),
    CONSTRAINT ck_publishing_status
        CHECK (status IN ('pending','claimed','submitted','retry_wait','published','failed','reconciliation_required','cancelled')),
    CONSTRAINT ck_publishing_counters
        CHECK (attempt_count >= 0 AND claim_generation >= 0),
    CONSTRAINT ck_publishing_lease
        CHECK ((status = 'claimed' AND claimed_at IS NOT NULL
               AND lease_owner IS NOT NULL AND length(trim(lease_owner)) > 0
               AND lease_expires_at IS NOT NULL AND lease_expires_at > claimed_at
               AND claim_generation > 0)
            OR (status <> 'claimed' AND lease_owner IS NULL AND lease_expires_at IS NULL)),
    CONSTRAINT ck_publishing_retry
        CHECK ((status = 'retry_wait') = (next_retry_at IS NOT NULL)),
    CONSTRAINT ck_publishing_cancel
        CHECK ((status = 'cancelled') = (cancelled_at IS NOT NULL)),
    CONSTRAINT ck_publishing_complete
        CHECK ((status IN ('published','failed')) = (completed_at IS NOT NULL))
);
CREATE INDEX ix_publishing_lease ON public.publishing_destinations (lease_expires_at, id) WHERE status = 'claimed';
CREATE INDEX ix_publishing_pending ON public.publishing_destinations (status, group_id);
CREATE INDEX ix_publishing_retry ON public.publishing_destinations (next_retry_at, id) WHERE status = 'retry_wait';

COMMIT;
