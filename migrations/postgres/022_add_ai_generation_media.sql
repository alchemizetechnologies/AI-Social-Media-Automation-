BEGIN;
CREATE TABLE public.ai_generation_media (id UUID PRIMARY KEY,job_id UUID NOT NULL REFERENCES public.ai_generation_jobs(id) ON DELETE CASCADE,owner_user_id VARCHAR(36) NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,media_asset_id UUID NOT NULL REFERENCES public.media_assets(id) ON DELETE RESTRICT,output_index INTEGER NOT NULL CHECK(output_index>=0),created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,CONSTRAINT uq_ai_generation_media_output UNIQUE(job_id,output_index),CONSTRAINT uq_ai_generation_media_asset UNIQUE(job_id,media_asset_id));
COMMIT;
