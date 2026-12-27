BEGIN;
ALTER TABLE public.publishing_destinations DROP CONSTRAINT IF EXISTS ck_fb_story_ack_metadata;
ALTER TABLE public.publishing_destinations ADD CONSTRAINT ck_fb_story_ack_metadata CHECK (
 platform <> 'facebook' OR content_intent <> 'story' OR story_ack_metadata IS NULL
 OR (jsonb_typeof(story_ack_metadata) = 'object' AND octet_length(story_ack_metadata::text) <= 1536
 AND (story_ack_metadata - ARRAY['http_status','fields','identifiers','success','verification']) = '{}'::jsonb
 AND (NOT (story_ack_metadata ? 'success') OR jsonb_typeof(story_ack_metadata->'success') = 'boolean')));
COMMIT;
