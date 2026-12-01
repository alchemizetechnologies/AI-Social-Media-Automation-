BEGIN;

DO $$
BEGIN
    IF to_regclass('public.users') IS NULL THEN
        RAISE EXCEPTION 'Expected PostgreSQL table public.users from migration 005.';
    END IF;
    IF to_regclass('public.posts') IS NULL THEN
        RAISE EXCEPTION 'Expected PostgreSQL table public.posts to exist.';
    END IF;
    IF to_regclass('public.facebook_page_credentials') IS NULL THEN
        RAISE EXCEPTION
            'Expected PostgreSQL table public.facebook_page_credentials from migration 007.';
    END IF;

    IF NOT EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'posts'
          AND column_name = 'owner_user_id'
    ) OR NOT EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'posts'
          AND column_name = 'facebook_page_id'
    ) OR NOT EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'posts'
          AND column_name = 'platform'
    ) OR NOT EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'posts'
          AND column_name = 'media_type'
    ) THEN
        RAISE EXCEPTION
            'Expected posts ownership, Page target, platform, and media columns from migrations 003, 005, and 008.';
    END IF;

    IF NOT EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'users'
          AND column_name = 'id'
          AND data_type = 'character varying'
          AND character_maximum_length = 36
    ) OR NOT EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'facebook_page_credentials'
          AND column_name = 'internal_user_id'
          AND data_type = 'character varying'
          AND character_maximum_length = 36
    ) OR NOT EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'facebook_page_credentials'
          AND column_name = 'page_id'
          AND data_type = 'character varying'
          AND character_maximum_length = 255
    ) OR NOT EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'posts'
          AND column_name = 'id'
          AND data_type = 'integer'
    ) OR NOT EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'posts'
          AND column_name = 'owner_user_id'
          AND data_type = 'character varying'
          AND character_maximum_length = 36
    ) OR NOT EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'posts'
          AND column_name = 'facebook_page_id'
          AND data_type = 'character varying'
          AND character_maximum_length = 255
    ) OR NOT EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'posts'
          AND column_name = 'platform'
          AND data_type = 'character varying'
          AND character_maximum_length = 50
    ) OR NOT EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'posts'
          AND column_name = 'media_type'
          AND data_type = 'character varying'
          AND character_maximum_length = 16
    ) THEN
        RAISE EXCEPTION
            'Existing posts column types differ from the model and migrations 003, 005, and 008.';
    END IF;

    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint AS page_unique
        WHERE page_unique.conrelid =
                  'public.facebook_page_credentials'::regclass
          AND conname = 'uq_facebook_page_credentials_user_page'
          AND page_unique.contype = 'u'
          AND page_unique.convalidated
          AND NOT page_unique.condeferrable
          AND page_unique.conkey = ARRAY[
              (
                  SELECT attnum
                  FROM pg_attribute
                  WHERE attrelid = 'public.facebook_page_credentials'::regclass
                    AND attname = 'internal_user_id'
                    AND NOT attisdropped
              ),
              (
                  SELECT attnum
                  FROM pg_attribute
                  WHERE attrelid = 'public.facebook_page_credentials'::regclass
                    AND attname = 'page_id'
                    AND NOT attisdropped
              )
          ]::smallint[]
    ) THEN
        RAISE EXCEPTION
            'Expected a validated, non-deferrable owner/Page unique constraint from migrations 007 and 008.';
    END IF;

    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint AS page_fk
        WHERE page_fk.conrelid = 'public.posts'::regclass
          AND conname = 'fk_posts_owner_facebook_page'
          AND page_fk.contype = 'f'
          AND page_fk.convalidated
          AND NOT page_fk.condeferrable
          AND page_fk.confrelid =
                  'public.facebook_page_credentials'::regclass
          AND page_fk.conkey = ARRAY[
              (
                  SELECT attnum
                  FROM pg_attribute
                  WHERE attrelid = 'public.posts'::regclass
                    AND attname = 'owner_user_id'
                    AND NOT attisdropped
              ),
              (
                  SELECT attnum
                  FROM pg_attribute
                  WHERE attrelid = 'public.posts'::regclass
                    AND attname = 'facebook_page_id'
                    AND NOT attisdropped
              )
          ]::smallint[]
          AND page_fk.confkey = ARRAY[
              (
                  SELECT attnum
                  FROM pg_attribute
                  WHERE attrelid =
                            'public.facebook_page_credentials'::regclass
                    AND attname = 'internal_user_id'
                    AND NOT attisdropped
              ),
              (
                  SELECT attnum
                  FROM pg_attribute
                  WHERE attrelid =
                            'public.facebook_page_credentials'::regclass
                    AND attname = 'page_id'
                    AND NOT attisdropped
              )
          ]::smallint[]
          AND page_fk.confdeltype = 'r'
    ) THEN
        RAISE EXCEPTION
            'Expected a validated owner-scoped Page foreign key with ON DELETE RESTRICT from migration 008.';
    END IF;

    IF NOT EXISTS (
        SELECT 1
        FROM pg_index AS index_info
        JOIN pg_class AS index_class
          ON index_class.oid = index_info.indexrelid
        JOIN pg_am AS access_method
          ON access_method.oid = index_class.relam
        JOIN pg_attribute AS post_id_attribute
          ON post_id_attribute.attrelid = index_info.indrelid
         AND post_id_attribute.attname = 'facebook_post_id'
         AND NOT post_id_attribute.attisdropped
        WHERE index_info.indrelid = 'public.posts'::regclass
          AND index_class.relname = 'uq_posts_facebook_post_id'
          AND access_method.amname = 'btree'
          AND index_info.indisunique
          AND index_info.indisvalid
          AND index_info.indisready
          AND index_info.indislive
          AND index_info.indpred IS NOT NULL
          AND index_info.indnatts = 1
          AND index_info.indnkeyatts = 1
          AND index_info.indkey[0] = post_id_attribute.attnum
          AND btrim(
              lower(
                  regexp_replace(
                      pg_get_expr(index_info.indpred, index_info.indrelid),
                      '\s+',
                      '',
                      'g'
                  )
              ),
              '()'
          ) = 'facebook_post_idisnotnull'
    ) THEN
        RAISE EXCEPTION
            'Expected a valid, ready, live, single-column btree partial unique index on posts.facebook_post_id from migration 002.';
    END IF;

    IF to_regclass('public.media_assets') IS NOT NULL
       OR to_regclass('public.facebook_video_jobs') IS NOT NULL
       OR to_regprocedure('public.guard_media_asset_identity_update()') IS NOT NULL
       OR to_regprocedure('public.guard_facebook_video_job_update()') IS NOT NULL
       OR to_regprocedure('public.guard_post_facebook_video_id_update()') IS NOT NULL
    THEN
        RAISE EXCEPTION
            'Migration 009 target objects already exist; inspect schema drift before proceeding.';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'posts'
          AND column_name IN ('facebook_video_id', 'media_asset_id')
    ) THEN
        RAISE EXCEPTION
            'Migration 009 post columns already exist; inspect schema drift before proceeding.';
    END IF;
END;
$$;

CREATE TABLE public.media_assets (
    id UUID PRIMARY KEY,
    owner_user_id VARCHAR(36) NOT NULL,
    storage_key VARCHAR(255) NOT NULL,
    media_type VARCHAR(16) NOT NULL,
    mime_type VARCHAR(127) NOT NULL,
    file_size BIGINT NOT NULL,
    sha256_hex VARCHAR(64) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT fk_media_assets_owner
        FOREIGN KEY (owner_user_id)
        REFERENCES public.users (id)
        ON DELETE RESTRICT,
    CONSTRAINT uq_media_assets_storage_key
        UNIQUE (storage_key),
    CONSTRAINT uq_media_assets_id_owner_type
        UNIQUE (id, owner_user_id, media_type),
    CONSTRAINT ck_media_assets_storage_key_nonempty
        CHECK (length(storage_key) > 0),
    CONSTRAINT ck_media_assets_media_type
        CHECK (media_type IN ('image', 'video', 'reel')),
    CONSTRAINT ck_media_assets_mime_matches_type
        CHECK (
            (media_type = 'image' AND mime_type IN ('image/jpeg', 'image/png'))
            OR
            (media_type IN ('video', 'reel') AND mime_type = 'video/mp4')
        ),
    CONSTRAINT ck_media_assets_file_size_positive
        CHECK (file_size > 0),
    CONSTRAINT ck_media_assets_sha256_hex
        CHECK (sha256_hex ~ '^[0-9a-f]{64}$')
);

CREATE INDEX ix_media_assets_owner_created_at
    ON public.media_assets (owner_user_id, created_at);

CREATE FUNCTION public.guard_media_asset_identity_update()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF ROW(
        NEW.id,
        NEW.owner_user_id,
        NEW.storage_key,
        NEW.media_type,
        NEW.mime_type,
        NEW.file_size,
        NEW.sha256_hex,
        NEW.created_at
    ) IS DISTINCT FROM ROW(
        OLD.id,
        OLD.owner_user_id,
        OLD.storage_key,
        OLD.media_type,
        OLD.mime_type,
        OLD.file_size,
        OLD.sha256_hex,
        OLD.created_at
    ) THEN
        RAISE EXCEPTION
            'Media asset identity, ownership, and content metadata are immutable.';
    END IF;

    RETURN NEW;
END;
$$;

CREATE TRIGGER trg_media_assets_guard_identity_update
    BEFORE UPDATE ON public.media_assets
    FOR EACH ROW
    EXECUTE FUNCTION public.guard_media_asset_identity_update();

ALTER TABLE public.posts
    ADD COLUMN facebook_video_id VARCHAR(255) NULL,
    ADD COLUMN media_asset_id UUID NULL,
    ADD CONSTRAINT ck_posts_media_asset_requires_owner
        CHECK (media_asset_id IS NULL OR owner_user_id IS NOT NULL),
    ADD CONSTRAINT fk_posts_owner_media_asset_type
        FOREIGN KEY (media_asset_id, owner_user_id, media_type)
        REFERENCES public.media_assets (id, owner_user_id, media_type)
        ON UPDATE RESTRICT
        ON DELETE RESTRICT,
    ADD CONSTRAINT uq_posts_facebook_video_job_binding
        UNIQUE (
            id,
            owner_user_id,
            facebook_page_id,
            media_asset_id,
            platform,
            media_type
        );

CREATE UNIQUE INDEX uq_posts_facebook_video_id
    ON public.posts (facebook_video_id)
    WHERE facebook_video_id IS NOT NULL;

CREATE INDEX ix_posts_owner_media_asset_id
    ON public.posts (owner_user_id, media_asset_id);

CREATE TABLE public.facebook_video_jobs (
    post_id INTEGER PRIMARY KEY,
    owner_user_id VARCHAR(36) NOT NULL,
    facebook_page_id VARCHAR(255) NOT NULL,
    media_asset_id UUID NOT NULL,
    platform VARCHAR(50) NOT NULL DEFAULT 'facebook',
    media_type VARCHAR(16) NOT NULL DEFAULT 'video',

    state VARCHAR(32) NOT NULL DEFAULT 'queued',
    phase VARCHAR(24) NOT NULL DEFAULT 'preflight',

    worker_lease_owner VARCHAR(128) NULL,
    worker_lease_expires_at TIMESTAMPTZ NULL,
    lease_generation BIGINT NOT NULL DEFAULT 0,
    claim_count INTEGER NOT NULL DEFAULT 0,

    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    external_request_started_at TIMESTAMPTZ NULL,
    last_polled_at TIMESTAMPTZ NULL,
    next_poll_at TIMESTAMPTZ NULL,
    completed_at TIMESTAMPTZ NULL,

    error_code VARCHAR(64) NULL,
    error_message VARCHAR(500) NULL,
    meta_publish_verified_at TIMESTAMPTZ NULL,

    CONSTRAINT fk_facebook_video_jobs_post_binding
        FOREIGN KEY (
            post_id,
            owner_user_id,
            facebook_page_id,
            media_asset_id,
            platform,
            media_type
        )
        REFERENCES public.posts (
            id,
            owner_user_id,
            facebook_page_id,
            media_asset_id,
            platform,
            media_type
        )
        ON UPDATE RESTRICT
        ON DELETE RESTRICT,
    CONSTRAINT ck_facebook_video_jobs_platform
        CHECK (platform = 'facebook'),
    CONSTRAINT ck_facebook_video_jobs_media_type
        CHECK (media_type = 'video'),
    CONSTRAINT ck_facebook_video_jobs_state
        CHECK (
            state IN (
                'queued',
                'processing',
                'published',
                'failed',
                'reconciliation_required',
                'cancelled'
            )
        ),
    CONSTRAINT ck_facebook_video_jobs_phase
        CHECK (
            phase IN (
                'preflight',
                'submitting',
                'processing',
                'publishing',
                'complete'
            )
        ),
    CONSTRAINT ck_facebook_video_jobs_lease_pair
        CHECK (
            (worker_lease_owner IS NULL AND worker_lease_expires_at IS NULL)
            OR
            (worker_lease_owner IS NOT NULL AND worker_lease_expires_at IS NOT NULL)
        ),
    CONSTRAINT ck_facebook_video_jobs_counters
        CHECK (lease_generation >= 0 AND claim_count >= 0),
    CONSTRAINT ck_facebook_video_jobs_published_complete
        CHECK (
            state <> 'published'
            OR (
                phase = 'complete'
                AND completed_at IS NOT NULL
                AND meta_publish_verified_at IS NOT NULL
            )
        ),
    CONSTRAINT ck_facebook_video_jobs_verified_published
        CHECK (
            meta_publish_verified_at IS NULL
            OR state = 'published'
        ),
    CONSTRAINT ck_facebook_video_jobs_complete_state
        CHECK (phase <> 'complete' OR state = 'published'),
    CONSTRAINT ck_facebook_video_jobs_reconciliation_started
        CHECK (
            state <> 'reconciliation_required'
            OR external_request_started_at IS NOT NULL
        ),
    CONSTRAINT ck_facebook_video_jobs_processing_started
        CHECK (
            state <> 'processing'
            OR (external_request_started_at IS NOT NULL AND phase <> 'preflight')
        ),
    CONSTRAINT ck_facebook_video_jobs_queued_preflight
        CHECK (
            state <> 'queued'
            OR (phase = 'preflight' AND external_request_started_at IS NULL)
        ),
    CONSTRAINT ck_facebook_video_jobs_submitting_started
        CHECK (
            phase <> 'submitting'
            OR external_request_started_at IS NOT NULL
        ),
    CONSTRAINT ck_facebook_video_jobs_cancelled_before_submit
        CHECK (
            state <> 'cancelled'
            OR external_request_started_at IS NULL
        )
);

CREATE INDEX ix_facebook_video_jobs_due
    ON public.facebook_video_jobs (state, next_poll_at, worker_lease_expires_at)
    WHERE state IN ('queued', 'processing');

CREATE INDEX ix_facebook_video_jobs_owner_state
    ON public.facebook_video_jobs (owner_user_id, state, created_at);

CREATE FUNCTION public.guard_facebook_video_job_update()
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

    IF ROW(
        NEW.post_id,
        NEW.owner_user_id,
        NEW.facebook_page_id,
        NEW.media_asset_id,
        NEW.platform,
        NEW.media_type
    ) IS DISTINCT FROM ROW(
        OLD.post_id,
        OLD.owner_user_id,
        OLD.facebook_page_id,
        OLD.media_asset_id,
        OLD.platform,
        OLD.media_type
    ) THEN
        RAISE EXCEPTION
            'Facebook video job owner, Page, post, and media binding is immutable.';
    END IF;

    IF OLD.external_request_started_at IS NOT NULL
       AND NEW.external_request_started_at
           IS DISTINCT FROM OLD.external_request_started_at
    THEN
        RAISE EXCEPTION
            'Facebook video external-request start time is immutable once recorded.';
    END IF;

    IF OLD.meta_publish_verified_at IS NOT NULL
       AND NEW.meta_publish_verified_at
           IS DISTINCT FROM OLD.meta_publish_verified_at
    THEN
        RAISE EXCEPTION
            'Verified Facebook publish outcome timestamps are immutable once recorded.';
    END IF;

    IF NEW.lease_generation < OLD.lease_generation
       OR NEW.lease_generation > OLD.lease_generation + 1
    THEN
        RAISE EXCEPTION
            'Facebook video worker lease generation must be monotonic and increment by one.';
    END IF;

    IF NEW.lease_generation = OLD.lease_generation + 1
       AND (
           NEW.worker_lease_owner IS NULL
           OR NEW.worker_lease_expires_at IS NULL
       )
    THEN
        RAISE EXCEPTION
            'A new Facebook video lease generation requires a live lease owner and expiry.';
    END IF;

    IF OLD.state = 'queued'
       AND NEW.state NOT IN ('queued', 'processing', 'failed', 'cancelled')
    THEN
        RAISE EXCEPTION 'Invalid Facebook video job state transition.';
    ELSIF OLD.state = 'processing'
       AND NEW.state NOT IN (
           'processing',
           'published',
           'failed',
           'reconciliation_required'
       )
    THEN
        RAISE EXCEPTION 'Invalid Facebook video job state transition.';
    ELSIF OLD.state IN (
        'published',
        'failed',
        'reconciliation_required',
        'cancelled'
    ) AND NEW.state IS DISTINCT FROM OLD.state
    THEN
        RAISE EXCEPTION 'Terminal Facebook video job states cannot be reopened.';
    END IF;

    IF OLD.state IN (
        'published',
        'failed',
        'reconciliation_required',
        'cancelled'
    ) AND NEW.phase IS DISTINCT FROM OLD.phase
    THEN
        RAISE EXCEPTION 'Terminal Facebook video job phases cannot be changed.';
    END IF;

    IF OLD.phase = 'preflight'
       AND NEW.phase NOT IN ('preflight', 'submitting')
    THEN
        RAISE EXCEPTION 'Invalid Facebook video job phase transition.';
    ELSIF OLD.phase = 'submitting'
       AND NEW.phase NOT IN ('submitting', 'processing', 'publishing', 'complete')
    THEN
        RAISE EXCEPTION 'Invalid Facebook video job phase transition.';
    ELSIF OLD.phase = 'processing'
       AND NEW.phase NOT IN ('processing', 'publishing', 'complete')
    THEN
        RAISE EXCEPTION 'Invalid Facebook video job phase transition.';
    ELSIF OLD.phase = 'publishing'
       AND NEW.phase NOT IN ('publishing', 'complete')
    THEN
        RAISE EXCEPTION 'Invalid Facebook video job phase transition.';
    ELSIF OLD.phase = 'complete'
       AND NEW.phase IS DISTINCT FROM OLD.phase
    THEN
        RAISE EXCEPTION 'A completed Facebook video job phase cannot regress.';
    END IF;

    IF NEW.state = 'published'
       AND NOT EXISTS (
           SELECT 1
           FROM public.posts
           WHERE id = NEW.post_id
             AND facebook_video_id IS NOT NULL
       )
    THEN
        RAISE EXCEPTION
            'A Facebook video job cannot be published without a persisted video ID.';
    END IF;

    IF NEW.state = 'published'
       AND NEW.meta_publish_verified_at IS NULL
    THEN
        RAISE EXCEPTION
            'A Facebook video job cannot be published without a verified successful Meta outcome.';
    END IF;

    NEW.updated_at := CURRENT_TIMESTAMP;
    RETURN NEW;
END;
$$;

CREATE TRIGGER trg_facebook_video_jobs_guard_update
    BEFORE INSERT OR UPDATE OR DELETE ON public.facebook_video_jobs
    FOR EACH ROW
    EXECUTE FUNCTION public.guard_facebook_video_job_update();

CREATE FUNCTION public.guard_post_facebook_video_id_update()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.facebook_video_id IS NOT NULL THEN
            RAISE EXCEPTION
                'A Facebook video ID may only be set after a durable publish request starts.';
        END IF;
        RETURN NEW;
    END IF;

    IF OLD.facebook_video_id IS NOT NULL
       AND NEW.facebook_video_id IS DISTINCT FROM OLD.facebook_video_id
    THEN
        RAISE EXCEPTION 'A persisted Facebook video ID cannot be changed or cleared.';
    END IF;

    IF OLD.facebook_video_id IS NULL
       AND NEW.facebook_video_id IS NOT NULL
       AND NOT EXISTS (
           SELECT 1
           FROM public.facebook_video_jobs
           WHERE post_id = NEW.id
             AND external_request_started_at IS NOT NULL
       )
    THEN
        RAISE EXCEPTION
            'A Facebook video ID requires a started durable publish job.';
    END IF;

    RETURN NEW;
END;
$$;

CREATE TRIGGER trg_posts_guard_facebook_video_id_update
    BEFORE INSERT OR UPDATE ON public.posts
    FOR EACH ROW
    EXECUTE FUNCTION public.guard_post_facebook_video_id_update();

COMMIT;
