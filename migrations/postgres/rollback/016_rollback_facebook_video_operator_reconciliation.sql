-- Rollback for migration 016 only. Review and execute manually.
-- Preserves facebook_video_reconciliation_audit evidence.
-- Requires an administrator; never use DROP CASCADE or DROP OWNED.

BEGIN;

REVOKE ALL ON FUNCTION public.reconcile_facebook_video_publication(
    integer, uuid, varchar, varchar, varchar, varchar, varchar
) FROM PUBLIC;

REVOKE ALL ON FUNCTION public.reconcile_facebook_video_publication(
    integer, uuid, varchar, varchar, varchar, varchar, varchar
) FROM facebook_video_reconciler;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'reconciliation_operator') THEN
        EXECUTE 'REVOKE EXECUTE ON FUNCTION public.reconcile_facebook_video_publication(integer,uuid,varchar,varchar,varchar,varchar,varchar) FROM reconciliation_operator';
    END IF;
END $$;

DROP FUNCTION IF EXISTS public.reconcile_facebook_video_publication(
    integer, uuid, varchar, varchar, varchar, varchar, varchar
);

-- Restore the exact pre-016 trigger function from migration 009.
CREATE OR REPLACE FUNCTION public.guard_facebook_video_job_update()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.state <> 'queued'
           OR NEW.phase <> 'preflight'
           OR NEW.external_request_started_at IS NOT NULL
           OR NEW.lease_generation <> 0
           OR NEW.worker_lease_owner IS NOT NULL
           OR NEW.worker_lease_expires_at IS NOT NULL
        THEN
            RAISE EXCEPTION
                'Facebook video jobs must be created in the unclaimed queued state.';
        END IF;
        NEW.updated_at := CURRENT_TIMESTAMP;
        RETURN NEW;
    END IF;

    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION
            'Facebook video job records cannot be deleted; preserve publish history.';
    END IF;

    IF ROW(NEW.post_id, NEW.owner_user_id, NEW.facebook_page_id, NEW.media_asset_id, NEW.platform, NEW.media_type)
       IS DISTINCT FROM ROW(OLD.post_id, OLD.owner_user_id, OLD.facebook_page_id, OLD.media_asset_id, OLD.platform, OLD.media_type) THEN
        RAISE EXCEPTION 'Facebook video job owner, Page, post, and media binding is immutable.';
    END IF;

    IF OLD.external_request_started_at IS NOT NULL
       AND NEW.external_request_started_at IS DISTINCT FROM OLD.external_request_started_at THEN
        RAISE EXCEPTION 'Facebook video external-request start time is immutable once recorded.';
    END IF;

    IF OLD.meta_publish_verified_at IS NOT NULL
       AND NEW.meta_publish_verified_at IS DISTINCT FROM OLD.meta_publish_verified_at THEN
        RAISE EXCEPTION 'Verified Facebook publish outcome timestamps are immutable once recorded.';
    END IF;

    IF NEW.lease_generation < OLD.lease_generation
       OR NEW.lease_generation > OLD.lease_generation + 1 THEN
        RAISE EXCEPTION 'Facebook video worker lease generation must be monotonic and increment by one.';
    END IF;

    IF NEW.lease_generation = OLD.lease_generation + 1
       AND (NEW.worker_lease_owner IS NULL OR NEW.worker_lease_expires_at IS NULL) THEN
        RAISE EXCEPTION 'A new Facebook video lease generation requires a live lease owner and expiry.';
    END IF;

    IF OLD.state = 'queued'
       AND NEW.state NOT IN ('queued', 'processing', 'failed', 'cancelled') THEN
        RAISE EXCEPTION 'Invalid Facebook video job state transition.';
    ELSIF OLD.state = 'processing'
       AND NEW.state NOT IN ('processing', 'published', 'failed', 'reconciliation_required') THEN
        RAISE EXCEPTION 'Invalid Facebook video job state transition.';
    ELSIF OLD.state IN ('published', 'failed', 'reconciliation_required', 'cancelled')
       AND NEW.state IS DISTINCT FROM OLD.state THEN
        RAISE EXCEPTION 'Terminal Facebook video job states cannot be reopened.';
    END IF;

    IF OLD.state IN ('published', 'failed', 'reconciliation_required', 'cancelled')
       AND NEW.phase IS DISTINCT FROM OLD.phase THEN
        RAISE EXCEPTION 'Terminal Facebook video job phases cannot be changed.';
    END IF;

    IF OLD.phase = 'preflight' AND NEW.phase NOT IN ('preflight', 'submitting') THEN
        RAISE EXCEPTION 'Invalid Facebook video job phase transition.';
    ELSIF OLD.phase = 'submitting'
       AND NEW.phase NOT IN ('submitting', 'processing', 'publishing', 'complete') THEN
        RAISE EXCEPTION 'Invalid Facebook video job phase transition.';
    ELSIF OLD.phase = 'processing'
       AND NEW.phase NOT IN ('processing', 'publishing', 'complete') THEN
        RAISE EXCEPTION 'Invalid Facebook video job phase transition.';
    ELSIF OLD.phase = 'publishing' AND NEW.phase NOT IN ('publishing', 'complete') THEN
        RAISE EXCEPTION 'Invalid Facebook video job phase transition.';
    ELSIF OLD.phase = 'complete' AND NEW.phase IS DISTINCT FROM OLD.phase THEN
        RAISE EXCEPTION 'A completed Facebook video job phase cannot regress.';
    END IF;

    IF NEW.state = 'published'
       AND NOT EXISTS (SELECT 1 FROM public.posts WHERE id = NEW.post_id AND facebook_video_id IS NOT NULL) THEN
        RAISE EXCEPTION 'A Facebook video job cannot be published without a persisted video ID.';
    END IF;

    IF NEW.state = 'published' AND NEW.meta_publish_verified_at IS NULL THEN
        RAISE EXCEPTION 'A Facebook video job cannot be published without a verified successful Meta outcome.';
    END IF;

    NEW.updated_at := CURRENT_TIMESTAMP;
    RETURN NEW;
END;
$$;

ALTER FUNCTION public.guard_facebook_video_job_update() OWNER TO postgres;

-- The audit table is intentionally preserved.
-- Do not drop public.facebook_video_reconciliation_audit.

ALTER TABLE IF EXISTS public.facebook_video_reconciliation_audit OWNER TO postgres;

REVOKE ALL ON public.facebook_video_reconciliation_audit FROM facebook_video_reconciler;
REVOKE ALL ON public.posts, public.facebook_video_jobs,
    public.publishing_destinations, public.publishing_groups
    FROM facebook_video_reconciler;

REVOKE ALL PRIVILEGES ON SCHEMA public FROM facebook_video_reconciler;

DO $$
DECLARE
    role_oid oid;
BEGIN
    SELECT oid INTO role_oid FROM pg_roles WHERE rolname = 'facebook_video_reconciler';
    IF role_oid IS NULL THEN
        RETURN;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_auth_members WHERE roleid = role_oid)
       OR EXISTS (SELECT 1 FROM pg_auth_members WHERE member = role_oid)
       OR EXISTS (SELECT 1 FROM pg_class WHERE relowner = role_oid)
       OR EXISTS (SELECT 1 FROM pg_proc WHERE proowner = role_oid)
       OR EXISTS (SELECT 1 FROM pg_namespace WHERE nspowner = role_oid)
       OR EXISTS (
            SELECT 1
            FROM pg_shdepend
            WHERE refclassid = 'pg_authid'::regclass
              AND refobjid = role_oid
              AND deptype IN ('a', 'o')
       )
    THEN
        RAISE EXCEPTION 'facebook_video_reconciler still has cluster-wide dependencies; role was not removed.';
    END IF;
    EXECUTE 'DROP ROLE facebook_video_reconciler';
END $$;

COMMIT;
