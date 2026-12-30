BEGIN;
CREATE TABLE IF NOT EXISTS public.engagement_metric_snapshots (
 id UUID PRIMARY KEY, owner_user_id VARCHAR(36) NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
 destination_id UUID REFERENCES public.publishing_destinations(id) ON DELETE CASCADE,
 platform VARCHAR(16) NOT NULL, media_type VARCHAR(16) NOT NULL, provider_object_id VARCHAR(255) NOT NULL,
 metric_name VARCHAR(64) NOT NULL, value NUMERIC(20,4), status VARCHAR(24) NOT NULL DEFAULT 'unavailable' CHECK(status IN ('available','unsupported','unavailable','permission_required','expired_credential','stale','failed')),
 reason VARCHAR(512), period_start TIMESTAMPTZ, period_end TIMESTAMPTZ, captured_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
 next_sync_at TIMESTAMPTZ, attempts INTEGER NOT NULL DEFAULT 0, last_error VARCHAR(512), lease_owner VARCHAR(128), lease_expires_at TIMESTAMPTZ,
 CONSTRAINT uq_engagement_metric_snapshot_key UNIQUE(owner_user_id,platform,provider_object_id,metric_name,period_start,period_end)
);
CREATE INDEX IF NOT EXISTS ix_engagement_metric_snapshots_owner_captured ON public.engagement_metric_snapshots(owner_user_id,captured_at);
COMMIT;
