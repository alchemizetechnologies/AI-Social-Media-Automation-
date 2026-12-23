BEGIN;

-- Reviewed rollback for 018. Run only against the same disposable database and
-- migration state that was used for 018. Never run this against production or
-- a database containing campaign data.
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

DO $$
DECLARE
    campaign_rows bigint;
    campaign_post_rows bigint;
    unexpected_dependencies integer;
BEGIN
    IF to_regclass('public.campaigns') IS NULL
       OR to_regclass('public.campaign_posts') IS NULL THEN
        RAISE EXCEPTION 'Rollback 018 requires both campaign tables';
    END IF;

    SELECT count(*) INTO campaign_rows FROM public.campaigns;
    SELECT count(*) INTO campaign_post_rows FROM public.campaign_posts;
    IF campaign_rows <> 0 OR campaign_post_rows <> 0 THEN
        RAISE EXCEPTION 'Rollback 018 refused: campaign data exists (% campaigns, % campaign posts)',
            campaign_rows, campaign_post_rows;
    END IF;

    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'public.campaigns'::regclass
                   AND conname = 'uq_campaigns_id_owner')
       OR NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'public.campaign_posts'::regclass
                   AND conname = 'uq_campaign_posts_campaign_group')
       OR NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'public.campaign_posts'::regclass
                   AND conname = 'fk_campaign_posts_campaign_owner')
       OR NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'public.campaign_posts'::regclass
                   AND conname = 'fk_campaign_posts_post_owner')
       OR NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'public.campaign_posts'::regclass
                   AND conname = 'fk_campaign_posts_group_owner') THEN
        RAISE EXCEPTION 'Rollback 018 refused: expected campaign constraints are incomplete';
    END IF;

    SELECT count(*) INTO unexpected_dependencies
    FROM pg_constraint c
    WHERE c.confrelid IN ('public.campaigns'::regclass, 'public.campaign_posts'::regclass)
      AND c.conrelid NOT IN ('public.campaigns'::regclass, 'public.campaign_posts'::regclass);
    IF unexpected_dependencies <> 0 THEN
        RAISE EXCEPTION 'Rollback 018 refused: unexpected external dependencies exist';
    END IF;

    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'public.publishing_groups'::regclass
                   AND conname = 'uq_publishing_id_owner')
       OR NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'public.posts'::regclass
                   AND conname = 'uq_posts_id_owner') THEN
        RAISE EXCEPTION 'Rollback 018 refused: 018 owner uniqueness constraints are incomplete';
    END IF;
END $$;

ALTER TABLE public.campaign_posts DROP CONSTRAINT fk_campaign_posts_group_owner;
ALTER TABLE public.campaign_posts DROP CONSTRAINT fk_campaign_posts_post_owner;
ALTER TABLE public.campaign_posts DROP CONSTRAINT fk_campaign_posts_campaign_owner;
DROP TABLE public.campaign_posts;
DROP TABLE public.campaigns;

ALTER TABLE public.publishing_groups DROP CONSTRAINT uq_publishing_id_owner;
ALTER TABLE public.posts DROP CONSTRAINT uq_posts_id_owner;

COMMIT;
