BEGIN;
ALTER TABLE public.instagram_account_credentials
    ADD COLUMN IF NOT EXISTS operator_eligibility_status VARCHAR(32),
    ADD COLUMN IF NOT EXISTS operator_eligibility_source VARCHAR(64),
    ADD COLUMN IF NOT EXISTS operator_eligibility_verified_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS operator_eligibility_operator VARCHAR(255),
    ADD COLUMN IF NOT EXISTS operator_eligibility_evidence VARCHAR(2048);
CREATE INDEX IF NOT EXISTS ix_instagram_operator_story_eligibility
    ON public.instagram_account_credentials(internal_user_id, instagram_user_id, operator_eligibility_status);
COMMIT;
