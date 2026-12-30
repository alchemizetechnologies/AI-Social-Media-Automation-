BEGIN;
CREATE TABLE public.ai_generation_jobs (
 id UUID PRIMARY KEY, owner_user_id VARCHAR(36) NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
 idempotency_key VARCHAR(128) NOT NULL, prompt TEXT NOT NULL, negative_prompt TEXT,
 parameters JSONB NOT NULL DEFAULT '{}'::jsonb, content_type VARCHAR(16) NOT NULL CHECK(content_type IN ('image','video','reel','story','text')),
 provider VARCHAR(32) NOT NULL, model VARCHAR(255) NOT NULL, provider_request_id VARCHAR(255),
 status VARCHAR(32) NOT NULL DEFAULT 'queued' CHECK(status IN ('queued','submitted','processing','completed','failed','reconciliation_required')),
 media_asset_id UUID REFERENCES public.media_assets(id) ON DELETE RESTRICT, error_code VARCHAR(64), error_detail TEXT,
 usage JSONB, created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP, completed_at TIMESTAMPTZ,
 CONSTRAINT uq_ai_generation_owner_key UNIQUE(owner_user_id,idempotency_key)
);
CREATE INDEX ix_ai_generation_owner_created ON public.ai_generation_jobs(owner_user_id,created_at,id);
COMMIT;
