BEGIN;

ALTER TABLE public.publishing_groups
    ADD COLUMN content_intent VARCHAR(16) NOT NULL DEFAULT 'feed';

ALTER TABLE public.posts
    ADD COLUMN content_intent VARCHAR(16) NOT NULL DEFAULT 'feed';

ALTER TABLE public.publishing_destinations
    ADD COLUMN content_intent VARCHAR(16) NOT NULL DEFAULT 'feed',
    ADD COLUMN story_media_kind VARCHAR(16),
    ADD COLUMN story_container_id VARCHAR(255),
    ADD COLUMN story_remote_id VARCHAR(255),
    ADD COLUMN story_status VARCHAR(32),
    ADD COLUMN story_published_at TIMESTAMPTZ,
    ADD COLUMN story_expires_at TIMESTAMPTZ,
    ADD COLUMN story_last_checked_at TIMESTAMPTZ,
    ADD COLUMN story_error_code VARCHAR(64),
    ADD COLUMN story_error_detail VARCHAR(2048);

ALTER TABLE public.publishing_groups
    ADD CONSTRAINT ck_publishing_group_content_intent
    CHECK (content_intent IN ('feed','story'));

ALTER TABLE public.posts
    ADD CONSTRAINT ck_posts_content_intent CHECK (content_intent IN ('feed','story'));

ALTER TABLE public.publishing_destinations
    ADD CONSTRAINT ck_publishing_content_intent
    CHECK (content_intent IN ('feed','story')),
    ADD CONSTRAINT ck_publishing_story_fields
    CHECK (
        (content_intent = 'feed'
         AND story_media_kind IS NULL AND story_container_id IS NULL
         AND story_remote_id IS NULL AND story_status IS NULL
         AND story_published_at IS NULL AND story_expires_at IS NULL
         AND story_last_checked_at IS NULL AND story_error_code IS NULL
         AND story_error_detail IS NULL)
        OR
        (content_intent = 'story'
         AND story_media_kind IS NOT NULL
         AND story_media_kind IN ('image','video')
         AND media_type = story_media_kind)
    ),
    ADD CONSTRAINT ck_publishing_story_status
    CHECK (story_status IS NULL OR story_status IN
        ('pending','claimed','submitted','publishing','published','expired',
         'failed','retry_wait','cancelled','reconciliation_required')),
    ADD CONSTRAINT ck_publishing_story_timestamps
    CHECK (
        (story_expires_at IS NULL OR story_published_at IS NULL
         OR story_expires_at > story_published_at)
        AND (story_status <> 'published' OR story_published_at IS NOT NULL)
        AND (story_status <> 'expired' OR story_expires_at IS NOT NULL)
    );

CREATE INDEX ix_publishing_story_status
    ON public.publishing_destinations (story_status, story_expires_at)
    WHERE content_intent = 'story';

COMMIT;
