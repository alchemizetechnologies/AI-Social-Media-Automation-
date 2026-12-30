BEGIN;
ALTER TABLE public.publishing_destinations DROP CONSTRAINT IF EXISTS ck_fb_story_confirmed_id;
ALTER TABLE public.publishing_destinations ADD CONSTRAINT ck_fb_story_confirmed_id CHECK (
 platform <> 'facebook' OR content_intent <> 'story' OR story_external_state <> 'confirmed'
 OR ((story_remote_id IS NOT NULL AND story_status IN ('published','expired') AND story_published_at IS NOT NULL)
     OR (story_remote_id IS NULL AND story_status IN ('published','expired') AND story_published_at IS NOT NULL
         AND story_provider_post_id IS NOT NULL AND story_ack_metadata ? 'verification')));
COMMIT;
