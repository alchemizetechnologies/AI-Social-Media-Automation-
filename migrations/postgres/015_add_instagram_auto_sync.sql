-- Phase 4E.2. Requires 013 and 014. Existing owners remain opted out.
BEGIN;

-- Bind each submitted group to its actual Facebook Page, owner and media type.
CREATE UNIQUE INDEX uq_ig_sync_destination ON public.publishing_destinations (group_id, owner_user_id, facebook_page_id, media_type);

CREATE TABLE public.instagram_auto_sync_settings (
    owner_user_id VARCHAR(36) NOT NULL,
    instagram_account_id VARCHAR(255) NOT NULL,
    facebook_page_id VARCHAR(255) NOT NULL,
    enabled BOOLEAN DEFAULT false NOT NULL,
    sync_photos BOOLEAN DEFAULT true NOT NULL,
    native_sharing_disabled_confirmed BOOLEAN DEFAULT false NOT NULL,
    next_work_at TIMESTAMP WITH TIME ZONE,
    sync_videos BOOLEAN DEFAULT true NOT NULL,
    sync_reels BOOLEAN DEFAULT true NOT NULL,
    include_caption BOOLEAN DEFAULT true NOT NULL,
    activated_at TIMESTAMP WITH TIME ZONE,
    last_polled_at TIMESTAMP WITH TIME ZONE,
    next_poll_at TIMESTAMP WITH TIME ZONE,
    rate_limited_until TIMESTAMP WITH TIME ZONE,
    poll_failures INTEGER DEFAULT 0 NOT NULL,
    claim_generation BIGINT DEFAULT 0 NOT NULL,
    lease_owner VARCHAR(64),
    claimed_at TIMESTAMP WITH TIME ZONE,
    lease_expires_at TIMESTAMP WITH TIME ZONE,
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    PRIMARY KEY (owner_user_id),
    CONSTRAINT fk_ig_sync_instagram FOREIGN KEY(owner_user_id, instagram_account_id) REFERENCES public.instagram_account_credentials (internal_user_id, instagram_user_id) ON DELETE RESTRICT ON UPDATE RESTRICT,
    CONSTRAINT fk_ig_sync_page FOREIGN KEY(owner_user_id, facebook_page_id) REFERENCES public.facebook_page_credentials (internal_user_id, page_id) ON DELETE RESTRICT ON UPDATE RESTRICT,
    CONSTRAINT ck_ig_sync_lease CHECK (claim_generation >= 0 AND ((lease_owner IS NULL AND claimed_at IS NULL AND lease_expires_at IS NULL) OR (lease_owner IS NOT NULL AND length(trim(lease_owner)) > 0 AND claimed_at IS NOT NULL AND lease_expires_at IS NOT NULL AND lease_expires_at > claimed_at AND claim_generation > 0))),
    CONSTRAINT ck_ig_sync_confirmation CHECK (enabled = native_sharing_disabled_confirmed),
    CONSTRAINT ck_ig_sync_preferences CHECK (sync_photos OR sync_videos OR sync_reels),
    CONSTRAINT ck_ig_sync_activation CHECK ((enabled AND activated_at IS NOT NULL AND next_poll_at IS NOT NULL AND next_poll_at >= activated_at) OR (NOT enabled AND activated_at IS NULL AND next_poll_at IS NULL AND lease_owner IS NULL)),
    CONSTRAINT ck_ig_sync_failures CHECK (poll_failures >= 0),
    FOREIGN KEY(owner_user_id) REFERENCES public.users (id) ON DELETE RESTRICT
);

CREATE INDEX ix_ig_sync_poll ON public.instagram_auto_sync_settings (next_poll_at) WHERE enabled;

CREATE TABLE public.instagram_auto_sync_items (
    id UUID NOT NULL,
    owner_user_id VARCHAR(36) NOT NULL,
    instagram_account_id VARCHAR(255) NOT NULL,
    facebook_page_id VARCHAR(255) NOT NULL,
    instagram_media_id VARCHAR(255) NOT NULL,
    media_asset_id UUID,
    caption TEXT DEFAULT '' NOT NULL,
    reason VARCHAR(64),
    dispatch_after TIMESTAMP WITH TIME ZONE,
    dispatch_attempts INTEGER DEFAULT 0 NOT NULL,
    media_type VARCHAR(16) NOT NULL,
    activated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    published_at TIMESTAMP WITH TIME ZONE NOT NULL,
    publishing_group_id UUID,
    status VARCHAR(16) DEFAULT 'pending' NOT NULL,
    attempt_count INTEGER DEFAULT 0 NOT NULL,
    next_retry_at TIMESTAMP WITH TIME ZONE,
    claim_generation BIGINT DEFAULT 0 NOT NULL,
    lease_owner VARCHAR(64),
    claimed_at TIMESTAMP WITH TIME ZONE,
    lease_expires_at TIMESTAMP WITH TIME ZONE,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT fk_ig_sync_item_instagram FOREIGN KEY(owner_user_id, instagram_account_id) REFERENCES public.instagram_account_credentials (internal_user_id, instagram_user_id) ON DELETE RESTRICT ON UPDATE RESTRICT,
    CONSTRAINT fk_ig_sync_item_page FOREIGN KEY(owner_user_id, facebook_page_id) REFERENCES public.facebook_page_credentials (internal_user_id, page_id) ON DELETE RESTRICT ON UPDATE RESTRICT,
    CONSTRAINT ck_ig_sync_item_lease CHECK (claim_generation >= 0 AND ((lease_owner IS NULL AND claimed_at IS NULL AND lease_expires_at IS NULL) OR (lease_owner IS NOT NULL AND length(trim(lease_owner)) > 0 AND claimed_at IS NOT NULL AND lease_expires_at IS NOT NULL AND lease_expires_at > claimed_at AND claim_generation > 0))),
    CONSTRAINT uq_ig_sync_source_page UNIQUE (instagram_account_id, instagram_media_id, facebook_page_id),
    CONSTRAINT uq_ig_sync_group UNIQUE (publishing_group_id),
    CONSTRAINT fk_ig_sync_asset FOREIGN KEY(media_asset_id, owner_user_id, media_type) REFERENCES public.media_assets (id, owner_user_id, media_type) ON DELETE RESTRICT ON UPDATE RESTRICT,
    CONSTRAINT fk_ig_sync_group_asset FOREIGN KEY(publishing_group_id, owner_user_id, media_asset_id, media_type) REFERENCES public.publishing_groups (id, owner_user_id, media_asset_id, media_type) ON DELETE RESTRICT ON UPDATE RESTRICT,
    CONSTRAINT ck_ig_sync_import CHECK (status NOT IN ('imported','submitted','published') OR media_asset_id IS NOT NULL),
    CONSTRAINT fk_ig_sync_destination FOREIGN KEY(publishing_group_id, owner_user_id, facebook_page_id, media_type) REFERENCES public.publishing_destinations (group_id, owner_user_id, facebook_page_id, media_type) ON DELETE RESTRICT ON UPDATE RESTRICT,
    CONSTRAINT ck_ig_sync_source CHECK (length(trim(instagram_media_id)) > 0 AND media_type IN ('image','video','reel')),
    CONSTRAINT ck_ig_sync_after_activation CHECK (published_at > activated_at),
    CONSTRAINT ck_ig_sync_status CHECK (status IN ('pending','deferred','claimed','retry_wait','imported','submitted','published','skipped','failed')),
    CONSTRAINT ck_ig_sync_claim CHECK ((status = 'claimed') = (lease_owner IS NOT NULL)),
    CONSTRAINT ck_ig_sync_retry CHECK (attempt_count BETWEEN 0 AND 3 AND (status <> 'pending' OR attempt_count = 0) AND (status <> 'claimed' OR attempt_count > 0) AND (status = 'retry_wait') = (next_retry_at IS NOT NULL) AND (status <> 'retry_wait' OR attempt_count BETWEEN 1 AND 2)),
    CONSTRAINT ck_ig_sync_submission CHECK ((status IN ('submitted','published') AND publishing_group_id IS NOT NULL) OR (status NOT IN ('submitted','published') AND publishing_group_id IS NULL) OR status = 'failed'),
    CONSTRAINT ck_ig_sync_dispatch CHECK (dispatch_attempts BETWEEN 0 AND 3 AND (dispatch_after IS NULL OR status = 'imported')),
    FOREIGN KEY(owner_user_id) REFERENCES public.instagram_auto_sync_settings (owner_user_id) ON DELETE RESTRICT
);

CREATE INDEX ix_ig_sync_handoff ON public.instagram_auto_sync_items (owner_user_id, status, dispatch_after);

CREATE INDEX ix_ig_sync_history ON public.instagram_auto_sync_items (owner_user_id, created_at, id);

CREATE INDEX ix_ig_sync_lease ON public.instagram_auto_sync_items (lease_expires_at) WHERE status = 'claimed';

CREATE INDEX ix_ig_sync_retry ON public.instagram_auto_sync_items (status, next_retry_at);

COMMIT;
