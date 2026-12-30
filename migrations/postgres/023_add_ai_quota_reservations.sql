BEGIN;
CREATE TABLE public.ai_quota_reservations (id UUID PRIMARY KEY,job_id UUID NOT NULL REFERENCES public.ai_generation_jobs(id) ON DELETE CASCADE,owner_user_id VARCHAR(36) NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,state VARCHAR(16) NOT NULL DEFAULT 'reserved' CHECK(state IN ('reserved','released','consumed')),created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,released_at TIMESTAMPTZ,consumed_at TIMESTAMPTZ,provider_cost NUMERIC(18,8),CONSTRAINT uq_ai_quota_reservation_job UNIQUE(job_id));
CREATE INDEX ix_ai_quota_reservation_owner_created ON public.ai_quota_reservations(owner_user_id,created_at);
COMMIT;
