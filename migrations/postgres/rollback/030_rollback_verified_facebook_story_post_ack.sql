BEGIN;
DO $$
BEGIN
 IF EXISTS (SELECT 1 FROM public.publishing_destinations
            WHERE story_external_state='confirmed' AND story_remote_id IS NULL
              AND story_ack_metadata ? 'verification') THEN
   RAISE EXCEPTION 'Refusing rollback: verified Facebook Story publication evidence exists.';
 END IF;
END $$;
ALTER TABLE public.publishing_destinations DROP CONSTRAINT IF EXISTS ck_fb_story_confirmed_id;
ALTER TABLE public.publishing_destinations ADD CONSTRAINT ck_fb_story_confirmed_id CHECK (
 platform <> 'facebook' OR content_intent <> 'story' OR story_external_state <> 'confirmed'
 OR (story_remote_id IS NOT NULL AND story_status='published' AND story_published_at IS NOT NULL));
COMMIT;
