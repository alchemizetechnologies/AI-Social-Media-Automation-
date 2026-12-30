BEGIN;
CREATE TABLE public.business_profiles (
 id uuid PRIMARY KEY, owner_user_id varchar(36) NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
 onboarding_method varchar(16) NOT NULL CHECK (onboarding_method IN ('manual','website')),
 completion_status varchar(16) NOT NULL CHECK (completion_status IN ('incomplete','complete')),
 company_name varchar(255) NOT NULL, industry varchar(255), description text, products_services text,
 website_url varchar(2048), location varchar(512), contact_details jsonb, logo varchar(2048), brand_colors jsonb,
 target_audience text, brand_tone varchar(255), preferred_language varchar(32), social_media_goals text,
 created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
 CONSTRAINT uq_business_profiles_owner UNIQUE(owner_user_id)
);
CREATE INDEX ix_business_profiles_owner ON public.business_profiles(owner_user_id);
COMMIT;
