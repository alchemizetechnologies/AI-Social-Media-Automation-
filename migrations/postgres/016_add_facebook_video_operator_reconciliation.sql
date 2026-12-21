BEGIN;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'facebook_video_reconciler') THEN
        CREATE ROLE facebook_video_reconciler NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT;
    END IF;
END $$;

DO $$
DECLARE
    required_columns constant text[] := ARRAY['id','post_id','publishing_group_id','facebook_video_id','facebook_post_id','permalink','operator_label','database_operator','evidence_hash','reconciled_at'];
    required_column text;
BEGIN
    IF to_regclass('public.facebook_video_reconciliation_audit') IS NOT NULL THEN
        FOREACH required_column IN ARRAY required_columns LOOP
            IF NOT EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_schema='public' AND table_name='facebook_video_reconciliation_audit'
                  AND information_schema.columns.column_name=required_column
            ) THEN
                RAISE EXCEPTION 'Existing facebook_video_reconciliation_audit is incompatible: missing column %', required_column;
            END IF;
        END LOOP;
        IF NOT EXISTS (
            SELECT 1 FROM pg_constraint c
            JOIN pg_class t ON t.oid=c.conrelid
            JOIN pg_namespace n ON n.oid=t.relnamespace
            WHERE n.nspname='public' AND t.relname='facebook_video_reconciliation_audit'
              AND c.contype='u'
              AND pg_get_constraintdef(c.oid) LIKE '%(post_id, facebook_video_id, facebook_post_id)%'
        ) THEN
            RAISE EXCEPTION 'Existing facebook_video_reconciliation_audit is incompatible: required unique constraint missing.';
        END IF;
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS public.facebook_video_reconciliation_audit (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    post_id integer NOT NULL REFERENCES public.posts(id),
    publishing_group_id uuid NOT NULL REFERENCES public.publishing_groups(id),
    facebook_video_id varchar(255) NOT NULL,
    facebook_post_id varchar(255) NOT NULL,
    permalink varchar(2048) NOT NULL,
    operator_label varchar(255) NOT NULL,
    database_operator varchar(255) NOT NULL,
    evidence_hash varchar(64) NOT NULL,
    reconciled_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (post_id, facebook_video_id, facebook_post_id)
);

REVOKE ALL ON public.facebook_video_reconciliation_audit FROM PUBLIC;
REVOKE ALL ON public.facebook_video_reconciliation_audit FROM socialmedia_runtime;
GRANT SELECT, INSERT ON public.facebook_video_reconciliation_audit TO facebook_video_reconciler;

CREATE OR REPLACE FUNCTION public.guard_facebook_video_job_update()
RETURNS trigger LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, public AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.state <> 'queued' OR NEW.phase <> 'preflight' OR NEW.external_request_started_at IS NOT NULL
           OR NEW.lease_generation <> 0 OR NEW.worker_lease_owner IS NOT NULL OR NEW.worker_lease_expires_at IS NOT NULL THEN
            RAISE EXCEPTION 'Facebook video jobs must be created in the unclaimed queued state.';
        END IF;
        NEW.updated_at := CURRENT_TIMESTAMP; RETURN NEW;
    END IF;
    IF TG_OP = 'DELETE' THEN RAISE EXCEPTION 'Facebook video job records cannot be deleted; preserve publish history.'; END IF;
    IF ROW(NEW.post_id,NEW.owner_user_id,NEW.facebook_page_id,NEW.media_asset_id,NEW.platform,NEW.media_type)
       IS DISTINCT FROM ROW(OLD.post_id,OLD.owner_user_id,OLD.facebook_page_id,OLD.media_asset_id,OLD.platform,OLD.media_type) THEN
        RAISE EXCEPTION 'Facebook video job owner, Page, post, and media binding is immutable.';
    END IF;
    IF OLD.external_request_started_at IS NOT NULL AND NEW.external_request_started_at IS DISTINCT FROM OLD.external_request_started_at THEN
        RAISE EXCEPTION 'Facebook video external-request start time is immutable once recorded.';
    END IF;
    IF OLD.meta_publish_verified_at IS NOT NULL AND NEW.meta_publish_verified_at IS DISTINCT FROM OLD.meta_publish_verified_at THEN
        RAISE EXCEPTION 'Verified Facebook publish outcome timestamps are immutable once recorded.';
    END IF;
    IF NEW.lease_generation < OLD.lease_generation OR NEW.lease_generation > OLD.lease_generation + 1 THEN
        RAISE EXCEPTION 'Facebook video worker lease generation must be monotonic and increment by one.';
    END IF;
    IF NEW.lease_generation = OLD.lease_generation + 1 AND (NEW.worker_lease_owner IS NULL OR NEW.worker_lease_expires_at IS NULL) THEN
        RAISE EXCEPTION 'A new Facebook video lease generation requires a live lease owner and expiry.';
    END IF;
    IF OLD.state = 'queued' AND NEW.state NOT IN ('queued','processing','failed','cancelled') THEN RAISE EXCEPTION 'Invalid Facebook video job state transition.'; END IF;
    IF OLD.state = 'processing' AND NEW.state NOT IN ('processing','published','failed','reconciliation_required') THEN RAISE EXCEPTION 'Invalid Facebook video job state transition.'; END IF;
    IF OLD.state IN ('published','failed','reconciliation_required','cancelled') AND NEW.state IS DISTINCT FROM OLD.state
       AND NOT (OLD.state = 'reconciliation_required' AND OLD.phase = 'submitting' AND NEW.state = 'published'
                AND NEW.phase = 'complete' AND pg_has_role(current_user, 'facebook_video_reconciler', 'member')) THEN
        RAISE EXCEPTION 'Terminal Facebook video job states cannot be reopened.';
    END IF;
    IF OLD.state IN ('published','failed','reconciliation_required','cancelled') AND NEW.phase IS DISTINCT FROM OLD.phase
       AND NOT (OLD.state = 'reconciliation_required' AND OLD.phase = 'submitting' AND NEW.state = 'published'
                AND NEW.phase = 'complete' AND pg_has_role(current_user, 'facebook_video_reconciler', 'member')) THEN
        RAISE EXCEPTION 'Terminal Facebook video job phases cannot be changed.';
    END IF;
    IF OLD.phase = 'preflight' AND NEW.phase NOT IN ('preflight','submitting') THEN RAISE EXCEPTION 'Invalid Facebook video job phase transition.'; END IF;
    IF OLD.phase = 'submitting' AND NEW.phase NOT IN ('submitting','processing','publishing','complete') THEN RAISE EXCEPTION 'Invalid Facebook video job phase transition.'; END IF;
    IF OLD.phase = 'processing' AND NEW.phase NOT IN ('processing','publishing','complete') THEN RAISE EXCEPTION 'Invalid Facebook video job phase transition.'; END IF;
    IF OLD.phase = 'publishing' AND NEW.phase NOT IN ('publishing','complete') THEN RAISE EXCEPTION 'Invalid Facebook video job phase transition.'; END IF;
    IF OLD.phase = 'complete' AND NEW.phase IS DISTINCT FROM OLD.phase THEN RAISE EXCEPTION 'A completed Facebook video job phase cannot regress.'; END IF;
    IF NEW.state = 'published' AND NOT EXISTS (SELECT 1 FROM public.posts WHERE id=NEW.post_id AND facebook_video_id IS NOT NULL) THEN RAISE EXCEPTION 'A Facebook video job cannot be published without a persisted video ID.'; END IF;
    IF NEW.state = 'published' AND NEW.meta_publish_verified_at IS NULL THEN RAISE EXCEPTION 'A Facebook video job cannot be published without a verified successful Meta outcome.'; END IF;
    NEW.updated_at := CURRENT_TIMESTAMP; RETURN NEW;
END $$;

CREATE OR REPLACE FUNCTION public.reconcile_facebook_video_publication(
    p_post_id integer, p_group_id uuid, p_video_id varchar, p_facebook_post_id varchar,
    p_permalink varchar, p_operator_label varchar, p_evidence_hash varchar
) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE p public.posts%ROWTYPE; g public.publishing_groups%ROWTYPE; d public.publishing_destinations%ROWTYPE; j public.facebook_video_jobs%ROWTYPE; now_at timestamptz := CURRENT_TIMESTAMP;
BEGIN
    IF NOT pg_has_role(current_user, 'facebook_video_reconciler', 'member') THEN RAISE EXCEPTION 'Operator reconciliation role required.'; END IF;
    IF p_video_id !~ '^[A-Za-z0-9_-]{1,255}$' OR p_facebook_post_id !~ '^[A-Za-z0-9_-]{1,255}$' OR p_permalink !~ '^https://[^?[:space:]]+$' OR p_operator_label IS NULL OR btrim(p_operator_label) = '' OR p_evidence_hash !~ '^[a-f0-9]{64}$' THEN RAISE EXCEPTION 'Invalid reconciliation evidence.'; END IF;
    SELECT * INTO p FROM public.posts WHERE id=p_post_id FOR UPDATE;
    SELECT * INTO g FROM public.publishing_groups WHERE id=p_group_id FOR UPDATE;
    SELECT * INTO d FROM public.publishing_destinations WHERE post_id=p_post_id AND group_id=p_group_id AND platform='facebook' FOR UPDATE;
    SELECT * INTO j FROM public.facebook_video_jobs WHERE post_id=p_post_id FOR UPDATE;
    IF p.id IS NULL OR g.id IS NULL OR d.id IS NULL OR j.post_id IS NULL OR p.owner_user_id <> j.owner_user_id OR d.owner_user_id <> p.owner_user_id OR p.facebook_page_id <> d.facebook_page_id OR d.media_type <> 'video' OR p.media_type <> 'video' OR p.platform <> 'facebook' THEN RAISE EXCEPTION 'Reconciliation binding mismatch.'; END IF;
    IF j.state = 'published' AND p.facebook_video_id=p_video_id AND p.facebook_post_id=p_facebook_post_id THEN RETURN true; END IF;
    IF j.state <> 'reconciliation_required' OR j.phase <> 'submitting' OR j.external_request_started_at IS NULL OR d.status <> 'reconciliation_required' THEN RAISE EXCEPTION 'Job is not an uncertain reconciliation outcome.'; END IF;
    IF j.worker_lease_owner IS NOT NULL OR j.worker_lease_expires_at IS NOT NULL OR d.lease_owner IS NOT NULL OR d.lease_expires_at IS NOT NULL THEN RAISE EXCEPTION 'Active lease prevents reconciliation.'; END IF;
    IF p.facebook_video_id IS NOT NULL AND p.facebook_video_id <> p_video_id THEN RAISE EXCEPTION 'Conflicting Facebook video ID.'; END IF;
    IF p.facebook_post_id IS NOT NULL AND p.facebook_post_id <> p_facebook_post_id THEN RAISE EXCEPTION 'Conflicting Facebook post ID.'; END IF;
    UPDATE public.posts SET facebook_video_id=p_video_id, facebook_post_id=p_facebook_post_id, facebook_permalink=p_permalink, status='published', facebook_status='published', published_at=COALESCE(published_at,now_at) WHERE id=p_post_id;
    UPDATE public.facebook_video_jobs SET state='published',phase='complete',completed_at=now_at,meta_publish_verified_at=now_at,error_code=NULL,error_message=NULL WHERE post_id=p_post_id;
    UPDATE public.publishing_destinations SET status='published',error_code=NULL,completed_at=now_at WHERE id=d.id;
    IF NOT EXISTS (SELECT 1 FROM public.publishing_destinations WHERE group_id=p_group_id AND status NOT IN ('published','failed','cancelled')) THEN UPDATE public.publishing_groups SET completed_at=COALESCE(completed_at,now_at) WHERE id=p_group_id; END IF;
    INSERT INTO public.facebook_video_reconciliation_audit(post_id,publishing_group_id,facebook_video_id,facebook_post_id,permalink,operator_label,database_operator,evidence_hash) VALUES (p_post_id,p_group_id,p_video_id,p_facebook_post_id,p_permalink,btrim(p_operator_label),session_user,p_evidence_hash);
    RETURN true;
END $$;

ALTER FUNCTION public.reconcile_facebook_video_publication(integer,uuid,varchar,varchar,varchar,varchar,varchar) OWNER TO facebook_video_reconciler;
REVOKE ALL ON FUNCTION public.reconcile_facebook_video_publication(integer,uuid,varchar,varchar,varchar,varchar,varchar) FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO facebook_video_reconciler;
GRANT SELECT, UPDATE ON public.posts, public.facebook_video_jobs, public.publishing_destinations, public.publishing_groups TO facebook_video_reconciler;
GRANT INSERT, SELECT ON public.facebook_video_reconciliation_audit TO facebook_video_reconciler;
COMMIT;
