BEGIN;
DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'facebook_image_reconciler') THEN
        CREATE ROLE facebook_image_reconciler NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT;
    END IF;
END $$;
CREATE TABLE IF NOT EXISTS public.facebook_image_reconciliation_audit (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(), post_id integer NOT NULL REFERENCES public.posts(id),
    publishing_group_id uuid NOT NULL REFERENCES public.publishing_groups(id), facebook_post_id varchar(255) NOT NULL,
    facebook_photo_id varchar(255) NOT NULL, permalink varchar(2048) NOT NULL, caption text NOT NULL,
    published_at timestamptz NOT NULL, evidence_hash varchar(64) NOT NULL, operator_label varchar(255) NOT NULL,
    database_operator varchar(255) NOT NULL, reconciled_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (post_id, facebook_post_id)
);
REVOKE ALL ON public.facebook_image_reconciliation_audit FROM PUBLIC;
REVOKE ALL ON public.facebook_image_reconciliation_audit FROM socialmedia_runtime;
GRANT SELECT, INSERT ON public.facebook_image_reconciliation_audit TO facebook_image_reconciler;
GRANT SELECT (owner_user_id, publishing_group_id, instagram_account_id, facebook_page_id, media_asset_id, media_type, status)
    ON public.instagram_auto_sync_items TO facebook_image_reconciler;
GRANT UPDATE (status, reason)
    ON public.instagram_auto_sync_items TO facebook_image_reconciler;

CREATE OR REPLACE FUNCTION public.guard_facebook_image_reconciliation()
RETURNS trigger LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, public AS $$
BEGIN
    IF OLD.media_type = 'image' AND OLD.status = 'reconciliation_required'
       AND NEW.status <> OLD.status
       AND NOT pg_has_role(current_user, 'facebook_image_reconciler', 'member') THEN
        RAISE EXCEPTION 'Facebook image reconciliation role required.';
    END IF;
    RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS guard_facebook_image_reconciliation ON public.posts;
CREATE TRIGGER guard_facebook_image_reconciliation
BEFORE UPDATE OF status ON public.posts
FOR EACH ROW EXECUTE FUNCTION public.guard_facebook_image_reconciliation();
CREATE OR REPLACE FUNCTION public.guard_facebook_image_destination_reconciliation()
RETURNS trigger LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, public AS $$
BEGIN
    IF OLD.media_type = 'image' AND OLD.platform = 'facebook'
       AND OLD.status = 'reconciliation_required' AND NEW.status <> OLD.status
       AND NOT pg_has_role(current_user, 'facebook_image_reconciler', 'member') THEN
        RAISE EXCEPTION 'Facebook image destination reconciliation role required.';
    END IF;
    RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS guard_facebook_image_destination_reconciliation ON public.publishing_destinations;
CREATE TRIGGER guard_facebook_image_destination_reconciliation
BEFORE UPDATE OF status ON public.publishing_destinations
FOR EACH ROW EXECUTE FUNCTION public.guard_facebook_image_destination_reconciliation();

CREATE OR REPLACE FUNCTION public.reconcile_facebook_image_publication(
    p_post_id integer, p_group_id uuid, p_destination_id uuid,
    p_facebook_post_id varchar, p_facebook_photo_id varchar, p_page_id varchar,
    p_caption text, p_published_at timestamptz, p_permalink varchar,
    p_operator_label varchar, p_evidence_hash varchar
) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE p public.posts%ROWTYPE; g public.publishing_groups%ROWTYPE; d public.publishing_destinations%ROWTYPE; now_at timestamptz := CURRENT_TIMESTAMP;
BEGIN
    IF NOT pg_has_role(current_user, 'facebook_image_reconciler', 'member') THEN RAISE EXCEPTION 'Operator reconciliation role required.'; END IF;
    IF p_facebook_post_id !~ '^[0-9]{1,255}_[0-9]{1,255}$' OR p_facebook_photo_id !~ '^[0-9]{1,255}$'
       OR p_page_id !~ '^[0-9]{1,255}$' OR split_part(p_facebook_post_id,'_',1) <> p_page_id
       OR p_permalink !~ '^https://[^?[:space:]]+$' OR p_caption IS NULL OR p_operator_label IS NULL OR btrim(p_operator_label) = ''
       OR p_evidence_hash !~ '^[a-f0-9]{64}$' OR p_published_at IS NULL THEN RAISE EXCEPTION 'Invalid reconciliation evidence.'; END IF;
    SELECT * INTO p FROM public.posts WHERE id=p_post_id FOR UPDATE;
    SELECT * INTO g FROM public.publishing_groups WHERE id=p_group_id FOR UPDATE;
    SELECT * INTO d FROM public.publishing_destinations WHERE id=p_destination_id AND post_id=p_post_id AND group_id=p_group_id FOR UPDATE;
    IF p.id IS NULL OR g.id IS NULL OR d.id IS NULL OR p.owner_user_id <> g.owner_user_id OR d.owner_user_id <> p.owner_user_id
       OR p.platform <> 'facebook' OR p.media_type <> 'image' OR d.platform <> 'facebook' OR d.media_type <> 'image'
       OR p.facebook_page_id <> p_page_id OR d.facebook_page_id <> p_page_id OR p.caption <> p_caption OR g.caption <> p_caption THEN RAISE EXCEPTION 'Reconciliation binding mismatch.'; END IF;
    IF p.facebook_publish_started_at IS NULL OR d.submitted_at IS NULL THEN RAISE EXCEPTION 'Original external submission marker is required.'; END IF;
    IF g.idempotency_key NOT LIKE 'ig-sync/%' OR NOT EXISTS (SELECT 1 FROM public.instagram_auto_sync_items i WHERE i.publishing_group_id=p_group_id AND i.owner_user_id=p.owner_user_id AND i.instagram_account_id IS NOT NULL AND i.facebook_page_id=p_page_id AND i.media_asset_id=p.media_asset_id AND i.media_type='image' AND i.status IN ('submitted','published')) THEN RAISE EXCEPTION 'Auto Sync source binding mismatch.'; END IF;
    IF d.status = 'published' AND p.facebook_post_id = p_facebook_post_id THEN RETURN true; END IF;
    IF p.status <> 'reconciliation_required' OR d.status <> 'reconciliation_required' OR d.lease_owner IS NOT NULL OR d.lease_expires_at IS NOT NULL THEN RAISE EXCEPTION 'Image is not an uncertain, unleased outcome.'; END IF;
    IF p.facebook_post_id IS NOT NULL AND p.facebook_post_id <> p_facebook_post_id THEN RAISE EXCEPTION 'Conflicting Facebook post ID.'; END IF;
    IF EXISTS (SELECT 1 FROM public.posts WHERE facebook_post_id=p_facebook_post_id AND id<>p_post_id) THEN RAISE EXCEPTION 'Remote Facebook post ID is already bound.'; END IF;
    UPDATE public.posts SET facebook_post_id=p_facebook_post_id, facebook_permalink=p_permalink, status='published', facebook_status='published', published_at=COALESCE(posts.published_at,p_published_at) WHERE id=p_post_id;
    UPDATE public.publishing_destinations SET status='published', error_code=NULL, completed_at=now_at WHERE id=d.id;
    UPDATE public.instagram_auto_sync_items SET status='published', reason=NULL WHERE publishing_group_id=p_group_id AND owner_user_id=p.owner_user_id;
    IF NOT EXISTS (SELECT 1 FROM public.publishing_destinations WHERE group_id=p_group_id AND status NOT IN ('published','failed','cancelled')) THEN UPDATE public.publishing_groups SET completed_at=COALESCE(completed_at,now_at), updated_at=now_at WHERE id=p_group_id; END IF;
    INSERT INTO public.facebook_image_reconciliation_audit(post_id,publishing_group_id,facebook_post_id,facebook_photo_id,permalink,caption,published_at,evidence_hash,operator_label,database_operator) VALUES (p_post_id,p_group_id,p_facebook_post_id,p_facebook_photo_id,p_permalink,p_caption,p_published_at,p_evidence_hash,btrim(p_operator_label),session_user);
    RETURN true;
END $$;
ALTER FUNCTION public.reconcile_facebook_image_publication(integer,uuid,uuid,varchar,varchar,varchar,text,timestamptz,varchar,varchar,varchar) OWNER TO facebook_image_reconciler;
REVOKE ALL ON FUNCTION public.reconcile_facebook_image_publication(integer,uuid,uuid,varchar,varchar,varchar,text,timestamptz,varchar,varchar,varchar) FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO facebook_image_reconciler;
GRANT SELECT, UPDATE ON public.posts, public.publishing_groups, public.publishing_destinations TO facebook_image_reconciler;
GRANT EXECUTE ON FUNCTION public.reconcile_facebook_image_publication(integer,uuid,uuid,varchar,varchar,varchar,text,timestamptz,varchar,varchar,varchar) TO facebook_image_reconciler;
COMMIT;
