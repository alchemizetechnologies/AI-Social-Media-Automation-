BEGIN;
ALTER TABLE public.ai_generation_jobs ADD COLUMN lease_owner VARCHAR(128);
ALTER TABLE public.ai_generation_jobs ADD COLUMN lease_expires_at TIMESTAMPTZ;
ALTER TABLE public.ai_generation_jobs ADD COLUMN attempt_count INTEGER NOT NULL DEFAULT 0 CHECK(attempt_count >= 0);
ALTER TABLE public.ai_generation_jobs ADD COLUMN reserved_at TIMESTAMPTZ;
ALTER TABLE public.ai_generation_jobs ADD COLUMN reservation_released_at TIMESTAMPTZ;
CREATE INDEX ix_ai_generation_queue ON public.ai_generation_jobs(status, lease_expires_at, created_at);
COMMIT;
