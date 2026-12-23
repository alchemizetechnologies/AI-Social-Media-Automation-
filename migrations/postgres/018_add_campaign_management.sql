BEGIN;

-- This migration is intentionally transactional. Deployments should set these
-- session-local limits before invoking the file, for example:
-- SET lock_timeout = '5s'; SET statement_timeout = '60s';
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

DO $$
DECLARE
    required text[] := ARRAY['users','posts','publishing_groups'];
    v_table_name text;
BEGIN
    FOREACH v_table_name IN ARRAY required LOOP
        IF to_regclass('public.' || v_table_name) IS NULL THEN
            RAISE EXCEPTION 'Migration 018 requires public.%', v_table_name;
        END IF;
    END LOOP;
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns AS c WHERE c.table_schema='public' AND c.table_name='users' AND c.column_name='id' AND c.data_type='character varying')
       OR NOT EXISTS (SELECT 1 FROM information_schema.columns AS c WHERE c.table_schema='public' AND c.table_name='posts' AND c.column_name='id' AND c.data_type='integer')
       OR NOT EXISTS (SELECT 1 FROM information_schema.columns AS c WHERE c.table_schema='public' AND c.table_name='posts' AND c.column_name='owner_user_id' AND c.data_type='character varying')
       OR NOT EXISTS (SELECT 1 FROM information_schema.columns AS c WHERE c.table_schema='public' AND c.table_name='publishing_groups' AND c.column_name='id' AND c.data_type='uuid')
       OR NOT EXISTS (SELECT 1 FROM information_schema.columns AS c WHERE c.table_schema='public' AND c.table_name='publishing_groups' AND c.column_name='owner_user_id' AND c.data_type='character varying') THEN
        RAISE EXCEPTION 'Migration 018 prerequisite column types are incompatible';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_constraint WHERE conname IN ('uq_posts_id_owner','uq_publishing_id_owner','uq_campaigns_id_owner','uq_campaign_posts_campaign_group')) THEN
        RAISE EXCEPTION 'Migration 018 objects already exist; refusing partial or repeated application';
    END IF;
END $$;

-- Preconditions: posts.id is integer/PK, posts.owner_user_id and
-- publishing_groups.owner_user_id are VARCHAR(36), and publishing_groups.id is UUID.
-- The composite posts key is added only to make the owner-aware FK enforceable.
ALTER TABLE public.posts
    ADD CONSTRAINT uq_posts_id_owner UNIQUE (id, owner_user_id);
ALTER TABLE public.publishing_groups
    ADD CONSTRAINT uq_publishing_id_owner UNIQUE (id, owner_user_id);

CREATE TABLE public.campaigns (
    id UUID NOT NULL PRIMARY KEY,
    owner_user_id VARCHAR(36) NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
    name VARCHAR(255) NOT NULL,
    description TEXT,
    start_date TIMESTAMPTZ NOT NULL,
    end_date TIMESTAMPTZ NOT NULL,
    status VARCHAR(32) NOT NULL DEFAULT 'draft',
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    deleted_at TIMESTAMPTZ,
    CONSTRAINT uq_campaigns_id_owner UNIQUE (id, owner_user_id),
    CONSTRAINT ck_campaigns_name_nonempty CHECK (length(trim(name)) > 0),
    CONSTRAINT ck_campaigns_date_range CHECK (end_date >= start_date),
    CONSTRAINT ck_campaigns_status CHECK (status IN ('draft','scheduled','active','completed','cancelled','failed'))
);
CREATE INDEX ix_campaigns_owner_created ON public.campaigns(owner_user_id, created_at, id);
CREATE INDEX ix_campaigns_owner_status ON public.campaigns(owner_user_id, status);
CREATE INDEX ix_campaigns_owner_dates ON public.campaigns(owner_user_id, start_date, end_date);

CREATE TABLE public.campaign_posts (
    id UUID NOT NULL PRIMARY KEY,
    campaign_id UUID NOT NULL,
    owner_user_id VARCHAR(36) NOT NULL,
    post_id INTEGER,
    publishing_group_id UUID NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_campaign_posts_campaign_group UNIQUE (campaign_id, publishing_group_id),
    CONSTRAINT fk_campaign_posts_campaign_owner FOREIGN KEY (campaign_id, owner_user_id)
        REFERENCES public.campaigns(id, owner_user_id) ON DELETE RESTRICT,
    CONSTRAINT fk_campaign_posts_post_owner FOREIGN KEY (post_id, owner_user_id)
        REFERENCES public.posts(id, owner_user_id) ON DELETE RESTRICT,
    CONSTRAINT fk_campaign_posts_group_owner FOREIGN KEY (publishing_group_id, owner_user_id)
        REFERENCES public.publishing_groups(id, owner_user_id) ON DELETE RESTRICT
);
CREATE INDEX ix_campaign_posts_campaign_schedule ON public.campaign_posts(campaign_id, created_at, id);
CREATE INDEX ix_campaign_posts_owner_post ON public.campaign_posts(owner_user_id, post_id);

-- Campaign posts intentionally contain no schedule, publishing status, retry counter,
-- or lease. PublishingGroup.scheduled_at and PublishingDestination state remain
-- authoritative. Campaign date edits must validate all linked group schedules remain
-- within the new range; post rescheduling must update the linked PublishingGroup only.
-- Required deployment grants (least privilege): USAGE on schema public; SELECT,
-- INSERT, UPDATE on campaigns/campaign_posts; and sequence privileges only if a
-- deployment uses sequences (these tables do not). No DROP/ALTER grants are needed.
-- Safe rollback: only before campaign data exists, in a reviewed transaction; first
-- drop campaign_posts, then campaigns, then uq_publishing_id_owner and
-- uq_posts_id_owner. Never use CASCADE. Prefer dropping the disposable database
-- instead of manually rolling back a partially applied migration.

COMMIT;
