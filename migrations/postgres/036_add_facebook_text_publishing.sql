BEGIN;

ALTER TABLE public.publishing_groups
    ALTER COLUMN media_asset_id DROP NOT NULL;
ALTER TABLE public.publishing_destinations
    ALTER COLUMN media_asset_id DROP NOT NULL;

ALTER TABLE public.publishing_groups
    DROP CONSTRAINT IF EXISTS ck_publishing_group_text_feed;
ALTER TABLE public.publishing_groups
    ADD CONSTRAINT ck_publishing_group_text_feed CHECK (
        media_type <> 'text' OR (content_intent = 'feed' AND media_asset_id IS NULL)
    );

ALTER TABLE public.publishing_destinations
    DROP CONSTRAINT IF EXISTS ck_publishing_target;
ALTER TABLE public.publishing_destinations
    ADD CONSTRAINT ck_publishing_target CHECK (
        (platform = 'facebook' AND facebook_page_id IS NOT NULL AND instagram_account_id IS NULL
         AND media_type IN ('image','video','reel','text'))
        OR (platform = 'instagram' AND instagram_account_id IS NOT NULL AND facebook_page_id IS NULL
            AND media_type IN ('image','video','reel'))
    );
ALTER TABLE public.publishing_destinations
    DROP CONSTRAINT IF EXISTS ck_publishing_text_scope;
ALTER TABLE public.publishing_destinations
    ADD CONSTRAINT ck_publishing_text_scope CHECK (
        media_type <> 'text' OR (platform = 'facebook' AND content_intent = 'feed' AND media_asset_id IS NULL)
    );

COMMIT;
