import hashlib
import ipaddress
import os
import stat
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import create_engine, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

import facebook_video_worker as worker
import facebook_video_submission as video_submission
import facebook_video_verification as video_verification
from database import Base
from facebook_credentials import FacebookCredentialDecryptionError
from models import (
    FacebookPageCredential,
    FacebookVideoJob,
    MediaAsset,
    Post,
    User,
)


WORKER_TEST_DATABASE_NAME = "facebook_video_worker_test"
MIGRATION_009_PATH = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "postgres"
    / "009_add_facebook_video_jobs_and_media_assets.sql"
)
TEST_OWNER_ID = "00000000-0000-4000-8000-000000000101"
TEST_OTHER_OWNER_ID = "00000000-0000-4000-8000-000000000102"
MP4_FTYP = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2"


def valid_mp4_content(payload=b"registered-video-content"):
    mdat = (8 + len(payload)).to_bytes(4, "big") + b"mdat" + payload
    return MP4_FTYP + mdat


def _validate_worker_postgres_test_url(database_url):
    parsed_url = make_url(database_url)
    if parsed_url.drivername != "postgresql+psycopg":
        raise RuntimeError("The worker test requires the postgresql+psycopg driver.")
    if parsed_url.database != WORKER_TEST_DATABASE_NAME:
        raise RuntimeError("The worker test requires its exact disposable database.")
    if parsed_url.username != "video_test_runner":
        raise RuntimeError(
            "The worker test requires the restricted video_test_runner role."
        )
    try:
        loopback_host = ipaddress.ip_address(parsed_url.host or "").is_loopback
    except ValueError:
        loopback_host = False
    if not loopback_host:
        raise RuntimeError("The worker test database must use a loopback IP address.")
    return parsed_url


def _install_migration_009_triggers(connection, schema):
    migration = MIGRATION_009_PATH.read_text(encoding="utf-8")
    quoted_schema = '"{}"'.format(schema)
    for function_name in (
        "guard_media_asset_identity_update",
        "guard_facebook_video_job_update",
        "guard_post_facebook_video_id_update",
    ):
        marker = "CREATE FUNCTION public.{}()".format(function_name)
        start = migration.index(marker)
        end = migration.index("$$;", start) + len("$$;")
        statement = migration[start:end].replace("public.", quoted_schema + ".")
        connection.exec_driver_sql(statement)

    for trigger_name in (
        "trg_media_assets_guard_identity_update",
        "trg_facebook_video_jobs_guard_update",
        "trg_posts_guard_facebook_video_id_update",
    ):
        marker = "CREATE TRIGGER {}".format(trigger_name)
        start = migration.index(marker)
        end = migration.index(";", start) + 1
        statement = migration[start:end].replace("public.", quoted_schema + ".")
        connection.exec_driver_sql(statement)


class FacebookVideoWorkerTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.media_directory = Path(self.temporary_directory.name) / "media"
        self.media_directory.mkdir()
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(self.engine)
        self.session_factory = sessionmaker(
            bind=self.engine,
            expire_on_commit=False,
        )
        with self.session_factory() as db:
            db.add_all(
                (
                    User(id=TEST_OWNER_ID),
                    User(id=TEST_OTHER_OWNER_ID),
                )
            )
            db.add(
                FacebookPageCredential(
                    internal_user_id=TEST_OWNER_ID,
                    page_id="test-page",
                    is_active=True,
                    encrypted_access_token=b"test-encrypted-token",
                    encryption_key_version=1,
                )
            )
            db.flush()
            self.asset, self.media_path = self.create_asset(db, TEST_OWNER_ID)
            self.post = self.create_post(db, self.asset, TEST_OWNER_ID)
            db.commit()

    def tearDown(self):
        self.engine.dispose()
        self.temporary_directory.cleanup()

    def create_asset(
        self,
        db,
        owner_id,
        *,
        content=None,
        storage_key=None,
        sha256_hex=None,
    ):
        if content is None:
            content = valid_mp4_content()
        if storage_key is None:
            storage_key = "{}.mp4".format(uuid4().hex)
        media_path = self.media_directory / storage_key
        media_path.write_bytes(content)
        asset = MediaAsset(
            owner_user_id=owner_id,
            storage_key=storage_key,
            media_type="video",
            mime_type="video/mp4",
            file_size=len(content),
            sha256_hex=sha256_hex or hashlib.sha256(content).hexdigest(),
        )
        db.add(asset)
        db.flush()
        return asset, media_path

    def create_post(self, db, asset, owner_id, *, page_id="test-page"):
        post = Post(
            owner_user_id=owner_id,
            facebook_page_id=page_id,
            media_asset_id=asset.id,
            media_type="video",
            platform="facebook",
            status="pending",
        )
        db.add(post)
        db.flush()
        return post

    def create_job(self, db, post, **overrides):
        values = {
            "post_id": post.id,
            "owner_user_id": post.owner_user_id,
            "facebook_page_id": post.facebook_page_id,
            "media_asset_id": post.media_asset_id,
            "platform": "facebook",
            "media_type": "video",
            "state": "queued",
            "phase": "preflight",
        }
        values.update(overrides)
        job = FacebookVideoJob(**values)
        db.add(job)
        db.commit()
        return job

    def create_polling_job(self, now, *, started_at=None, video_id="video-id-1"):
        started_at = started_at or now - timedelta(minutes=1)
        with self.session_factory() as db:
            post = db.get(Post, self.post.id)
            job = self.create_job(db, post)
            post.facebook_video_id = video_id
            job.state = "processing"
            job.phase = "processing"
            job.external_request_started_at = started_at
            job.next_poll_at = now - timedelta(seconds=1)
            db.commit()
        return started_at

    def run_worker(self, worker_id="worker-a", *, now=None, enabled=True):
        with (
            patch.object(
                worker,
                "get_media_storage_dir",
                return_value=self.media_directory,
            ),
            patch.object(
                worker,
                "get_facebook_page_access_token",
                return_value="test-page-token",
            ),
        ):
            return worker.run_once(
                self.session_factory,
                worker_id,
                enabled=enabled,
                now=now,
            )

    def authorize_target(
        self,
        post_id=None,
        *,
        owner_id=TEST_OWNER_ID,
        page_id="test-page",
        worker_id="target-worker",
        allow_meta_submission=False,
        allow_meta_polling=True,
    ):
        return worker.authorize_targeted_execution(
            post_id=self.post.id if post_id is None else post_id,
            owner_user_id=owner_id,
            facebook_page_id=page_id,
            worker_id=worker_id,
            allow_meta_submission=allow_meta_submission,
            allow_meta_polling=allow_meta_polling,
        )

    def mark_external_request(self, lease, *, now=None):
        with (
            patch.object(
                worker,
                "get_media_storage_dir",
                return_value=self.media_directory,
            ),
            patch.object(
                worker,
                "get_facebook_page_access_token",
                return_value="test-page-token",
            ),
            self.session_factory() as db,
        ):
            return worker.mark_external_request_started(
                db,
                lease,
                now=now,
            )

    def test_worker_is_disabled_by_default_without_opening_a_database(self):
        with patch.dict(
            os.environ,
            {worker.WORKER_ENABLED_ENV: ""},
            clear=False,
        ):
            result = worker.run_once(
                lambda: self.fail("Disabled worker must not open a database."),
                "worker-a",
            )
        self.assertEqual(result.outcome, "disabled")

    def test_claim_query_uses_postgres_skip_locked(self):
        now = datetime.now(timezone.utc)
        compiled = str(
            worker._claim_candidate_statement(now).compile(
                dialect=postgresql.dialect()
            )
        )
        self.assertIn("FOR UPDATE SKIP LOCKED", compiled)

    def test_targeted_claim_query_filters_post_owner_and_page(self):
        now = datetime.now(timezone.utc)
        statement = worker._claim_candidate_statement(
            now,
            target_binding=(27, TEST_OWNER_ID, "target-page"),
        )
        compiled = str(statement.compile(dialect=postgresql.dialect()))
        self.assertIn("facebook_video_jobs.post_id =", compiled)
        self.assertIn("facebook_video_jobs.owner_user_id =", compiled)
        self.assertIn("facebook_video_jobs.facebook_page_id =", compiled)
        self.assertIn("FOR UPDATE SKIP LOCKED", compiled)

    def test_authorized_run_claims_only_the_requested_job(self):
        with self.session_factory() as db:
            self.create_job(db, self.post)
            other_post = self.create_post(db, self.asset, TEST_OWNER_ID)
            self.create_job(db, other_post)

        target_post_id = other_post.id
        authorization = self.authorize_target(target_post_id)
        now = datetime.now(timezone.utc)
        with (
            patch.object(
                worker,
                "get_media_storage_dir",
                return_value=self.media_directory,
            ),
            patch.object(
                worker,
                "get_facebook_page_access_token",
                return_value="test-page-token",
            ),
            patch.object(
                video_submission,
                "submit_authorized_facebook_video",
            ) as submit_video,
            patch.object(
                video_verification,
                "verify_authorized_facebook_video",
            ) as verify_video,
        ):
            result = worker.run_authorized_job_once(
                self.session_factory,
                authorization,
                now=now,
            )

        self.assertEqual(result.outcome, "submission_disabled")
        self.assertEqual(result.post_id, target_post_id)
        submit_video.assert_not_called()
        verify_video.assert_not_called()
        with self.session_factory() as db:
            target_job = db.get(FacebookVideoJob, target_post_id)
            other_job = db.get(FacebookVideoJob, self.post.id)
            self.assertEqual(target_job.claim_count, 1)
            self.assertEqual(target_job.lease_generation, 1)
            self.assertIsNone(target_job.worker_lease_owner)
            self.assertEqual(other_job.claim_count, 0)
            self.assertEqual(other_job.lease_generation, 0)
            self.assertIsNone(other_job.worker_lease_owner)

    def test_targeted_run_does_not_fall_back_when_target_is_unavailable(self):
        with self.session_factory() as db:
            self.create_job(db, self.post)

        authorization = self.authorize_target(post_id=self.post.id + 1000)
        result = worker.run_authorized_job_once(
            self.session_factory,
            authorization,
        )

        self.assertEqual(result.outcome, "target_unavailable")
        self.assertEqual(result.post_id, self.post.id + 1000)
        with self.session_factory() as db:
            job = db.get(FacebookVideoJob, self.post.id)
            self.assertEqual(job.state, "queued")
            self.assertEqual(job.claim_count, 0)
            self.assertEqual(job.lease_generation, 0)
            self.assertIsNone(job.worker_lease_owner)

    def test_targeted_run_rejects_invalid_or_mismatched_owner_binding(self):
        with self.assertRaises(ValueError):
            self.authorize_target(post_id=True)
        with self.assertRaises(ValueError):
            worker.authorize_targeted_execution(
                post_id=self.post.id,
                owner_user_id=TEST_OWNER_ID,
                facebook_page_id="test-page",
                worker_id="target-worker",
                allow_meta_submission=False,
                allow_meta_polling=False,
            )

        with self.session_factory() as db:
            self.create_job(db, self.post)

        authorization = self.authorize_target(
            owner_id=TEST_OTHER_OWNER_ID,
            page_id="foreign-page",
        )
        result = worker.run_authorized_job_once(
            self.session_factory,
            authorization,
        )

        self.assertEqual(result.outcome, "target_unavailable")
        with self.session_factory() as db:
            job = db.get(FacebookVideoJob, self.post.id)
            self.assertEqual(job.state, "queued")
            self.assertEqual(job.claim_count, 0)
            self.assertIsNone(job.worker_lease_owner)

    def test_targeted_execution_authorization_is_single_use(self):
        authorization = self.authorize_target(post_id=self.post.id + 1000)
        first = worker.run_authorized_job_once(
            self.session_factory,
            authorization,
        )
        second = worker.run_authorized_job_once(
            lambda: self.fail("A consumed authorization must not open a database."),
            authorization,
        )

        self.assertEqual(first.outcome, "target_unavailable")
        self.assertEqual(second.outcome, "unauthorized")

    def test_targeted_lease_reclamation_fences_stale_worker(self):
        with self.session_factory() as db:
            self.create_job(db, self.post)
            claimed_at = datetime.now(timezone.utc)
            stale_lease = worker._claim_target_job(
                db,
                "target-worker-old",
                post_id=self.post.id,
                owner_user_id=TEST_OWNER_ID,
                facebook_page_id="test-page",
                lease_seconds=5,
                now=claimed_at,
            )

        reclaimed_at = stale_lease.expires_at + timedelta(seconds=1)
        with self.session_factory() as db:
            current_lease = worker._claim_target_job(
                db,
                "target-worker-current",
                post_id=self.post.id,
                owner_user_id=TEST_OWNER_ID,
                facebook_page_id="test-page",
                now=reclaimed_at,
            )
            stale_update = worker.release_job_lease(
                db,
                stale_lease,
                next_poll_at=None,
                error_code="stale",
                error_message="must not persist",
                now=reclaimed_at,
            )

        self.assertEqual(current_lease.generation, stale_lease.generation + 1)
        self.assertFalse(stale_update)
        with self.session_factory() as db:
            job = db.get(FacebookVideoJob, self.post.id)
            self.assertEqual(job.worker_lease_owner, "target-worker-current")
            self.assertEqual(job.lease_generation, current_lease.generation)
            self.assertIsNone(job.error_code)

    def test_claims_increment_generation_and_prevent_a_second_live_claim(self):
        with self.session_factory() as db:
            self.create_job(db, self.post)
            now = datetime.now(timezone.utc)
            first = worker.claim_next_job(db, "worker-a", now=now)
            second = worker.claim_next_job(db, "worker-b", now=now)

        self.assertIsNotNone(first)
        self.assertEqual(first.generation, 1)
        self.assertIsNone(second)
        with self.session_factory() as db:
            job = db.get(FacebookVideoJob, self.post.id)
            self.assertEqual(job.worker_lease_owner, "worker-a")
            self.assertEqual(job.lease_generation, 1)
            self.assertEqual(job.claim_count, 1)

    def test_expired_lease_can_be_reclaimed_and_stale_worker_is_fenced(self):
        with self.session_factory() as db:
            self.create_job(db, self.post)
            claimed_at = datetime.now(timezone.utc)
            first = worker.claim_next_job(
                db,
                "worker-a",
                lease_seconds=10,
                now=claimed_at,
            )
            expired_at = claimed_at + timedelta(seconds=11)
            second = worker.claim_next_job(
                db,
                "worker-b",
                lease_seconds=10,
                now=expired_at,
            )
            stale_update = worker.release_job_lease(
                db,
                first,
                next_poll_at=None,
                error_code="stale",
                error_message="must not persist",
                now=expired_at,
            )

        self.assertEqual(second.generation, 2)
        self.assertFalse(stale_update)
        with self.session_factory() as db:
            job = db.get(FacebookVideoJob, self.post.id)
            self.assertEqual(job.worker_lease_owner, "worker-b")
            self.assertEqual(job.lease_generation, 2)
            self.assertIsNone(job.error_code)

    def test_renewal_is_fenced_and_extends_the_current_lease(self):
        with self.session_factory() as db:
            self.create_job(db, self.post)
            now = datetime.now(timezone.utc)
            lease = worker.claim_next_job(
                db,
                "worker-a",
                lease_seconds=10,
                now=now,
            )
            renewed = worker.renew_job_lease(
                db,
                lease,
                lease_seconds=30,
                now=now + timedelta(seconds=1),
            )
            stale_renewal = worker.renew_job_lease(
                db,
                worker.JobLease(
                    lease.post_id,
                    "worker-old",
                    lease.generation,
                    lease.expires_at,
                ),
                now=now + timedelta(seconds=2),
            )

        self.assertTrue(renewed)
        self.assertFalse(stale_renewal)
        with self.session_factory() as db:
            job = db.get(FacebookVideoJob, self.post.id)
            self.assertEqual(
                job.worker_lease_expires_at.replace(tzinfo=timezone.utc),
                now + timedelta(seconds=31),
            )

    def test_restart_reclaims_preflight_without_starting_external_request(self):
        with self.session_factory() as db:
            self.create_job(db, self.post)
            crashed_at = datetime.now(timezone.utc)
            old_lease = worker.claim_next_job(
                db,
                "crashed-worker",
                lease_seconds=5,
                now=crashed_at,
            )

        result = self.run_worker(
            "restarted-worker",
            now=old_lease.expires_at + timedelta(seconds=1),
        )

        self.assertEqual(result.outcome, "submission_disabled")
        with self.session_factory() as db:
            job = db.get(FacebookVideoJob, self.post.id)
            self.assertEqual(job.state, "queued")
            self.assertEqual(job.phase, "preflight")
            self.assertEqual(job.lease_generation, 2)
            self.assertIsNone(job.external_request_started_at)
            self.assertIsNone(job.worker_lease_owner)

    def test_external_request_marker_without_video_id_reconciles_immediately(self):
        started_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        with self.session_factory() as db:
            job = self.create_job(db, self.post)
            job.state = "processing"
            job.phase = "submitting"
            job.external_request_started_at = started_at
            job.next_poll_at = started_at + timedelta(minutes=30)
            db.commit()

        result = self.run_worker(now=started_at + timedelta(seconds=1))

        self.assertEqual(result.outcome, "reconciliation_required")
        with self.session_factory() as db:
            job = db.get(FacebookVideoJob, self.post.id)
            self.assertEqual(job.state, "reconciliation_required")
            self.assertEqual(job.error_code, "submitted_video_id_unavailable")
            self.assertIsNotNone(job.external_request_started_at)
            self.assertIsNone(job.next_poll_at)
            self.assertIsNone(job.worker_lease_owner)

    def test_uncertain_submission_without_video_id_reconciles_without_resubmitting(self):
        with self.session_factory() as db:
            self.create_job(db, self.post)

        with (
            patch.object(worker, "META_VIDEO_SUBMISSION_ENABLED", True),
            patch.object(
                worker,
                "get_media_storage_dir",
                return_value=self.media_directory,
            ),
            patch.object(
                worker,
                "get_facebook_page_access_token",
                return_value="test-page-token",
            ),
            patch.object(
                video_submission,
                "submit_authorized_facebook_video",
                side_effect=video_submission.FacebookVideoSubmissionError(
                    "meta_transport_uncertain",
                    uncertain=True,
                ),
            ) as submit_video,
        ):
            result = worker.run_once(
                self.session_factory,
                "worker-a",
                enabled=True,
            )
            retry = worker.run_once(
                self.session_factory,
                "worker-recovery",
                enabled=True,
            )

        self.assertEqual(result.outcome, "reconciliation_required")
        self.assertEqual(retry.outcome, "idle")
        submit_video.assert_called_once()
        with self.session_factory() as db:
            job = db.get(FacebookVideoJob, self.post.id)
            self.assertEqual(job.state, "reconciliation_required")
            self.assertEqual(job.error_code, "meta_transport_uncertain")
            self.assertIsNone(db.get(Post, self.post.id).facebook_video_id)
            self.assertIsNone(job.next_poll_at)

    def test_targeted_uncertain_submission_reconciles_without_retry(self):
        with self.session_factory() as db:
            self.create_job(db, self.post)

        submit_error = video_submission.FacebookVideoSubmissionError(
            "meta_transport_uncertain",
            uncertain=True,
        )
        authorization = self.authorize_target(
            allow_meta_submission=True,
            allow_meta_polling=False,
        )
        with (
            patch.object(
                worker,
                "get_media_storage_dir",
                return_value=self.media_directory,
            ),
            patch.object(
                worker,
                "get_facebook_page_access_token",
                return_value="test-page-token",
            ),
            patch.object(
                video_submission,
                "submit_authorized_facebook_video",
                side_effect=submit_error,
            ) as submit_video,
        ):
            result = worker.run_authorized_job_once(
                self.session_factory,
                authorization,
            )

        self.assertEqual(result.outcome, "reconciliation_required")
        with self.session_factory() as db:
            job = db.get(FacebookVideoJob, self.post.id)
            post = db.get(Post, self.post.id)
            self.assertEqual(job.state, "reconciliation_required")
            self.assertEqual(job.error_code, "meta_transport_uncertain")
            self.assertIsNotNone(job.external_request_started_at)
            self.assertIsNone(job.next_poll_at)
            self.assertIsNone(post.facebook_video_id)

        retry_authorization = self.authorize_target(
            allow_meta_submission=True,
            allow_meta_polling=False,
        )
        retry = worker.run_authorized_job_once(
            self.session_factory,
            retry_authorization,
        )
        self.assertEqual(retry.outcome, "target_unavailable")
        submit_video.assert_called_once()

    def test_targeted_success_is_persisted_and_never_resubmitted(self):
        with self.session_factory() as db:
            self.create_job(db, self.post)

        submitted_at = datetime.now(timezone.utc)
        authorization = self.authorize_target(
            allow_meta_submission=True,
            allow_meta_polling=False,
        )
        with (
            patch.object(
                worker,
                "get_media_storage_dir",
                return_value=self.media_directory,
            ),
            patch.object(
                worker,
                "get_facebook_page_access_token",
                return_value="test-page-token",
            ),
            patch.object(
                video_submission,
                "submit_authorized_facebook_video",
                return_value=video_submission.FacebookVideoSubmissionResult(
                    video_id="target-video-id"
                ),
            ) as submit_video,
        ):
            result = worker.run_authorized_job_once(
                self.session_factory,
                authorization,
                now=submitted_at,
            )
            self.assertEqual(result.outcome, "video_id_persisted")
            with self.session_factory() as db:
                job = db.get(FacebookVideoJob, self.post.id)
                due_at = worker._utc_datetime(job.next_poll_at)

            next_authorization = self.authorize_target(
                allow_meta_submission=True,
                allow_meta_polling=False,
            )
            follow_up = worker.run_authorized_job_once(
                self.session_factory,
                next_authorization,
                now=due_at + timedelta(seconds=1),
            )

        self.assertEqual(follow_up.outcome, "polling_disabled")
        submit_video.assert_called_once()
        with self.session_factory() as db:
            job = db.get(FacebookVideoJob, self.post.id)
            post = db.get(Post, self.post.id)
            self.assertEqual(job.state, "processing")
            self.assertEqual(job.phase, "processing")
            self.assertEqual(post.facebook_video_id, "target-video-id")
            self.assertEqual(job.error_code, "meta_video_polling_disabled")

    def test_submission_authorization_failure_reconciles_without_video_id(self):
        with self.session_factory() as db:
            self.create_job(db, self.post)

        with (
            patch.object(worker, "META_VIDEO_SUBMISSION_ENABLED", True),
            patch.object(
                worker,
                "get_media_storage_dir",
                return_value=self.media_directory,
            ),
            patch.object(
                worker,
                "get_facebook_page_access_token",
                return_value="test-page-token",
            ),
            patch.object(
                video_submission,
                "submit_authorized_facebook_video",
                side_effect=video_submission.FacebookVideoSubmissionAuthorizationError(
                    "authorization unavailable"
                ),
            ) as submit_video,
        ):
            result = worker.run_once(
                self.session_factory,
                "worker-a",
                enabled=True,
            )

        self.assertEqual(result.outcome, "reconciliation_required")
        submit_video.assert_called_once()
        with self.session_factory() as db:
            job = db.get(FacebookVideoJob, self.post.id)
            self.assertEqual(job.state, "reconciliation_required")
            self.assertEqual(
                job.error_code,
                "submission_authorization_unavailable",
            )
            self.assertIsNone(job.next_poll_at)
            self.assertIsNone(db.get(Post, self.post.id).facebook_video_id)

    def test_known_video_id_is_deferred_to_polling_without_resubmission(self):
        with self.session_factory() as db:
            post = db.get(Post, self.post.id)
            job = self.create_job(db, post)
            job.state = "processing"
            job.phase = "submitting"
            job.external_request_started_at = datetime.now(timezone.utc)
            db.commit()
            post.facebook_video_id = "existing-video-id"
            job.phase = "processing"
            db.commit()

        result = self.run_worker()

        self.assertEqual(result.outcome, "polling_disabled")
        with self.session_factory() as db:
            job = db.get(FacebookVideoJob, self.post.id)
            post = db.get(Post, self.post.id)
            self.assertEqual(job.state, "processing")
            self.assertEqual(job.error_code, "meta_video_polling_disabled")
            self.assertIsNotNone(job.next_poll_at)
            self.assertEqual(post.facebook_video_id, "existing-video-id")
            self.assertIsNone(post.facebook_post_id)

    def test_verified_publication_atomically_updates_post_and_job(self):
        now = datetime.now(timezone.utc)
        self.create_polling_job(now)
        verified = video_verification.FacebookVideoVerificationResult(
            "published",
            facebook_post_id="test-page_987654",
            permalink="https://www.facebook.com/test-page/posts/987654",
        )
        with (
            patch.object(worker, "META_VIDEO_POLLING_ENABLED", True),
            patch.object(
                video_verification,
                "verify_authorized_facebook_video",
                return_value=verified,
            ) as verify,
            patch.object(
                video_submission,
                "submit_authorized_facebook_video",
            ) as submit_video,
        ):
            result = worker.run_once(
                self.session_factory,
                "verification-worker",
                enabled=True,
                now=now,
            )

        self.assertEqual(result.outcome, "published")
        verify.assert_called_once()
        submit_video.assert_not_called()
        with self.session_factory() as db:
            job = db.get(FacebookVideoJob, self.post.id)
            post = db.get(Post, self.post.id)
            self.assertEqual(job.state, "published")
            self.assertEqual(job.phase, "complete")
            self.assertIsNotNone(job.last_polled_at)
            self.assertIsNotNone(job.meta_publish_verified_at)
            self.assertIsNone(job.next_poll_at)
            self.assertIsNone(job.worker_lease_owner)
            self.assertEqual(post.facebook_video_id, "video-id-1")
            self.assertEqual(post.facebook_post_id, "test-page_987654")
            self.assertEqual(
                post.facebook_permalink,
                "https://www.facebook.com/test-page/posts/987654",
            )
            self.assertEqual(post.status, "published")
            self.assertEqual(post.facebook_status, "published")

    def test_polling_errors_defer_to_deadline_without_resubmission(self):
        now = datetime.now(timezone.utc)
        self.create_polling_job(now)
        result_from_meta = video_verification.FacebookVideoVerificationResult(
            "rate_limited",
            error_code="meta_rate_limited",
        )
        with (
            patch.object(worker, "META_VIDEO_POLLING_ENABLED", True),
            patch.object(worker, "META_VIDEO_SUBMISSION_ENABLED", True),
            patch.object(
                video_verification,
                "verify_authorized_facebook_video",
                return_value=result_from_meta,
            ),
            patch.object(
                video_submission,
                "submit_authorized_facebook_video",
            ) as submit_video,
        ):
            result = worker.run_once(
                self.session_factory,
                "verification-worker",
                enabled=True,
                now=now,
            )

        self.assertEqual(result.outcome, "verification_rate_limited")
        submit_video.assert_not_called()
        with self.session_factory() as db:
            job = db.get(FacebookVideoJob, self.post.id)
            self.assertEqual(job.state, "processing")
            self.assertEqual(job.error_code, "meta_rate_limited")
            self.assertIsNotNone(job.last_polled_at)
            self.assertLessEqual(
                worker._utc_datetime(job.next_poll_at),
                worker._utc_datetime(job.external_request_started_at)
                + timedelta(seconds=worker.RECONCILIATION_WINDOW_SECONDS),
            )

    def test_targeted_polling_does_not_claim_or_submit_another_job(self):
        now = datetime.now(timezone.utc)
        self.create_polling_job(now)
        with self.session_factory() as db:
            other_post = self.create_post(db, self.asset, TEST_OWNER_ID)
            self.create_job(
                db,
                other_post,
                state="processing",
                phase="processing",
                external_request_started_at=now - timedelta(minutes=2),
                next_poll_at=now - timedelta(seconds=1),
            )
            other_post.facebook_video_id = "other-video-id"
            db.commit()
            other_post_id = other_post.id

        authorization = self.authorize_target(
            allow_meta_submission=False,
            allow_meta_polling=True,
        )
        verification = video_verification.FacebookVideoVerificationResult(
            "processing",
            error_code="video_processing",
        )
        with (
            patch.object(
                worker,
                "META_VIDEO_POLLING_ENABLED",
                False,
            ),
            patch.object(
                video_verification,
                "verify_authorized_facebook_video",
                return_value=verification,
            ) as verify_video,
            patch.object(
                video_submission,
                "submit_authorized_facebook_video",
            ) as submit_video,
        ):
            result = worker.run_authorized_job_once(
                self.session_factory,
                authorization,
                now=now,
            )

        self.assertEqual(result.outcome, "verification_processing")
        self.assertEqual(result.post_id, self.post.id)
        verify_video.assert_called_once()
        self.assertEqual(verify_video.call_args.args[1].post_id, self.post.id)
        submit_video.assert_not_called()
        with self.session_factory() as db:
            target_job = db.get(FacebookVideoJob, self.post.id)
            untouched_job = db.get(FacebookVideoJob, other_post_id)
            self.assertEqual(worker._utc_datetime(target_job.last_polled_at), now)
            self.assertEqual(untouched_job.claim_count, 0)
            self.assertEqual(untouched_job.lease_generation, 0)
            self.assertIsNone(untouched_job.worker_lease_owner)

    def test_targeted_poll_at_deadline_requires_reconciliation_without_meta_call(self):
        deadline = datetime.now(timezone.utc)
        started_at = deadline - timedelta(
            seconds=worker.RECONCILIATION_WINDOW_SECONDS
        )
        self.create_polling_job(deadline, started_at=started_at)
        authorization = self.authorize_target(
            allow_meta_submission=False,
            allow_meta_polling=True,
        )
        with (
            patch.object(
                video_verification,
                "verify_authorized_facebook_video",
            ) as verify_video,
            patch.object(
                video_submission,
                "submit_authorized_facebook_video",
            ) as submit_video,
        ):
            result = worker.run_authorized_job_once(
                self.session_factory,
                authorization,
                now=deadline,
            )

        self.assertEqual(result.outcome, "reconciliation_required")
        verify_video.assert_not_called()
        submit_video.assert_not_called()
        with self.session_factory() as db:
            job = db.get(FacebookVideoJob, self.post.id)
            self.assertEqual(job.state, "reconciliation_required")
            self.assertEqual(job.error_code, "reconciliation_deadline_expired")
            self.assertIsNone(job.next_poll_at)

    def test_poll_at_deadline_reconciles_without_calling_meta(self):
        deadline = datetime.now(timezone.utc)
        self.create_polling_job(
            deadline - timedelta(seconds=1),
            started_at=deadline - timedelta(
                seconds=worker.RECONCILIATION_WINDOW_SECONDS
            ),
        )
        with self.session_factory() as db:
            job = db.get(FacebookVideoJob, self.post.id)
            job.next_poll_at = deadline + timedelta(minutes=30)
            db.commit()
        with (
            patch.object(worker, "META_VIDEO_POLLING_ENABLED", True),
            patch.object(
                video_verification,
                "verify_authorized_facebook_video",
            ) as verify,
        ):
            result = worker.run_once(
                self.session_factory,
                "verification-worker",
                enabled=True,
                now=deadline,
            )
        self.assertEqual(result.outcome, "reconciliation_required")
        verify.assert_not_called()
        with self.session_factory() as db:
            job = db.get(FacebookVideoJob, self.post.id)
            self.assertEqual(job.state, "reconciliation_required")
            self.assertEqual(job.error_code, "reconciliation_deadline_expired")

    def test_verified_publication_rejects_stale_lease(self):
        now = datetime.now(timezone.utc)
        self.create_polling_job(now)
        with self.session_factory() as db:
            lease = worker.claim_next_job(db, "old-worker", now=now)
        with self.session_factory() as db:
            job = db.get(FacebookVideoJob, self.post.id)
            job.lease_generation += 1
            job.worker_lease_owner = "new-worker"
            job.worker_lease_expires_at = now + timedelta(minutes=1)
            db.commit()
        result = worker._persist_verified_publication(
            self.session_factory,
            lease,
            owner_user_id=TEST_OWNER_ID,
            facebook_page_id="test-page",
            media_asset_id=self.asset.id,
            video_id="video-id-1",
            facebook_post_id="test-page_987654",
            permalink="https://www.facebook.com/test-page/posts/987654",
            now=now,
        )
        self.assertEqual(result, "stale")
        with self.session_factory() as db:
            self.assertEqual(db.get(Post, self.post.id).status, "pending")
            self.assertEqual(db.get(FacebookVideoJob, self.post.id).state, "processing")

    def test_verified_publication_commit_failure_rolls_back_both_rows(self):
        now = datetime.now(timezone.utc)
        self.create_polling_job(now)
        with self.session_factory() as db:
            lease = worker.claim_next_job(db, "rollback-worker", now=now)

        original_commit = Session.commit

        def fail_commit(_db):
            raise SQLAlchemyError("simulated publication commit failure")

        with patch.object(Session, "commit", fail_commit):
            with self.assertRaises(worker.WorkerDatabaseError):
                worker._persist_verified_publication(
                    self.session_factory,
                    lease,
                    owner_user_id=TEST_OWNER_ID,
                    facebook_page_id="test-page",
                    media_asset_id=self.asset.id,
                    video_id="video-id-1",
                    facebook_post_id="test-page_987654",
                    permalink="https://www.facebook.com/test-page/posts/987654",
                    now=now,
                )
        with self.session_factory() as db:
            post = db.get(Post, self.post.id)
            job = db.get(FacebookVideoJob, self.post.id)
            self.assertEqual(post.status, "pending")
            self.assertIsNone(post.facebook_post_id)
            self.assertEqual(job.state, "processing")
            self.assertEqual(job.worker_lease_owner, "rollback-worker")

    def test_disconnected_and_expired_credentials_are_deferred_safely(self):
        for connection_state in ("disconnected", "expired"):
            expired = connection_state == "expired"
            with self.subTest(connection_state=connection_state):
                with self.session_factory() as db:
                    credential = db.scalar(
                        select(FacebookPageCredential).where(
                            FacebookPageCredential.internal_user_id == TEST_OWNER_ID,
                            FacebookPageCredential.page_id == "test-page",
                        )
                    )
                    credential.is_active = expired
                    credential.encrypted_access_token = (
                        b"test-encrypted-token" if expired else None
                    )
                    credential.token_expires_at = (
                        datetime(2000, 1, 1, tzinfo=timezone.utc)
                        if expired
                        else None
                    )
                    db.commit()
                    post = self.create_post(db, self.asset, TEST_OWNER_ID)
                    self.create_job(db, post)
                    post_id = post.id

                with (
                    patch.object(
                        worker,
                        "get_media_storage_dir",
                        return_value=self.media_directory,
                    ),
                    patch.object(
                        worker,
                        "get_facebook_page_access_token",
                    ) as token_lookup,
                ):
                    result = worker.run_once(
                        self.session_factory,
                        "worker-a",
                        enabled=True,
                    )

                self.assertEqual(result.outcome, "preflight_deferred")
                token_lookup.assert_not_called()
                with self.session_factory() as db:
                    job = db.get(FacebookVideoJob, post_id)
                    self.assertEqual(job.state, "queued")
                    self.assertIsNotNone(job.next_poll_at)
                    self.assertIn(job.error_code, {
                        "page_connection_unavailable",
                        "page_connection_expired",
                    })

    def test_foreign_media_asset_fails_preflight_without_meta_request(self):
        with self.session_factory() as db:
            foreign_asset, _ = self.create_asset(db, TEST_OTHER_OWNER_ID)
            foreign_post = self.create_post(db, foreign_asset, TEST_OWNER_ID)
            self.create_job(db, foreign_post)

        with (
            patch.object(
                worker,
                "get_media_storage_dir",
                return_value=self.media_directory,
            ),
            patch.object(worker, "get_facebook_page_access_token") as token_lookup,
        ):
            result = worker.run_once(
                self.session_factory,
                "worker-a",
                enabled=True,
            )

        self.assertEqual(result.outcome, "failed")
        token_lookup.assert_not_called()
        with self.session_factory() as db:
            job = db.get(FacebookVideoJob, foreign_post.id)
            self.assertEqual(job.state, "failed")
            self.assertEqual(job.error_code, "media_asset_invalid")
            self.assertIsNone(job.external_request_started_at)

    def test_missing_media_file_fails_preflight(self):
        self.media_path.unlink()
        with self.session_factory() as db:
            self.create_job(db, self.post)

        result = self.run_worker()

        self.assertEqual(result.outcome, "failed")
        with self.session_factory() as db:
            job = db.get(FacebookVideoJob, self.post.id)
            self.assertEqual(job.error_code, "media_file_unavailable")
            self.assertIsNone(job.external_request_started_at)

    def test_valid_registered_mp4_passes_integrity_preflight(self):
        with self.session_factory() as db:
            self.create_job(db, self.post)

        result = self.run_worker()

        self.assertEqual(result.outcome, "submission_disabled")
        with self.session_factory() as db:
            job = db.get(FacebookVideoJob, self.post.id)
            self.assertEqual(job.state, "queued")
            self.assertEqual(job.error_code, "meta_video_submission_unverified")
            self.assertIsNone(job.external_request_started_at)

    def test_external_request_marker_commits_fenced_preflight_transition(self):
        with self.session_factory() as db:
            self.create_job(db, self.post)
            claimed_at = datetime.now(timezone.utc)
            lease = worker.claim_next_job(db, "worker-a", now=claimed_at)

        marker_at = claimed_at + timedelta(seconds=1)
        self.assertTrue(self.mark_external_request(lease, now=marker_at))
        self.assertFalse(
            self.mark_external_request(
                lease,
                now=marker_at + timedelta(seconds=1),
            )
        )

        with self.session_factory() as db:
            job = db.get(FacebookVideoJob, self.post.id)
            self.assertEqual(job.state, "processing")
            self.assertEqual(job.phase, "submitting")
            self.assertEqual(
                worker._utc_datetime(job.external_request_started_at),
                marker_at,
            )
            self.assertEqual(job.worker_lease_owner, "worker-a")
            self.assertEqual(job.lease_generation, lease.generation)

    def test_expired_worker_cannot_mark_after_lease_reclamation(self):
        with self.session_factory() as db:
            self.create_job(db, self.post)
            claimed_at = datetime.now(timezone.utc)
            stale_lease = worker.claim_next_job(
                db,
                "worker-stale",
                lease_seconds=5,
                now=claimed_at,
            )
        reclaimed_at = stale_lease.expires_at + timedelta(seconds=1)
        with self.session_factory() as db:
            current_lease = worker.claim_next_job(
                db,
                "worker-current",
                now=reclaimed_at,
            )

        marker_at = reclaimed_at + timedelta(seconds=1)
        self.assertFalse(self.mark_external_request(stale_lease, now=marker_at))
        self.assertTrue(self.mark_external_request(current_lease, now=marker_at))

        with self.session_factory() as db:
            job = db.get(FacebookVideoJob, self.post.id)
            self.assertEqual(job.state, "processing")
            self.assertEqual(job.phase, "submitting")
            self.assertEqual(
                worker._utc_datetime(job.external_request_started_at),
                marker_at,
            )
            self.assertEqual(job.worker_lease_owner, "worker-current")
            self.assertEqual(job.lease_generation, current_lease.generation)

    def test_marker_commit_failure_rolls_back_without_authorizing_request(self):
        with self.session_factory() as db:
            self.create_job(db, self.post)
            lease = worker.claim_next_job(db, "worker-a")
            with (
                patch.object(
                    worker,
                    "get_media_storage_dir",
                    return_value=self.media_directory,
                ),
                patch.object(
                    worker,
                    "get_facebook_page_access_token",
                    return_value="test-page-token",
                ),
                patch.object(
                    db,
                    "commit",
                    side_effect=SQLAlchemyError("simulated commit failure"),
                ),
            ):
                with self.assertRaises(worker.WorkerDatabaseError):
                    worker.mark_external_request_started(db, lease)

        with self.session_factory() as db:
            job = db.get(FacebookVideoJob, self.post.id)
            self.assertEqual(job.state, "queued")
            self.assertEqual(job.phase, "preflight")
            self.assertIsNone(job.external_request_started_at)
            self.assertEqual(job.worker_lease_owner, "worker-a")

    def test_submission_path_uses_committed_authorization_without_meta_request(self):
        with self.session_factory() as db:
            self.create_job(db, self.post)

        def capture_authorized_submission(session_factory, authorization):
            with session_factory() as db:
                job = db.get(FacebookVideoJob, self.post.id)
                self.assertEqual(job.state, "processing")
                self.assertEqual(job.phase, "submitting")
                self.assertIsNotNone(job.external_request_started_at)
            self.assertEqual(authorization.post_id, self.post.id)
            self.assertEqual(authorization.worker_id, "worker-a")
            return video_submission.FacebookVideoSubmissionResult(
                video_id="test-video-id"
            )

        with (
            patch.object(worker, "META_VIDEO_SUBMISSION_ENABLED", True),
            patch.object(
                worker,
                "get_media_storage_dir",
                return_value=self.media_directory,
            ),
            patch.object(
                worker,
                "get_facebook_page_access_token",
                return_value="test-page-token",
            ) as credential_lookup,
            patch.object(
                video_submission,
                "submit_authorized_facebook_video",
                side_effect=capture_authorized_submission,
            ) as submit_video,
        ):
            result = worker.run_once(
                self.session_factory,
                "worker-a",
                enabled=True,
            )

        self.assertEqual(result.outcome, "video_id_persisted")
        self.assertEqual(result.remote_video_id, "test-video-id")
        credential_lookup.assert_called_once()
        submit_video.assert_called_once()
        with self.session_factory() as db:
            job = db.get(FacebookVideoJob, self.post.id)
            self.assertEqual(job.state, "processing")
            self.assertEqual(job.phase, "processing")
            self.assertIsNotNone(job.external_request_started_at)
            self.assertIsNone(job.worker_lease_owner)
            self.assertIsNotNone(job.next_poll_at)
            self.assertEqual(
                db.get(Post, self.post.id).facebook_video_id,
                "test-video-id",
            )
            next_poll_at = worker._utc_datetime(job.next_poll_at)

        with (
            patch.object(worker, "META_VIDEO_SUBMISSION_ENABLED", True),
            patch.object(
                video_submission,
                "submit_authorized_facebook_video",
            ) as submit_again,
        ):
            recovery = worker.run_once(
                self.session_factory,
                "recovery-worker",
                enabled=True,
                now=next_poll_at + timedelta(seconds=1),
            )
        self.assertEqual(recovery.outcome, "polling_disabled")
        submit_again.assert_not_called()

    def test_video_id_commit_failure_reconciles_without_resubmission(self):
        with self.session_factory() as db:
            self.create_job(db, self.post)

        original_commit = Session.commit
        commit_count = 0

        def fail_video_id_commit(db):
            nonlocal commit_count
            commit_count += 1
            if commit_count == 3:
                raise SQLAlchemyError("simulated video ID commit failure")
            return original_commit(db)

        with (
            patch.object(worker, "META_VIDEO_SUBMISSION_ENABLED", True),
            patch.object(
                worker,
                "get_media_storage_dir",
                return_value=self.media_directory,
            ),
            patch.object(
                worker,
                "get_facebook_page_access_token",
                return_value="test-page-token",
            ),
            patch.object(
                video_submission,
                "submit_authorized_facebook_video",
                return_value=video_submission.FacebookVideoSubmissionResult(
                    video_id="test-video-id"
                ),
            ),
            patch.object(Session, "commit", new=fail_video_id_commit),
        ):
            result = worker.run_once(
                self.session_factory,
                "worker-a",
                enabled=True,
            )

        self.assertEqual(commit_count, 4)
        self.assertEqual(result.outcome, "reconciliation_required")
        with self.session_factory() as db:
            job = db.get(FacebookVideoJob, self.post.id)
            post = db.get(Post, self.post.id)
            self.assertEqual(job.state, "reconciliation_required")
            self.assertEqual(job.phase, "submitting")
            self.assertIsNotNone(job.external_request_started_at)
            self.assertIsNone(job.worker_lease_owner)
            self.assertIsNone(job.next_poll_at)
            self.assertEqual(job.error_code, "video_id_persistence_uncertain")
            self.assertIsNone(post.facebook_video_id)

    def test_duplicate_video_id_requires_reconciliation_without_partial_write(self):
        with self.session_factory() as db:
            self.create_job(db, self.post)
            duplicate_post = self.create_post(db, self.asset, TEST_OWNER_ID)
            duplicate_post.facebook_video_id = "already-used-video-id"
            db.commit()

        with (
            patch.object(worker, "META_VIDEO_SUBMISSION_ENABLED", True),
            patch.object(
                worker,
                "get_media_storage_dir",
                return_value=self.media_directory,
            ),
            patch.object(
                worker,
                "get_facebook_page_access_token",
                return_value="test-page-token",
            ),
            patch.object(
                video_submission,
                "submit_authorized_facebook_video",
                return_value=video_submission.FacebookVideoSubmissionResult(
                    video_id="already-used-video-id"
                ),
            ),
        ):
            result = worker.run_once(
                self.session_factory,
                "worker-a",
                enabled=True,
            )

        self.assertEqual(result.outcome, "reconciliation_required")
        with self.session_factory() as db:
            job = db.get(FacebookVideoJob, self.post.id)
            self.assertEqual(job.state, "reconciliation_required")
            self.assertIsNone(db.get(Post, self.post.id).facebook_video_id)
            self.assertEqual(
                db.get(Post, duplicate_post.id).facebook_video_id,
                "already-used-video-id",
            )

    def test_conflicting_video_id_is_preserved_and_requires_reconciliation(self):
        with self.session_factory() as db:
            self.create_job(db, self.post)

        def submit_with_conflicting_post_id(_session_factory, _authorization):
            with self.session_factory() as db:
                post = db.get(Post, self.post.id)
                post.facebook_video_id = "other-video-id"
                db.commit()
            return video_submission.FacebookVideoSubmissionResult(
                video_id="returned-video-id"
            )

        with (
            patch.object(worker, "META_VIDEO_SUBMISSION_ENABLED", True),
            patch.object(
                worker,
                "get_media_storage_dir",
                return_value=self.media_directory,
            ),
            patch.object(
                worker,
                "get_facebook_page_access_token",
                return_value="test-page-token",
            ),
            patch.object(
                video_submission,
                "submit_authorized_facebook_video",
                side_effect=submit_with_conflicting_post_id,
            ),
        ):
            result = worker.run_once(
                self.session_factory,
                "worker-a",
                enabled=True,
            )

        self.assertEqual(result.outcome, "reconciliation_required")
        with self.session_factory() as db:
            job = db.get(FacebookVideoJob, self.post.id)
            self.assertEqual(job.state, "reconciliation_required")
            self.assertEqual(
                db.get(Post, self.post.id).facebook_video_id,
                "other-video-id",
            )

    def test_invalid_returned_video_id_requires_reconciliation(self):
        with self.session_factory() as db:
            self.create_job(db, self.post)

        with (
            patch.object(worker, "META_VIDEO_SUBMISSION_ENABLED", True),
            patch.object(
                worker,
                "get_media_storage_dir",
                return_value=self.media_directory,
            ),
            patch.object(
                worker,
                "get_facebook_page_access_token",
                return_value="test-page-token",
            ),
            patch.object(
                video_submission,
                "submit_authorized_facebook_video",
                return_value=video_submission.FacebookVideoSubmissionResult(
                    video_id="invalid video ID"
                ),
            ),
        ):
            result = worker.run_once(
                self.session_factory,
                "worker-a",
                enabled=True,
            )

        self.assertEqual(result.outcome, "reconciliation_required")
        with self.session_factory() as db:
            job = db.get(FacebookVideoJob, self.post.id)
            self.assertEqual(job.state, "reconciliation_required")
            self.assertIsNone(db.get(Post, self.post.id).facebook_video_id)

    def test_stale_worker_cannot_persist_returned_video_id(self):
        with self.session_factory() as db:
            self.create_job(db, self.post)

        def expire_and_reclaim(_session_factory, _authorization):
            with self.session_factory() as db:
                job = db.get(FacebookVideoJob, self.post.id)
                expired_at = worker._utc_datetime(job.worker_lease_expires_at)
                job.worker_lease_expires_at = expired_at - timedelta(seconds=1)
                db.commit()
            with self.session_factory() as db:
                replacement = worker.claim_next_job(
                    db,
                    "worker-b",
                    now=expired_at,
                )
            self.assertIsNotNone(replacement)
            return video_submission.FacebookVideoSubmissionResult(
                video_id="stale-video-id"
            )

        with (
            patch.object(worker, "META_VIDEO_SUBMISSION_ENABLED", True),
            patch.object(
                worker,
                "get_media_storage_dir",
                return_value=self.media_directory,
            ),
            patch.object(
                worker,
                "get_facebook_page_access_token",
                return_value="test-page-token",
            ),
            patch.object(
                video_submission,
                "submit_authorized_facebook_video",
                side_effect=expire_and_reclaim,
            ),
        ):
            result = worker.run_once(
                self.session_factory,
                "worker-a",
                enabled=True,
            )

        self.assertEqual(result.outcome, "stale")
        with self.session_factory() as db:
            job = db.get(FacebookVideoJob, self.post.id)
            self.assertEqual(job.worker_lease_owner, "worker-b")
            self.assertEqual(job.lease_generation, 2)
            self.assertEqual(job.phase, "submitting")
            self.assertIsNone(db.get(Post, self.post.id).facebook_video_id)

    def test_existing_video_id_is_preserved_and_prevents_new_marker(self):
        with self.session_factory() as db:
            post = db.get(Post, self.post.id)
            post.facebook_video_id = "already-persisted-video-id"
            self.create_job(db, post)

        result = self.run_worker()

        self.assertEqual(result.outcome, "failed")
        with self.session_factory() as db:
            post = db.get(Post, self.post.id)
            job = db.get(FacebookVideoJob, self.post.id)
            self.assertEqual(post.facebook_video_id, "already-persisted-video-id")
            self.assertEqual(job.state, "failed")
            self.assertIsNone(job.external_request_started_at)

    def test_marker_revalidates_video_integrity_before_transition(self):
        with self.session_factory() as db:
            self.create_job(db, self.post)
            lease = worker.claim_next_job(db, "worker-a")
        original = self.media_path.read_bytes()
        self.media_path.write_bytes(original[:-1] + bytes((original[-1] ^ 1,)))

        with self.assertRaises(worker._PreflightError) as raised:
            self.mark_external_request(lease)

        self.assertEqual(raised.exception.code, "media_file_invalid")
        with self.session_factory() as db:
            job = db.get(FacebookVideoJob, self.post.id)
            self.assertEqual(job.state, "queued")
            self.assertEqual(job.phase, "preflight")
            self.assertIsNone(job.external_request_started_at)

    def test_same_size_modified_mp4_fails_sha256_validation(self):
        original_content = self.media_path.read_bytes()
        modified_content = valid_mp4_content(
            b"X" + b"registered-video-content"[1:]
        )
        self.assertEqual(len(modified_content), len(original_content))
        self.media_path.write_bytes(modified_content)
        with self.session_factory() as db:
            self.create_job(db, self.post)

        result = self.run_worker()

        self.assertEqual(result.outcome, "failed")
        with self.session_factory() as db:
            job = db.get(FacebookVideoJob, self.post.id)
            self.assertEqual(job.error_code, "media_file_invalid")
            self.assertNotIn("sha256", job.error_message.casefold())

    def test_registered_sha256_mismatch_fails_safely(self):
        with self.session_factory() as db:
            asset = db.get(MediaAsset, self.asset.id)
            asset.sha256_hex = "b" * 64
            db.commit()
            self.create_job(db, self.post)

        result = self.run_worker()

        self.assertEqual(result.outcome, "failed")
        with self.session_factory() as db:
            job = db.get(FacebookVideoJob, self.post.id)
            self.assertEqual(job.error_code, "media_file_invalid")
            self.assertNotIn("b" * 64, job.error_message)

    def test_invalid_mp4_signature_fails_even_when_hash_matches(self):
        with self.session_factory() as db:
            asset, _ = self.create_asset(
                db,
                TEST_OWNER_ID,
                content=b"not an MP4 file; invalid signature",
            )
            post = self.create_post(db, asset, TEST_OWNER_ID)
            self.create_job(db, post)
            post_id = post.id

        result = self.run_worker()

        self.assertEqual(result.outcome, "failed")
        with self.session_factory() as db:
            job = db.get(FacebookVideoJob, post_id)
            self.assertEqual(job.error_code, "media_file_invalid")
            self.assertNotIn("not an MP4", job.error_message)

    def test_unsafe_storage_path_fails_before_filesystem_access(self):
        with self.session_factory() as db:
            asset = db.get(MediaAsset, self.asset.id)
            asset.storage_key = "../outside.mp4"
            db.commit()
            self.create_job(db, self.post)

        result = self.run_worker()

        self.assertEqual(result.outcome, "failed")
        with self.session_factory() as db:
            job = db.get(FacebookVideoJob, self.post.id)
            self.assertEqual(job.error_code, "media_asset_invalid")
            self.assertNotIn("outside.mp4", job.error_message)

    def test_symlink_media_file_is_rejected(self):
        with self.session_factory() as db:
            self.create_job(db, self.post)

        with patch.object(
            Path,
            "lstat",
            return_value=SimpleNamespace(st_mode=stat.S_IFLNK),
        ):
            result = self.run_worker()

        self.assertEqual(result.outcome, "failed")
        with self.session_factory() as db:
            job = db.get(FacebookVideoJob, self.post.id)
            self.assertEqual(job.error_code, "media_file_unsafe")

    def test_credential_decryption_failure_is_sanitized_and_deferred(self):
        with self.session_factory() as db:
            self.create_job(db, self.post)

        with (
            patch.object(
                worker,
                "get_media_storage_dir",
                return_value=self.media_directory,
            ),
            patch.object(
                worker,
                "get_facebook_page_access_token",
                side_effect=FacebookCredentialDecryptionError(
                    "sensitive credential decryption detail"
                ),
            ),
        ):
            result = worker.run_once(
                self.session_factory,
                "worker-a",
                enabled=True,
            )

        self.assertEqual(result.outcome, "preflight_deferred")
        with self.session_factory() as db:
            job = db.get(FacebookVideoJob, self.post.id)
            self.assertEqual(job.state, "queued")
            self.assertEqual(job.error_code, "page_connection_unavailable")
            self.assertNotIn("sensitive", job.error_message)

    def test_backoff_is_exponential_and_capped(self):
        self.assertEqual(worker.backoff_delay_seconds(1), 30)
        self.assertEqual(worker.backoff_delay_seconds(2), 60)
        self.assertEqual(
            worker.backoff_delay_seconds(1000),
            worker.BACKOFF_MAX_SECONDS,
        )
        with self.assertRaises(ValueError):
            worker.backoff_delay_seconds(0)

    def test_worker_postgres_url_guard_rejects_non_test_databases(self):
        valid = (
            "postgresql+psycopg://video_test_runner:password@127.0.0.1:5432/"
            "facebook_video_worker_test"
        )
        self.assertEqual(
            _validate_worker_postgres_test_url(valid).database,
            WORKER_TEST_DATABASE_NAME,
        )
        for invalid in (
            "postgresql+psycopg://user:password@127.0.0.1:5432/socialmedia",
            "postgresql+psycopg://user:password@example.com:5432/"
            "facebook_video_worker_test",
            "postgresql://user:password@127.0.0.1:5432/"
            "facebook_video_worker_test",
            "postgresql+psycopg://user:password@127.0.0.1:5432/"
            "facebook_video_worker_test",
        ):
            with self.subTest(database_url=invalid):
                with self.assertRaises(RuntimeError):
                    _validate_worker_postgres_test_url(invalid)


@unittest.skipUnless(
    os.environ.get("RUN_FACEBOOK_VIDEO_WORKER_POSTGRES_TESTS") == "1"
    and os.environ.get("FACEBOOK_VIDEO_WORKER_TEST_DATABASE_URL"),
    "Set the explicit worker PostgreSQL test opt-in and dedicated test URL.",
)
class FacebookVideoWorkerPostgresConcurrencyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        database_url = os.environ["FACEBOOK_VIDEO_WORKER_TEST_DATABASE_URL"]
        _validate_worker_postgres_test_url(database_url)
        cls.engine = create_engine(database_url)
        cls.addClassCleanup(cls.engine.dispose)

    def setUp(self):
        self.schema = "worker_test_" + uuid4().hex[:12]
        with self.engine.begin() as connection:
            connection.exec_driver_sql(f'CREATE SCHEMA "{self.schema}"')
        self.addCleanup(self._drop_temporary_schema)

        self.media_temp_directory = tempfile.TemporaryDirectory(
            prefix="fb-video-worker-"
        )
        self.addCleanup(self.media_temp_directory.cleanup)
        self.media_directory = Path(self.media_temp_directory.name)
        self.schema_engine = self.engine.execution_options(
            schema_translate_map={None: self.schema}
        )
        Base.metadata.create_all(self.schema_engine)
        with self.engine.begin() as connection:
            _install_migration_009_triggers(connection, self.schema)
        self.session_factory = sessionmaker(bind=self.schema_engine)

    def _drop_temporary_schema(self):
        with self.engine.begin() as connection:
            connection.exec_driver_sql(f'DROP SCHEMA "{self.schema}" CASCADE')

    def _create_job(self, *, with_media_file=False):
        owner_id = str(uuid4())
        page_id = "worker-page-" + uuid4().hex
        storage_key = uuid4().hex + ".mp4"
        if with_media_file:
            content = valid_mp4_content()
            (self.media_directory / storage_key).write_bytes(content)
            file_size = len(content)
            sha256_hex = hashlib.sha256(content).hexdigest()
        else:
            file_size = 4096
            sha256_hex = "c" * 64

        with self.session_factory() as db:
            db.add(User(id=owner_id))
            db.flush()
            db.add(
                FacebookPageCredential(
                    internal_user_id=owner_id,
                    page_id=page_id,
                    is_active=True,
                    encrypted_access_token=b"test-ciphertext",
                    encryption_key_version=1,
                )
            )
            db.flush()
            asset = MediaAsset(
                owner_user_id=owner_id,
                storage_key=storage_key,
                media_type="video",
                mime_type="video/mp4",
                file_size=file_size,
                sha256_hex=sha256_hex,
            )
            db.add(asset)
            db.flush()
            post = Post(
                owner_user_id=owner_id,
                facebook_page_id=page_id,
                media_asset_id=asset.id,
                media_type="video",
                platform="facebook",
                status="pending",
            )
            db.add(post)
            db.flush()
            db.add(
                FacebookVideoJob(
                    post_id=post.id,
                    owner_user_id=owner_id,
                    facebook_page_id=page_id,
                    media_asset_id=asset.id,
                    platform="facebook",
                    media_type="video",
                    state="queued",
                    phase="preflight",
                )
            )
            db.commit()
            return post.id

    def _start_submission(self, post_id, *, worker_id="id-persistence-worker"):
        marker_time = datetime.now(timezone.utc)
        with self.session_factory() as db:
            lease = worker.claim_next_job(
                db,
                worker_id,
                lease_seconds=60,
                now=marker_time,
            )
            self.assertEqual(lease.post_id, post_id)
            job = db.get(FacebookVideoJob, post_id)
            job.state = "processing"
            job.phase = "submitting"
            job.external_request_started_at = marker_time
            db.commit()
            binding = (
                job.owner_user_id,
                job.facebook_page_id,
                job.media_asset_id,
            )
        return lease, binding

    def _create_poll_lease(self):
        post_id = self._create_job()
        submission_lease, binding = self._start_submission(post_id)
        video_id = "pg-video-" + uuid4().hex
        self.assertEqual(
            worker.persist_submitted_video_id(
                self.session_factory,
                submission_lease,
                owner_user_id=binding[0],
                facebook_page_id=binding[1],
                media_asset_id=binding[2],
                video_id=video_id,
            ),
            "persisted",
        )
        with self.session_factory() as db:
            job = db.get(FacebookVideoJob, post_id)
            due_at = worker._utc_datetime(job.next_poll_at)
            binding = (
                job.owner_user_id,
                job.facebook_page_id,
                job.media_asset_id,
            )
        with self.session_factory() as db:
            lease = worker.claim_next_job(
                db,
                "verification-worker",
                now=due_at,
            )
        self.assertIsNotNone(lease)
        return post_id, lease, binding, video_id, due_at

    def test_two_workers_claim_one_job_only_once(self):
        post_id = self._create_job()
        with self.session_factory() as db:
            eligible_jobs = db.scalars(
                select(FacebookVideoJob).where(
                    FacebookVideoJob.state.in_(("queued", "processing")),
                    FacebookVideoJob.next_poll_at.is_(None),
                    FacebookVideoJob.worker_lease_expires_at.is_(None),
                )
            ).all()
        self.assertEqual(len(eligible_jobs), 1)
        self.assertEqual(eligible_jobs[0].post_id, post_id)

        start = threading.Barrier(2)

        def claim(worker_id):
            with self.session_factory() as db:
                start.wait()
                return worker.claim_next_job(db, worker_id)

        with ThreadPoolExecutor(max_workers=2) as executor:
            leases = list(executor.map(claim, ("worker-one", "worker-two")))

        claimed = [lease for lease in leases if lease is not None]
        self.assertEqual(len(claimed), 1)
        self.assertEqual(claimed[0].post_id, post_id)
        with self.session_factory() as db:
            job = db.get(FacebookVideoJob, post_id)
            self.assertEqual(job.claim_count, 1)
            self.assertEqual(job.lease_generation, 1)

    def test_targeted_concurrent_claims_use_skip_locked_without_fallback(self):
        unrelated_post_id = self._create_job()
        target_post_id = self._create_job()
        with self.session_factory() as db:
            target_job = db.get(FacebookVideoJob, target_post_id)
            binding = (
                target_job.owner_user_id,
                target_job.facebook_page_id,
            )

        claimed_at = datetime.now(timezone.utc)
        start = threading.Barrier(2)

        def claim(worker_id):
            with self.session_factory() as db:
                start.wait(timeout=15)
                return worker._claim_target_job(
                    db,
                    worker_id,
                    post_id=target_post_id,
                    owner_user_id=binding[0],
                    facebook_page_id=binding[1],
                    now=claimed_at,
                )

        with ThreadPoolExecutor(max_workers=2) as executor:
            leases = list(
                executor.map(claim, ("target-worker-one", "target-worker-two"))
            )

        claimed = [lease for lease in leases if lease is not None]
        self.assertEqual(len(claimed), 1)
        self.assertEqual(claimed[0].post_id, target_post_id)
        with self.session_factory() as db:
            target_job = db.get(FacebookVideoJob, target_post_id)
            unrelated_job = db.get(FacebookVideoJob, unrelated_post_id)
            self.assertEqual(target_job.claim_count, 1)
            self.assertEqual(target_job.lease_generation, 1)
            self.assertEqual(unrelated_job.claim_count, 0)
            self.assertEqual(unrelated_job.lease_generation, 0)
            self.assertIsNone(unrelated_job.worker_lease_owner)

    def test_lease_renewal_expiration_and_stale_fencing_respect_triggers(self):
        post_id = self._create_job()
        started_at = datetime.now(timezone.utc)
        with self.session_factory() as db:
            first_lease = worker.claim_next_job(
                db,
                "worker-one",
                lease_seconds=10,
                now=started_at,
            )
            self.assertIsNotNone(first_lease)
            renewed = worker.renew_job_lease(
                db,
                first_lease,
                lease_seconds=20,
                now=started_at + timedelta(seconds=5),
            )
            self.assertTrue(renewed)

            second_lease = worker.claim_next_job(
                db,
                "worker-two",
                now=started_at + timedelta(seconds=26),
            )
            self.assertIsNotNone(second_lease)
            stale_release = worker.release_job_lease(
                db,
                first_lease,
                next_poll_at=None,
                error_code="stale_worker",
                error_message="must not overwrite the current lease",
                now=started_at + timedelta(seconds=26),
            )

        self.assertEqual(second_lease.generation, first_lease.generation + 1)
        self.assertFalse(stale_release)
        with self.session_factory() as db:
            job = db.get(FacebookVideoJob, post_id)
            self.assertEqual(job.worker_lease_owner, "worker-two")
            self.assertEqual(job.lease_generation, 2)
            self.assertIsNone(job.error_code)

    def test_crash_recovery_and_reconciliation_transitions_respect_triggers(self):
        preflight_post_id = self._create_job(with_media_file=True)
        started_at = datetime.now(timezone.utc)
        with self.session_factory() as db:
            crashed_lease = worker.claim_next_job(
                db,
                "crashed-worker",
                lease_seconds=5,
                now=started_at,
            )
        self.assertEqual(crashed_lease.post_id, preflight_post_id)

        with (
            patch.object(
                worker,
                "get_media_storage_dir",
                return_value=self.media_directory,
            ),
            patch.object(
                worker,
                "get_facebook_page_access_token",
                return_value="test-page-token",
            ),
        ):
            resumed = worker.run_once(
                self.session_factory,
                "restarted-worker",
                enabled=True,
                now=started_at + timedelta(seconds=6),
            )
        self.assertEqual(resumed.outcome, "submission_disabled")
        with self.session_factory() as db:
            preflight_job = db.get(FacebookVideoJob, preflight_post_id)
            self.assertEqual(preflight_job.state, "queued")
            self.assertEqual(preflight_job.phase, "preflight")
            self.assertEqual(preflight_job.lease_generation, 2)
            self.assertIsNone(preflight_job.external_request_started_at)
            self.assertIsNone(preflight_job.worker_lease_owner)

        uncertain_post_id = self._create_job()
        marker_time = datetime.now(timezone.utc)
        with self.session_factory() as db:
            original_lease = worker.claim_next_job(
                db,
                "submitting-worker",
                lease_seconds=5,
                now=marker_time,
            )
            uncertain_job = db.get(FacebookVideoJob, uncertain_post_id)
            uncertain_job.state = "processing"
            uncertain_job.phase = "submitting"
            uncertain_job.external_request_started_at = marker_time
            db.commit()

        reconciled = worker.run_once(
            self.session_factory,
            "restarted-worker",
            enabled=True,
            now=original_lease.expires_at + timedelta(seconds=1),
        )
        self.assertEqual(reconciled.outcome, "reconciliation_required")
        with self.session_factory() as db:
            uncertain_job = db.get(FacebookVideoJob, uncertain_post_id)
            self.assertEqual(uncertain_job.state, "reconciliation_required")
            self.assertEqual(uncertain_job.phase, "submitting")
            self.assertIsNotNone(uncertain_job.external_request_started_at)
            self.assertIsNone(uncertain_job.worker_lease_owner)

    def test_concurrent_leases_commit_one_external_request_marker(self):
        post_id = self._create_job(with_media_file=True)
        first_claimed_at = datetime.now(timezone.utc)
        with self.session_factory() as db:
            stale_lease = worker.claim_next_job(
                db,
                "worker-stale",
                lease_seconds=5,
                now=first_claimed_at,
            )
        reclaimed_at = stale_lease.expires_at + timedelta(seconds=1)
        with self.session_factory() as db:
            current_lease = worker.claim_next_job(
                db,
                "worker-current",
                lease_seconds=60,
                now=reclaimed_at,
            )
        marker_at = reclaimed_at + timedelta(seconds=1)
        start = threading.Barrier(2)

        def mark(lease):
            with self.session_factory() as db:
                start.wait()
                return worker.mark_external_request_started(
                    db,
                    lease,
                    now=marker_at,
                )

        with (
            patch.object(
                worker,
                "get_media_storage_dir",
                return_value=self.media_directory,
            ),
            patch.object(
                worker,
                "get_facebook_page_access_token",
                return_value="test-page-token",
            ),
        ):
            with ThreadPoolExecutor(max_workers=2) as executor:
                results = list(executor.map(mark, (stale_lease, current_lease)))

        self.assertCountEqual(results, (False, True))
        with self.session_factory() as db:
            job = db.get(FacebookVideoJob, post_id)
            self.assertEqual(job.state, "processing")
            self.assertEqual(job.phase, "submitting")
            self.assertEqual(
                worker._utc_datetime(job.external_request_started_at),
                marker_at,
            )
            self.assertEqual(job.worker_lease_owner, "worker-current")
            self.assertEqual(job.lease_generation, current_lease.generation)

    def test_same_lease_concurrent_marker_attempts_commit_once(self):
        post_id = self._create_job(with_media_file=True)
        claimed_at = datetime.now(timezone.utc)
        with self.session_factory() as db:
            lease = worker.claim_next_job(
                db,
                "worker-shared-lease",
                lease_seconds=60,
                now=claimed_at,
            )

        marker_at = claimed_at + timedelta(seconds=1)
        start = threading.Barrier(2)
        original_load_claimed_job = worker._load_claimed_job
        loaded_jobs = []

        def synchronized_load_claimed_job(db, current_lease, *, now):
            job = original_load_claimed_job(db, current_lease, now=now)
            if job is not None:
                loaded_jobs.append((job.state, job.phase, job.external_request_started_at))
                start.wait(timeout=15)
            return job

        def mark():
            with self.session_factory() as db:
                return worker.mark_external_request_started(
                    db,
                    lease,
                    now=marker_at,
                )

        with (
            patch.object(
                worker,
                "_load_claimed_job",
                side_effect=synchronized_load_claimed_job,
            ),
            patch.object(
                worker,
                "get_media_storage_dir",
                return_value=self.media_directory,
            ),
            patch.object(
                worker,
                "get_facebook_page_access_token",
                return_value="test-page-token",
            ),
        ):
            with ThreadPoolExecutor(max_workers=2) as executor:
                results = list(executor.map(lambda _: mark(), range(2)))

        self.assertEqual(loaded_jobs, [("queued", "preflight", None)] * 2)
        self.assertCountEqual(results, (False, True))
        with self.session_factory() as db:
            job = db.get(FacebookVideoJob, post_id)
            self.assertEqual(job.state, "processing")
            self.assertEqual(job.phase, "submitting")
            self.assertEqual(
                worker._utc_datetime(job.external_request_started_at),
                marker_at,
            )
            self.assertEqual(job.worker_lease_owner, lease.worker_id)
            self.assertEqual(job.lease_generation, lease.generation)

    def test_postgres_marker_commit_failure_rolls_back_and_allows_retry(self):
        post_id = self._create_job(with_media_file=True)
        claimed_at = datetime.now(timezone.utc)
        with self.session_factory() as db:
            lease = worker.claim_next_job(
                db,
                "worker-commit-retry",
                lease_seconds=60,
                now=claimed_at,
            )

        quoted_schema = '"{}"'.format(self.schema)
        with self.engine.begin() as connection:
            connection.exec_driver_sql(
                f"""
                CREATE FUNCTION {quoted_schema}.fail_marker_commit_for_test()
                RETURNS trigger
                LANGUAGE plpgsql
                AS $$
                BEGIN
                    IF NEW.external_request_started_at IS NOT NULL
                       AND current_setting(
                           'test.fail_external_request_marker',
                           true
                       ) = 'on'
                    THEN
                        RAISE EXCEPTION 'Injected marker commit failure.';
                    END IF;
                    RETURN NULL;
                END;
                $$;
                """
            )
            connection.exec_driver_sql(
                f"""
                CREATE CONSTRAINT TRIGGER
                    trg_test_fail_marker_commit
                AFTER UPDATE ON {quoted_schema}.facebook_video_jobs
                DEFERRABLE INITIALLY DEFERRED
                FOR EACH ROW
                EXECUTE FUNCTION
                    {quoted_schema}.fail_marker_commit_for_test();
                """
            )

        failed_marker_at = claimed_at + timedelta(seconds=1)
        with (
            patch.object(
                worker,
                "get_media_storage_dir",
                return_value=self.media_directory,
            ),
            patch.object(
                worker,
                "get_facebook_page_access_token",
                return_value="test-page-token",
            ),
            self.session_factory() as db,
        ):
            db.connection().exec_driver_sql(
                "SET LOCAL test.fail_external_request_marker = 'on'"
            )
            with self.assertRaises(worker.WorkerDatabaseError):
                worker.mark_external_request_started(
                    db,
                    lease,
                    now=failed_marker_at,
                )

        with self.session_factory() as db:
            job = db.get(FacebookVideoJob, post_id)
            self.assertEqual(job.state, "queued")
            self.assertEqual(job.phase, "preflight")
            self.assertIsNone(job.external_request_started_at)
            self.assertEqual(job.worker_lease_owner, lease.worker_id)
            self.assertEqual(job.lease_generation, lease.generation)

        retry_marker_at = failed_marker_at + timedelta(seconds=1)
        with (
            patch.object(
                worker,
                "get_media_storage_dir",
                return_value=self.media_directory,
            ),
            patch.object(
                worker,
                "get_facebook_page_access_token",
                return_value="test-page-token",
            ),
            self.session_factory() as db,
        ):
            self.assertTrue(
                worker.mark_external_request_started(
                    db,
                    lease,
                    now=retry_marker_at,
                )
            )

        with self.session_factory() as db:
            job = db.get(FacebookVideoJob, post_id)
            self.assertEqual(job.state, "processing")
            self.assertEqual(job.phase, "submitting")
            self.assertEqual(
                worker._utc_datetime(job.external_request_started_at),
                retry_marker_at,
            )

    def test_video_id_and_phase_transition_commit_atomically_with_triggers(self):
        post_id = self._create_job()
        lease, binding = self._start_submission(post_id)

        outcome = worker.persist_submitted_video_id(
            self.session_factory,
            lease,
            owner_user_id=binding[0],
            facebook_page_id=binding[1],
            media_asset_id=binding[2],
            video_id="postgres-video-id",
        )

        self.assertEqual(outcome, "persisted")
        with self.session_factory() as db:
            post = db.get(Post, post_id)
            job = db.get(FacebookVideoJob, post_id)
            self.assertEqual(post.facebook_video_id, "postgres-video-id")
            self.assertEqual(job.state, "processing")
            self.assertEqual(job.phase, "processing")
            self.assertIsNotNone(job.external_request_started_at)
            self.assertIsNone(job.worker_lease_owner)
            self.assertIsNone(job.worker_lease_expires_at)
            self.assertIsNotNone(job.next_poll_at)
            next_poll_at = worker._utc_datetime(job.next_poll_at)

        recovery = worker.run_once(
            self.session_factory,
            "polling-disabled-recovery",
            enabled=True,
            now=next_poll_at + timedelta(seconds=1),
        )
        self.assertEqual(recovery.outcome, "polling_disabled")
        with self.session_factory() as db:
            self.assertEqual(
                db.get(Post, post_id).facebook_video_id,
                "postgres-video-id",
            )

    def test_video_id_transaction_failure_rolls_back_before_reconciliation(self):
        post_id = self._create_job()
        lease, binding = self._start_submission(post_id)

        def fail_commit(_db):
            raise SQLAlchemyError("injected post and phase transaction failure")

        with patch.object(Session, "commit", new=fail_commit):
            with self.assertRaises(worker.WorkerDatabaseError):
                worker.persist_submitted_video_id(
                    self.session_factory,
                    lease,
                    owner_user_id=binding[0],
                    facebook_page_id=binding[1],
                    media_asset_id=binding[2],
                    video_id="uncommitted-video-id",
                )

        with self.session_factory() as db:
            self.assertIsNone(db.get(Post, post_id).facebook_video_id)
            job = db.get(FacebookVideoJob, post_id)
            self.assertEqual(job.state, "processing")
            self.assertEqual(job.phase, "submitting")
            self.assertIsNotNone(job.external_request_started_at)
            self.assertEqual(job.worker_lease_owner, lease.worker_id)
            self.assertTrue(
                worker._set_reconciliation_required(
                    db,
                    lease,
                    now=datetime.now(timezone.utc),
                )
            )

        with self.session_factory() as db:
            job = db.get(FacebookVideoJob, post_id)
            self.assertEqual(job.state, "reconciliation_required")
            self.assertIsNone(db.get(Post, post_id).facebook_video_id)

    def test_video_id_persistence_rejects_expired_or_reclaimed_lease(self):
        post_id = self._create_job()
        lease, binding = self._start_submission(post_id, worker_id="stale-id-worker")
        reclaimed_at = lease.expires_at + timedelta(seconds=1)
        with self.session_factory() as db:
            replacement = worker.claim_next_job(
                db,
                "current-id-worker",
                now=reclaimed_at,
            )
        self.assertEqual(replacement.generation, lease.generation + 1)

        outcome = worker.persist_submitted_video_id(
            self.session_factory,
            lease,
            owner_user_id=binding[0],
            facebook_page_id=binding[1],
            media_asset_id=binding[2],
            video_id="stale-video-id",
            now=reclaimed_at,
        )

        self.assertEqual(outcome, "stale")
        with self.session_factory() as db:
            job = db.get(FacebookVideoJob, post_id)
            self.assertEqual(job.worker_lease_owner, replacement.worker_id)
            self.assertEqual(job.lease_generation, replacement.generation)
            self.assertEqual(job.phase, "submitting")
            self.assertIsNone(db.get(Post, post_id).facebook_video_id)

    def test_concurrent_video_id_updates_are_lease_fenced(self):
        post_id = self._create_job()
        lease, binding = self._start_submission(post_id)
        start = threading.Barrier(2)

        def persist(video_id):
            with self.session_factory() as db:
                start.wait(timeout=15)
            return worker.persist_submitted_video_id(
                self.session_factory,
                lease,
                owner_user_id=binding[0],
                facebook_page_id=binding[1],
                media_asset_id=binding[2],
                video_id=video_id,
            )

        with ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = list(
                executor.map(persist, ("concurrent-video-one", "concurrent-video-two"))
            )

        self.assertCountEqual(outcomes, ("persisted", "stale"))
        with self.session_factory() as db:
            post = db.get(Post, post_id)
            job = db.get(FacebookVideoJob, post_id)
            self.assertIn(
                post.facebook_video_id,
                ("concurrent-video-one", "concurrent-video-two"),
            )
            self.assertEqual(job.phase, "processing")
            self.assertIsNone(job.worker_lease_owner)

    def test_verified_publication_commits_with_postgres_triggers(self):
        post_id, lease, binding, video_id, now = self._create_poll_lease()
        post_id_value = binding[1] + "_123456789"
        permalink = "https://www.facebook.com/{}/posts/123456789".format(
            binding[1]
        )
        result = worker._persist_verified_publication(
            self.session_factory,
            lease,
            owner_user_id=binding[0],
            facebook_page_id=binding[1],
            media_asset_id=binding[2],
            video_id=video_id,
            facebook_post_id=post_id_value,
            permalink=permalink,
            now=now,
        )
        self.assertEqual(result, "published")
        with self.session_factory() as db:
            post = db.get(Post, post_id)
            job = db.get(FacebookVideoJob, post_id)
            self.assertEqual(post.facebook_video_id, video_id)
            self.assertEqual(post.facebook_post_id, post_id_value)
            self.assertEqual(post.facebook_permalink, permalink)
            self.assertEqual(post.status, "published")
            self.assertEqual(job.state, "published")
            self.assertEqual(job.phase, "complete")
            self.assertIsNotNone(job.meta_publish_verified_at)

    def test_stale_postgres_poll_lease_cannot_publish(self):
        post_id, lease, binding, video_id, now = self._create_poll_lease()
        with self.session_factory() as db:
            job = db.get(FacebookVideoJob, post_id)
            job.worker_lease_expires_at = now - timedelta(seconds=1)
            db.commit()
        with self.session_factory() as db:
            replacement = worker.claim_next_job(
                db,
                "replacement-verifier",
                now=now,
            )
        self.assertIsNotNone(replacement)
        result = worker._persist_verified_publication(
            self.session_factory,
            lease,
            owner_user_id=binding[0],
            facebook_page_id=binding[1],
            media_asset_id=binding[2],
            video_id=video_id,
            facebook_post_id=binding[1] + "_123456789",
            permalink="https://www.facebook.com/{}/posts/123456789".format(
                binding[1]
            ),
            now=now,
        )
        self.assertEqual(result, "stale")
        with self.session_factory() as db:
            self.assertEqual(db.get(Post, post_id).status, "pending")
            self.assertEqual(db.get(FacebookVideoJob, post_id).state, "processing")

    def test_verified_publication_transaction_failure_rolls_back_both_rows(self):
        post_id, lease, binding, video_id, now = self._create_poll_lease()
        original_commit = Session.commit

        def fail_commit(_db):
            raise SQLAlchemyError("simulated publication commit failure")

        with patch.object(Session, "commit", fail_commit):
            with self.assertRaises(worker.WorkerDatabaseError):
                worker._persist_verified_publication(
                    self.session_factory,
                    lease,
                    owner_user_id=binding[0],
                    facebook_page_id=binding[1],
                    media_asset_id=binding[2],
                    video_id=video_id,
                    facebook_post_id=binding[1] + "_123456789",
                    permalink=(
                        "https://www.facebook.com/{}/posts/123456789".format(
                            binding[1]
                        )
                    ),
                    now=now,
                )
        self.assertIsNotNone(original_commit)
        with self.session_factory() as db:
            post = db.get(Post, post_id)
            job = db.get(FacebookVideoJob, post_id)
            self.assertEqual(post.status, "pending")
            self.assertIsNone(post.facebook_post_id)
            self.assertEqual(job.state, "processing")
            self.assertEqual(job.worker_lease_owner, lease.worker_id)

    def test_terminal_jobs_cannot_reopen_and_invalid_transitions_are_rejected(self):
        failed_post_id = self._create_job()
        now = datetime.now(timezone.utc)
        with self.session_factory() as db:
            lease = worker.claim_next_job(db, "worker-one", now=now)
            self.assertTrue(
                worker._set_failed(
                    db,
                    lease,
                    "invalid_media",
                    "The registered video file is invalid.",
                    now=now + timedelta(seconds=1),
                )
            )

        with self.session_factory() as db:
            failed_job = db.get(FacebookVideoJob, failed_post_id)
            self.assertEqual(failed_job.state, "failed")
            failed_job.state = "queued"
            with self.assertRaises(SQLAlchemyError):
                db.commit()
            db.rollback()
            failed_job = db.get(FacebookVideoJob, failed_post_id)
            self.assertEqual(failed_job.state, "failed")

        invalid_post_id = self._create_job()
        with self.session_factory() as db:
            invalid_job = db.get(FacebookVideoJob, invalid_post_id)
            invalid_job.state = "published"
            with self.assertRaises(SQLAlchemyError):
                db.commit()
            db.rollback()
            invalid_job = db.get(FacebookVideoJob, invalid_post_id)
            self.assertEqual(invalid_job.state, "queued")


if __name__ == "__main__":
    unittest.main()
