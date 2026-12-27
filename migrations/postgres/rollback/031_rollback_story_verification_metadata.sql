BEGIN;
DO $$ BEGIN
 IF EXISTS (SELECT 1 FROM public.publishing_destinations WHERE story_ack_metadata ? 'verification') THEN
  RAISE EXCEPTION 'Refusing rollback: Story verification evidence exists.';
 END IF;
END $$;
ALTER TABLE public.publishing_destinations DROP CONSTRAINT IF EXISTS ck_fb_story_ack_metadata;
ALTER TABLE public.publishing_destinations ADD CONSTRAINT ck_fb_story_ack_metadata CHECK (
 platform <> 'facebook' OR content_intent <> 'story' OR story_ack_metadata IS NULL
 OR (jsonb_typeof(story_ack_metadata) = 'object' AND octet_length(story_ack_metadata::text) <= 1536
 AND (story_ack_metadata - ARRAY['http_status','fields','identifiers','success']) = '{}'::jsonb));
COMMIT;
