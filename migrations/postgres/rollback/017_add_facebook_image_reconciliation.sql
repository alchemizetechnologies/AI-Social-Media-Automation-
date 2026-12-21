BEGIN;
DROP TRIGGER IF EXISTS guard_facebook_image_reconciliation ON public.posts;
DROP FUNCTION IF EXISTS public.guard_facebook_image_reconciliation();
DROP TRIGGER IF EXISTS guard_facebook_image_destination_reconciliation ON public.publishing_destinations;
DROP FUNCTION IF EXISTS public.guard_facebook_image_destination_reconciliation();
REVOKE ALL ON FUNCTION public.reconcile_facebook_image_publication(integer,uuid,uuid,varchar,varchar,varchar,text,timestamptz,varchar,varchar,varchar) FROM PUBLIC;
REVOKE SELECT (owner_user_id, publishing_group_id, instagram_account_id, facebook_page_id, media_asset_id, media_type, status)
    ON public.instagram_auto_sync_items FROM facebook_image_reconciler;
REVOKE UPDATE (status, reason)
    ON public.instagram_auto_sync_items FROM facebook_image_reconciler;
DROP FUNCTION IF EXISTS public.reconcile_facebook_image_publication(integer,uuid,uuid,varchar,varchar,varchar,text,timestamptz,varchar,varchar,varchar);
-- Preserve the audit table and evidence on rollback. The function and guards
-- are removed, but the audit history remains available for investigation.
COMMIT;
