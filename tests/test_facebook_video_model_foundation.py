import ipaddress
import os
import re
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from sqlalchemy import create_engine, event, inspect, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.engine import make_url

from database import Base
from models import (
    FacebookPageCredential,
    FacebookVideoJob,
    MediaAsset,
    Post,
    User,
)


MIGRATION_PATH = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "postgres"
    / "009_add_facebook_video_jobs_and_media_assets.sql"
)
APPROVED_POSTGRES_TEST_DATABASE_NAME = "facebook_video_trigger_test"


def _validate_postgres_test_database_url(database_url):
    parsed_url = make_url(database_url)
    if parsed_url.drivername != "postgresql+psycopg":
        raise RuntimeError(
            "The trigger test requires the postgresql+psycopg driver."
        )
    if parsed_url.database != APPROVED_POSTGRES_TEST_DATABASE_NAME:
        raise RuntimeError(
            "The trigger test requires the exact approved disposable database name."
        )
    try:
        loopback_host = ipaddress.ip_address(parsed_url.host or "").is_loopback
    except ValueError:
        loopback_host = False
    if not loopback_host:
        raise RuntimeError(
            "The trigger test database must use a loopback IP address."
        )
    return parsed_url


class FacebookVideoModelFoundationTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")

        @event.listens_for(self.engine, "connect")
        def enable_foreign_keys(connection, _record):
            cursor = connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        Base.metadata.create_all(self.engine)
        self.session = sessionmaker(bind=self.engine)()

    def tearDown(self):
        self.session.close()
        self.engine.dispose()

    def create_owner(self, page_id="page-1"):
        owner_id = str(uuid4())
        self.session.add(User(id=owner_id))
        self.session.flush()
        self.session.add(
            FacebookPageCredential(
                internal_user_id=owner_id,
                page_id=page_id,
                encrypted_access_token=b"test-ciphertext",
                encryption_key_version=1,
                is_active=True,
            )
        )
        self.session.flush()
        return owner_id

    def create_asset(
        self,
        owner_id,
        *,
        media_type="video",
        mime_type="video/mp4",
        storage_key=None,
        sha256_hex="a" * 64,
    ):
        asset = MediaAsset(
            owner_user_id=owner_id,
            storage_key=storage_key or "{}.mp4".format(uuid4().hex),
            media_type=media_type,
            mime_type=mime_type,
            file_size=4096,
            sha256_hex=sha256_hex,
        )
        self.session.add(asset)
        self.session.flush()
        return asset

    def create_post(
        self,
        owner_id,
        asset,
        *,
        page_id="page-1",
        media_type="video",
        platform="facebook",
        facebook_video_id=None,
    ):
        post = Post(
            owner_user_id=owner_id,
            facebook_page_id=page_id,
            media_asset_id=asset.id if asset is not None else None,
            media_type=media_type,
            platform=platform,
            status="pending",
            facebook_status="pending",
            facebook_video_id=facebook_video_id,
        )
        self.session.add(post)
        self.session.flush()
        return post

    def create_job(self, post, **overrides):
        values = {
            "post_id": post.id,
            "owner_user_id": post.owner_user_id,
            "facebook_page_id": post.facebook_page_id,
            "media_asset_id": post.media_asset_id,
            "platform": post.platform,
            "media_type": post.media_type,
        }
        values.update(overrides)
        job = FacebookVideoJob(**values)
        self.session.add(job)
        return job

    def test_media_asset_is_owner_scoped(self):
        owner_a = self.create_owner("page-a")
        owner_b = self.create_owner("page-b")
        asset = self.create_asset(owner_a)
        owned_post = self.create_post(owner_a, asset, page_id="page-a")
        self.session.commit()
        self.assertEqual(owned_post.media_asset_id, asset.id)

        foreign_post = Post(
            owner_user_id=owner_b,
            facebook_page_id="page-b",
            media_asset_id=asset.id,
            media_type="video",
            platform="facebook",
            status="pending",
        )
        self.session.add(foreign_post)
        with self.assertRaises(IntegrityError):
            self.session.commit()
        self.session.rollback()

    def test_media_asset_type_must_match_post_media_type(self):
        owner_id = self.create_owner()
        video_asset = self.create_asset(owner_id)
        self.session.add(
            Post(
                owner_user_id=owner_id,
                facebook_page_id="page-1",
                media_asset_id=video_asset.id,
                media_type="image",
                platform="facebook",
                status="pending",
            )
        )
        with self.assertRaises(IntegrityError):
            self.session.commit()
        self.session.rollback()

    def test_invalid_sha256_hex_is_rejected_by_model_validation(self):
        owner_id = self.create_owner()
        with self.assertRaisesRegex(ValueError, "lowercase 64-character"):
            self.create_asset(owner_id, sha256_hex="g" * 64)

    def test_duplicate_facebook_video_ids_are_rejected(self):
        owner_id = self.create_owner()
        asset = self.create_asset(owner_id)
        self.create_post(owner_id, asset, facebook_video_id="video-id-1")
        self.session.commit()

        with self.assertRaises(IntegrityError):
            self.create_post(owner_id, asset, facebook_video_id="video-id-1")
        self.session.rollback()

    def test_only_one_job_can_be_associated_with_a_post(self):
        owner_id = self.create_owner()
        asset = self.create_asset(owner_id)
        post = self.create_post(owner_id, asset)
        self.create_job(post)
        self.session.commit()

        self.create_job(post)
        with self.assertRaises(IntegrityError):
            self.session.commit()
        self.session.rollback()

    def test_job_binding_must_match_post_owner_page_and_asset(self):
        owner_a = self.create_owner("page-a")
        owner_b = self.create_owner("page-b")
        asset_a = self.create_asset(owner_a)
        post = self.create_post(owner_a, asset_a, page_id="page-a")
        self.session.commit()

        self.create_job(
            post,
            owner_user_id=owner_b,
            facebook_page_id="page-b",
        )
        with self.assertRaises(IntegrityError):
            self.session.commit()
        self.session.rollback()

    def test_job_freezes_page_and_media_association(self):
        owner_id = self.create_owner()
        self.session.add(
            FacebookPageCredential(
                internal_user_id=owner_id,
                page_id="page-2",
                encrypted_access_token=b"test-ciphertext-2",
                encryption_key_version=1,
                is_active=True,
            )
        )
        asset = self.create_asset(owner_id)
        post = self.create_post(owner_id, asset)
        self.create_job(post)
        self.session.commit()

        post.facebook_page_id = "page-2"
        with self.assertRaises(IntegrityError):
            self.session.commit()
        self.session.rollback()

    def test_legacy_posts_keep_nullable_video_and_asset_ids(self):
        post = Post(
            platform="facebook",
            media_type="image",
            status="published",
            facebook_post_id="legacy-photo-post",
        )
        self.session.add(post)
        self.session.commit()
        self.session.refresh(post)

        self.assertEqual(post.facebook_post_id, "legacy-photo-post")
        self.assertIsNone(post.facebook_video_id)
        self.assertIsNone(post.media_asset_id)

    def test_worker_updates_use_lease_generation_as_a_fencing_predicate(self):
        owner_id = self.create_owner()
        asset = self.create_asset(owner_id)
        post = self.create_post(owner_id, asset)
        job = self.create_job(post)
        self.session.commit()

        job.lease_generation = 1
        job.worker_lease_owner = "worker-current"
        job.worker_lease_expires_at = datetime.now(timezone.utc) + timedelta(minutes=1)
        job.state = "processing"
        job.phase = "submitting"
        job.external_request_started_at = datetime.now(timezone.utc)
        self.session.commit()

        stale_update = self.session.execute(
            update(FacebookVideoJob)
            .where(
                FacebookVideoJob.post_id == post.id,
                FacebookVideoJob.lease_generation == 0,
            )
            .values(error_code="stale-worker")
        )
        self.assertEqual(stale_update.rowcount, 0)

        current_update = self.session.execute(
            update(FacebookVideoJob)
            .where(
                FacebookVideoJob.post_id == post.id,
                FacebookVideoJob.lease_generation == 1,
                FacebookVideoJob.worker_lease_owner == "worker-current",
            )
            .values(error_code="current-worker")
        )
        self.assertEqual(current_update.rowcount, 1)

    def test_published_job_requires_a_verified_meta_outcome(self):
        owner_id = self.create_owner()
        asset = self.create_asset(owner_id)
        post = self.create_post(owner_id, asset)
        job = self.create_job(
            post,
            state="published",
            phase="complete",
            completed_at=datetime.now(timezone.utc),
        )
        with self.assertRaises(IntegrityError):
            self.session.commit()
        self.session.rollback()

    def test_migration_and_sqlalchemy_definitions_match(self):
        migration = re.sub(
            r"\s+",
            " ",
            MIGRATION_PATH.read_text(encoding="utf-8"),
        ).upper()
        post_table = Post.__table__
        asset_table = MediaAsset.__table__
        job_table = FacebookVideoJob.__table__

        self.assertTrue(post_table.c.facebook_video_id.nullable)
        self.assertTrue(post_table.c.media_asset_id.nullable)
        self.assertEqual(post_table.c.media_asset_id.type.__class__.__name__, "Uuid")
        self.assertEqual(post_table.c.facebook_post_id.type.length, 255)
        self.assertEqual(post_table.c.facebook_video_id.type.length, 255)
        self.assertIn("facebook_video_id", post_table.c)
        self.assertIn("media_asset_id", post_table.c)

        asset_indexes = {index.name: index for index in asset_table.indexes}
        self.assertIn("ix_media_assets_owner_created_at", asset_indexes)
        self.assertEqual(asset_table.c.id.type.__class__.__name__, "Uuid")
        self.assertEqual(asset_table.c.file_size.type.__class__.__name__, "BigInteger")
        self.assertEqual(asset_table.c.sha256_hex.type.length, 64)
        self.assertIn(
            "uq_media_assets_id_owner_type",
            {constraint.name for constraint in asset_table.constraints},
        )

        post_foreign_keys = {
            constraint.name: tuple(element.parent.name for element in constraint.elements)
            for constraint in post_table.foreign_key_constraints
        }
        self.assertEqual(
            post_foreign_keys["fk_posts_owner_media_asset_type"],
            ("media_asset_id", "owner_user_id", "media_type"),
        )
        self.assertEqual(
            tuple(
                element.target_fullname
                for element in next(
                    constraint
                    for constraint in post_table.foreign_key_constraints
                    if constraint.name == "fk_posts_owner_media_asset_type"
                ).elements
            ),
            (
                "media_assets.id",
                "media_assets.owner_user_id",
                "media_assets.media_type",
            ),
        )

        post_indexes = {index.name: index for index in post_table.indexes}
        self.assertTrue(post_indexes["uq_posts_facebook_video_id"].unique)
        self.assertIn("WHERE FACEBOOK_VIDEO_ID IS NOT NULL", migration)
        self.assertIn("IX_POSTS_OWNER_MEDIA_ASSET_ID", migration)

        job_constraints = {constraint.name for constraint in job_table.constraints}
        for constraint_name in (
            "fk_facebook_video_jobs_post_binding",
            "ck_facebook_video_jobs_state",
            "ck_facebook_video_jobs_phase",
            "ck_facebook_video_jobs_processing_started",
        ):
            self.assertIn(constraint_name, job_constraints)
            self.assertIn(constraint_name.upper(), migration)
        self.assertEqual(job_table.c.post_id.primary_key, True)
        self.assertEqual(str(job_table.c.state.server_default.arg), "'queued'")
        self.assertEqual(str(job_table.c.phase.server_default.arg), "'preflight'")
        self.assertIn("DEFAULT 'QUEUED'", migration)
        self.assertIn("DEFAULT 'PREFLIGHT'", migration)
        self.assertIn("DEFAULT CURRENT_TIMESTAMP", migration)
        self.assertIn("SHA256_HEX ~ '^[0-9A-F]{64}$'", migration)
        self.assertIn("LEASE_GENERATION + 1", migration)
        self.assertIn("INVALID FACEBOOK VIDEO JOB STATE TRANSITION", migration)
        self.assertIn("INVALID FACEBOOK VIDEO JOB PHASE TRANSITION", migration)
        self.assertIn("TRG_POSTS_GUARD_FACEBOOK_VIDEO_ID_UPDATE", migration)
        self.assertIn("TRG_MEDIA_ASSETS_GUARD_IDENTITY_UPDATE", migration)
        self.assertNotIn("PG_GET_CONSTRAINTDEF", migration)
        for catalog_check in (
            "PAGE_UNIQUE.CONKEY",
            "PAGE_FK.CONKEY",
            "PAGE_FK.CONFRELID",
            "PAGE_FK.CONFKEY",
            "PAGE_FK.CONFDELTYPE = 'R'",
            "PAGE_FK.CONVALIDATED",
            "INDEX_INFO.INDISVALID",
            "INDEX_INFO.INDISREADY",
            "INDEX_INFO.INDISLIVE",
            "FACEBOOK_POST_IDISNOTNULL",
        ):
            self.assertIn(catalog_check, migration)
        self.assertNotRegex(
            migration,
            r"(?im)(?:^|;)\s*(?:UPDATE\s+PUBLIC\.POSTS|DELETE\s+FROM\s+PUBLIC\.)",
        )

        asset_constraint_names = {
            constraint.name for constraint in asset_table.constraints
        }
        self.assertEqual(
            asset_constraint_names,
            {
                "fk_media_assets_owner",
                "uq_media_assets_storage_key",
                "uq_media_assets_id_owner_type",
                "ck_media_assets_storage_key_nonempty",
                "ck_media_assets_media_type",
                "ck_media_assets_mime_matches_type",
                "ck_media_assets_file_size_positive",
                "ck_media_assets_sha256_hex",
                None,
            },
        )
        for constraint_name in asset_constraint_names - {None}:
            self.assertIn(constraint_name.upper(), migration)
        self.assertEqual(
            {index.name for index in asset_table.indexes},
            {"ix_media_assets_owner_created_at"},
        )
        self.assertIn("IX_MEDIA_ASSETS_OWNER_CREATED_AT", migration)

        post_constraint_names = {
            constraint.name for constraint in post_table.constraints
        }
        for constraint_name in (
            "ck_posts_media_asset_requires_owner",
            "fk_posts_owner_media_asset_type",
            "uq_posts_facebook_video_job_binding",
        ):
            self.assertIn(constraint_name, post_constraint_names)
            self.assertIn(constraint_name.upper(), migration)

        job_constraint_names = {
            constraint.name for constraint in job_table.constraints
        }
        for constraint_name in (
            "ck_facebook_video_jobs_published_complete",
            "ck_facebook_video_jobs_verified_published",
        ):
            self.assertIn(constraint_name, job_constraint_names)
            self.assertIn(constraint_name.upper(), migration)
        self.assertIn("META_PUBLISH_VERIFIED_AT", migration)
        expected_job_constraints = {
            "fk_facebook_video_jobs_post_binding",
            "ck_facebook_video_jobs_platform",
            "ck_facebook_video_jobs_media_type",
            "ck_facebook_video_jobs_state",
            "ck_facebook_video_jobs_phase",
            "ck_facebook_video_jobs_lease_pair",
            "ck_facebook_video_jobs_counters",
            "ck_facebook_video_jobs_published_complete",
            "ck_facebook_video_jobs_verified_published",
            "ck_facebook_video_jobs_complete_state",
            "ck_facebook_video_jobs_reconciliation_started",
            "ck_facebook_video_jobs_processing_started",
            "ck_facebook_video_jobs_queued_preflight",
            "ck_facebook_video_jobs_submitting_started",
            "ck_facebook_video_jobs_cancelled_before_submit",
            None,
        }
        self.assertEqual(job_constraint_names, expected_job_constraints)
        for constraint_name in job_constraint_names - {None}:
            self.assertIn(constraint_name.upper(), migration)
        self.assertEqual(
            {index.name for index in job_table.indexes},
            {
                "ix_facebook_video_jobs_due",
                "ix_facebook_video_jobs_owner_state",
            },
        )
        self.assertIn("IX_FACEBOOK_VIDEO_JOBS_DUE", migration)
        self.assertIn("IX_FACEBOOK_VIDEO_JOBS_OWNER_STATE", migration)

        self.assertTrue(job_table.c.meta_publish_verified_at.nullable)
        self.assertTrue(job_table.c.meta_publish_verified_at.type.timezone)
        self.assertEqual(job_table.c.error_code.type.length, 64)
        self.assertEqual(job_table.c.error_message.type.length, 500)

    def test_postgres_trigger_database_url_requires_exact_loopback_target(self):
        accepted = (
            "postgresql+psycopg://user:password@127.0.0.1:5432/"
            "facebook_video_trigger_test"
        )
        self.assertEqual(
            _validate_postgres_test_database_url(accepted).database,
            APPROVED_POSTGRES_TEST_DATABASE_NAME,
        )

        rejected_urls = (
            "postgresql+psycopg://user:password@127.0.0.1:5432/"
            "facebook_video_other_test",
            "postgresql+psycopg://user:password@example.com:5432/"
            "facebook_video_trigger_test",
            "postgresql://user:password@127.0.0.1:5432/"
            "facebook_video_trigger_test",
        )
        for database_url in rejected_urls:
            with self.subTest(database_url=database_url):
                with self.assertRaises(RuntimeError):
                    _validate_postgres_test_database_url(database_url)


@unittest.skipUnless(
    os.environ.get("RUN_FACEBOOK_VIDEO_POSTGRES_TRIGGER_TESTS") == "1"
    and os.environ.get("FACEBOOK_VIDEO_TEST_DATABASE_URL"),
    "Set the explicit PostgreSQL test opt-in and isolated database URL.",
)
class FacebookVideoPostgresTriggerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        database_url = os.environ["FACEBOOK_VIDEO_TEST_DATABASE_URL"]
        _validate_postgres_test_database_url(database_url)

        cls.engine = create_engine(database_url)
        cls.schema = "test_fbvideo_" + uuid4().hex[:12]
        with cls.engine.begin() as connection:
            connection.exec_driver_sql('CREATE SCHEMA "{}"'.format(cls.schema))

        cls.connection = cls.engine.connect().execution_options(
            schema_translate_map={None: cls.schema}
        )
        Base.metadata.create_all(cls.connection)

        migration = MIGRATION_PATH.read_text(encoding="utf-8")
        quoted_schema = '"{}"'.format(cls.schema)
        for function_name in (
            "guard_media_asset_identity_update",
            "guard_facebook_video_job_update",
            "guard_post_facebook_video_id_update",
        ):
            marker = "CREATE FUNCTION public.{}()".format(function_name)
            start = migration.index(marker)
            end = migration.index("$$;", start) + len("$$;")
            statement = migration[start:end].replace("public.", quoted_schema + ".")
            cls.connection.exec_driver_sql(statement)

        for trigger_name in (
            "trg_media_assets_guard_identity_update",
            "trg_facebook_video_jobs_guard_update",
            "trg_posts_guard_facebook_video_id_update",
        ):
            marker = "CREATE TRIGGER {}".format(trigger_name)
            start = migration.index(marker)
            end = migration.index(";", start) + 1
            statement = migration[start:end].replace("public.", quoted_schema + ".")
            cls.connection.exec_driver_sql(statement)

        expected_tables = {
            "users",
            "facebook_page_credentials",
            "media_assets",
            "posts",
            "facebook_video_jobs",
        }
        created_tables = set(
            inspect(cls.connection).get_table_names(schema=cls.schema)
        )
        missing_tables = expected_tables - created_tables
        if missing_tables:
            raise RuntimeError(
                "PostgreSQL trigger-test tables were not created in the isolated schema: "
                + ", ".join(sorted(missing_tables))
            )

        # Keep test-data rollbacks from undoing the schema and trigger DDL.
        cls.connection.commit()
        cls.session = sessionmaker(bind=cls.connection)()

    @classmethod
    def tearDownClass(cls):
        if getattr(cls, "session", None) is not None:
            cls.session.close()
        if getattr(cls, "connection", None) is not None:
            cls.connection.close()
        if getattr(cls, "engine", None) is not None:
            with cls.engine.begin() as connection:
                connection.exec_driver_sql(
                    'DROP SCHEMA "{}" CASCADE'.format(cls.schema)
                )
            cls.engine.dispose()

    def test_postgres_triggers_reject_rebinding_requeue_and_stale_generation(self):
        db = self.session
        owner_id = str(uuid4())
        db.add(User(id=owner_id))
        db.flush()
        db.add(
            FacebookPageCredential(
                internal_user_id=owner_id,
                page_id="pg-page",
                encrypted_access_token=b"test-ciphertext",
                encryption_key_version=1,
                is_active=True,
            )
        )
        db.commit()
        with self.assertRaises(IntegrityError):
            db.execute(
                MediaAsset.__table__.insert().values(
                    id=str(uuid4()),
                    owner_user_id=owner_id,
                    storage_key="invalid-hash-{}.mp4".format(uuid4().hex),
                    media_type="video",
                    mime_type="video/mp4",
                    file_size=1024,
                    sha256_hex="g" * 64,
                )
            )
            db.commit()
        db.rollback()

        asset = MediaAsset(
            owner_user_id=owner_id,
            storage_key="pg-video-{}.mp4".format(uuid4().hex),
            media_type="video",
            mime_type="video/mp4",
            file_size=1024,
            sha256_hex="b" * 64,
        )
        db.add(asset)
        db.flush()

        post = Post(
            owner_user_id=owner_id,
            facebook_page_id="pg-page",
            media_asset_id=asset.id,
            media_type="video",
            platform="facebook",
            status="pending",
        )
        db.add(post)
        db.commit()

        invalid_job = FacebookVideoJob(
            post_id=post.id,
            owner_user_id=owner_id,
            facebook_page_id="pg-page",
            media_asset_id=asset.id,
            state="processing",
            phase="submitting",
            external_request_started_at=datetime.now(timezone.utc),
            worker_lease_owner="worker-invalid",
            worker_lease_expires_at=datetime.now(timezone.utc) + timedelta(minutes=1),
            lease_generation=1,
        )
        db.add(invalid_job)
        with self.assertRaises(SQLAlchemyError):
            db.commit()
        db.rollback()
        post = db.get(Post, post.id)

        job = FacebookVideoJob(
            post_id=post.id,
            owner_user_id=owner_id,
            facebook_page_id="pg-page",
            media_asset_id=asset.id,
        )
        db.add(job)
        db.commit()

        job.state = "processing"
        job.phase = "submitting"
        job.external_request_started_at = datetime.now(timezone.utc)
        job.worker_lease_owner = "worker-a"
        job.worker_lease_expires_at = datetime.now(timezone.utc) + timedelta(minutes=1)
        job.lease_generation = 1
        db.commit()

        stale_update = db.execute(
            update(FacebookVideoJob)
            .where(
                FacebookVideoJob.post_id == post.id,
                FacebookVideoJob.lease_generation == 0,
            )
            .values(error_code="stale")
        )
        self.assertEqual(stale_update.rowcount, 0)

        job.facebook_page_id = "other-page"
        with self.assertRaises(SQLAlchemyError):
            db.commit()
        db.rollback()
        job = db.get(FacebookVideoJob, post.id)

        job.phase = "preflight"
        with self.assertRaises(SQLAlchemyError):
            db.commit()
        db.rollback()
        job = db.get(FacebookVideoJob, post.id)

        post.facebook_video_id = "pg-video-id"
        db.commit()
        job.phase = "processing"
        db.commit()
        job.phase = "publishing"
        db.commit()
        job.state = "published"
        job.phase = "complete"
        job.completed_at = datetime.now(timezone.utc)
        with self.assertRaises(SQLAlchemyError):
            db.commit()
        db.rollback()
        job = db.get(FacebookVideoJob, post.id)
        job.state = "published"
        job.phase = "complete"
        job.completed_at = datetime.now(timezone.utc)
        job.meta_publish_verified_at = datetime.now(timezone.utc)
        db.commit()

        job.state = "processing"
        with self.assertRaises(SQLAlchemyError):
            db.commit()
        db.rollback()
