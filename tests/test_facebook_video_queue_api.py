import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import authentication
import facebook_publishing
import facebook_oauth
import main
from authentication import AuthenticatedUser
from database import Base
from facebook_oauth import FacebookProfile
from models import (
    BackendSessionRecord,
    FacebookPageCredential,
    FacebookVideoJob,
    MediaAsset,
    Post,
    User,
)


OWNER_ID = "00000000-0000-4000-8000-000000000004"
OTHER_OWNER_ID = "00000000-0000-4000-8000-000000000005"
OWNER = AuthenticatedUser(
    user_id="test-owner",
    user_name="Owner",
    internal_user_id=OWNER_ID,
)
OTHER_OWNER = AuthenticatedUser(
    user_id="test-other-owner",
    user_name="Other owner",
    internal_user_id=OTHER_OWNER_ID,
)
PUBLISH_KEY = "isolated-test-publish-key"
SIGNING_KEY = "isolated-test-signing-key-with-at-least-32-bytes"


class FacebookVideoQueueApiTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(self.engine)
        self.session_factory = sessionmaker(bind=self.engine)
        self.db = self.session_factory()
        self.db.add_all((User(id=OWNER_ID), User(id=OTHER_OWNER_ID)))
        self.db.add_all(
            (
                FacebookPageCredential(
                    internal_user_id=OWNER_ID,
                    page_id="owner-page",
                    is_active=True,
                    encrypted_access_token=b"test-encrypted-token",
                    encryption_key_version=1,
                ),
                FacebookPageCredential(
                    internal_user_id=OTHER_OWNER_ID,
                    page_id="other-page",
                    is_active=True,
                    encrypted_access_token=b"test-encrypted-token",
                    encryption_key_version=1,
                ),
            )
        )
        self.asset = self.create_asset(OWNER_ID)
        self.post = self.create_post(OWNER_ID, self.asset)
        self.db.commit()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def create_asset(
        self,
        owner_id,
        *,
        media_type="video",
        mime_type="video/mp4",
    ):
        asset = MediaAsset(
            owner_user_id=owner_id,
            storage_key="{}.mp4".format(uuid4().hex),
            media_type=media_type,
            mime_type=mime_type,
            file_size=4096,
            sha256_hex="a" * 64,
        )
        self.db.add(asset)
        self.db.flush()
        return asset

    def create_post(self, owner_id, asset, *, media_type="video", platform="facebook"):
        page_id = "owner-page" if owner_id == OWNER_ID else "other-page"
        post = Post(
            owner_user_id=owner_id,
            facebook_page_id=page_id,
            media_asset_id=asset.id if asset is not None else None,
            media_type=media_type,
            platform=platform,
            status="pending",
        )
        self.db.add(post)
        self.db.flush()
        return post

    def queue(self, post_id=None, *, user=OWNER, db=None, key=PUBLISH_KEY):
        return main.queue_facebook_video_post(
            self.post.id if post_id is None else post_id,
            self.db if db is None else db,
            key,
            user,
        )

    def call_with_test_credentials(self, *args, **kwargs):
        with (
            patch.object(
                main,
                "get_facebook_publish_api_key",
                return_value=PUBLISH_KEY,
            ),
            patch.object(
                main,
                "get_facebook_page_access_token",
                return_value="test-page-token",
            ),
        ):
            return self.queue(*args, **kwargs)

    def test_queue_persists_preflight_job_without_submitting_video(self):
        with (
            patch.object(
                main,
                "get_facebook_publish_api_key",
                return_value=PUBLISH_KEY,
            ),
            patch.object(
                main,
                "get_facebook_page_access_token",
                return_value="test-page-token",
            ),
            patch.object(main, "publish_page_photo") as publish_photo,
            patch.object(facebook_publishing, "publish_page_video") as publish_video,
        ):
            response = self.queue()

        job = self.db.get(FacebookVideoJob, self.post.id)
        self.assertEqual(response["state"], "queued")
        self.assertEqual(response["phase"], "preflight")
        self.assertEqual(job.state, "queued")
        self.assertEqual(job.phase, "preflight")
        self.assertIsNone(job.external_request_started_at)
        self.assertIsNone(self.post.facebook_video_id)
        self.assertIsNone(self.post.facebook_post_id)
        publish_photo.assert_not_called()
        publish_video.assert_not_called()

    def test_repeated_queue_request_returns_same_active_job(self):
        first = self.call_with_test_credentials()
        second = self.call_with_test_credentials()

        self.assertEqual(first["post_id"], second["post_id"])
        self.assertEqual(
            self.db.scalar(select(FacebookVideoJob.post_id)),
            self.post.id,
        )

    def test_terminal_job_cannot_be_reopened(self):
        job = FacebookVideoJob(
            post_id=self.post.id,
            owner_user_id=OWNER_ID,
            facebook_page_id="owner-page",
            media_asset_id=self.asset.id,
            platform="facebook",
            media_type="video",
            state="failed",
            phase="preflight",
        )
        self.db.add(job)
        self.db.commit()

        with patch.object(
            main,
            "get_facebook_publish_api_key",
            return_value=PUBLISH_KEY,
        ):
            with self.assertRaises(HTTPException) as raised:
                self.queue()

        self.assertEqual(raised.exception.status_code, 409)
        self.db.refresh(job)
        self.assertEqual(job.state, "failed")

    def test_foreign_or_missing_media_assets_are_not_disclosed(self):
        foreign_asset = self.create_asset(OTHER_OWNER_ID)
        foreign_asset_post = self.create_post(OWNER_ID, foreign_asset)
        missing_asset_post = self.create_post(
            OWNER_ID,
            None,
        )
        missing_asset_post.media_asset_id = str(uuid4())
        self.db.commit()

        with (
            patch.object(
                main,
                "get_facebook_publish_api_key",
                return_value=PUBLISH_KEY,
            ),
            patch.object(
                main,
                "get_facebook_page_access_token",
                return_value="test-page-token",
            ),
        ):
            for post in (foreign_asset_post, missing_asset_post):
                with self.subTest(post_id=post.id):
                    with self.assertRaises(HTTPException) as raised:
                        self.queue(post.id)
                    self.assertEqual(raised.exception.status_code, 404)

    def test_media_type_mismatch_is_rejected(self):
        image_asset = self.create_asset(
            OWNER_ID,
            media_type="image",
            mime_type="image/jpeg",
        )
        video_post = self.create_post(OWNER_ID, image_asset)
        self.db.commit()

        with (
            patch.object(
                main,
                "get_facebook_publish_api_key",
                return_value=PUBLISH_KEY,
            ),
            patch.object(
                main,
                "get_facebook_page_access_token",
                return_value="test-page-token",
            ),
        ):
            with self.assertRaises(HTTPException) as raised:
                self.queue(video_post.id)

        self.assertEqual(raised.exception.status_code, 409)

    def test_foreign_post_returns_not_found(self):
        foreign_asset = self.create_asset(OTHER_OWNER_ID)
        foreign_post = self.create_post(OTHER_OWNER_ID, foreign_asset)
        self.db.commit()

        with patch.object(
            main,
            "get_facebook_publish_api_key",
            return_value=PUBLISH_KEY,
        ):
            with self.assertRaises(HTTPException) as raised:
                self.queue(foreign_post.id, user=OWNER)

        self.assertEqual(raised.exception.status_code, 404)

    def test_wrong_publish_key_does_not_create_a_job(self):
        with (
            patch.object(
                main,
                "get_facebook_publish_api_key",
                return_value=PUBLISH_KEY,
            ),
            patch.object(main, "get_facebook_page_access_token") as token_lookup,
        ):
            with self.assertRaises(HTTPException) as raised:
                self.queue(key="invalid-key")

        self.assertEqual(raised.exception.status_code, 401)
        token_lookup.assert_not_called()
        self.assertIsNone(self.db.get(FacebookVideoJob, self.post.id))

    def test_inactive_or_expired_page_credentials_prevent_enqueue(self):
        credential = self.db.scalar(
            select(FacebookPageCredential).where(
                FacebookPageCredential.internal_user_id == OWNER_ID,
                FacebookPageCredential.page_id == "owner-page",
            )
        )
        encrypted_token = credential.encrypted_access_token
        credential.is_active = False
        credential.encrypted_access_token = None
        self.db.commit()

        with (
            patch.object(
                main,
                "get_facebook_publish_api_key",
                return_value=PUBLISH_KEY,
            ),
            patch.object(main, "get_facebook_page_access_token") as token_lookup,
        ):
            with self.assertRaises(HTTPException) as inactive:
                self.queue()
        self.assertEqual(inactive.exception.status_code, 409)
        token_lookup.assert_not_called()
        self.assertIsNone(self.db.get(FacebookVideoJob, self.post.id))

        credential.is_active = True
        credential.encrypted_access_token = encrypted_token
        credential.token_expires_at = datetime(2000, 1, 1, tzinfo=timezone.utc)
        self.db.commit()
        with (
            patch.object(
                main,
                "get_facebook_publish_api_key",
                return_value=PUBLISH_KEY,
            ),
            patch.object(main, "get_facebook_page_access_token") as token_lookup,
        ):
            with self.assertRaises(HTTPException) as expired:
                self.queue()
        self.assertEqual(expired.exception.status_code, 503)
        token_lookup.assert_not_called()
        self.assertIsNone(self.db.get(FacebookVideoJob, self.post.id))

    def test_page_connection_must_belong_to_authenticated_post_owner(self):
        self.post.facebook_page_id = "other-page"
        self.db.commit()
        with patch.object(
            main,
            "get_facebook_publish_api_key",
            return_value=PUBLISH_KEY,
        ):
            with self.assertRaises(HTTPException) as raised:
                self.queue()
        self.assertEqual(raised.exception.status_code, 404)
        self.assertIsNone(self.db.get(FacebookVideoJob, self.post.id))

    def test_database_commit_failure_does_not_return_a_queued_response(self):
        with (
            patch.object(
                main,
                "get_facebook_publish_api_key",
                return_value=PUBLISH_KEY,
            ),
            patch.object(
                main,
                "get_facebook_page_access_token",
                return_value="test-page-token",
            ),
            patch.object(
                self.db,
                "commit",
                side_effect=SQLAlchemyError("write failed"),
            ),
        ):
            with self.assertRaises(HTTPException) as raised:
                self.queue()

        self.assertEqual(raised.exception.status_code, 503)
        self.assertIsNone(self.db.get(FacebookVideoJob, self.post.id))

    def test_status_is_owner_scoped_and_omits_error_details(self):
        self.call_with_test_credentials()
        job = self.db.get(FacebookVideoJob, self.post.id)
        job.error_code = "raw-meta-code"
        job.error_message = "raw Meta error containing sensitive details"
        self.db.commit()

        status = main.get_facebook_video_job_status(self.post.id, self.db, OWNER)
        self.assertEqual(status["state"], "queued")
        self.assertNotIn("error_code", status)
        self.assertNotIn("error_message", status)
        self.assertNotIn("sensitive details", str(status))
        self.assertIsNone(status["facebook_post_id"])
        self.assertIsNone(status["facebook_permalink"])

        with self.assertRaises(HTTPException) as raised:
            main.get_facebook_video_job_status(self.post.id, self.db, OTHER_OWNER)
        self.assertEqual(raised.exception.status_code, 404)

    def test_http_authentication_csrf_and_owner_scoped_status(self):
        owner_session = self.create_backend_session(OWNER_ID, "owner")
        other_session = self.create_backend_session(OTHER_OWNER_ID, "other")
        previous_override = main.app.dependency_overrides.get(main.get_db)

        def test_db_dependency():
            with self.session_factory() as db:
                yield db

        main.app.dependency_overrides[main.get_db] = test_db_dependency
        try:
            with (
                patch.object(authentication, "SessionLocal", self.session_factory),
                patch.object(
                    facebook_oauth,
                    "get_backend_session_signing_key",
                    return_value=SIGNING_KEY,
                ),
                patch.object(
                    main,
                    "get_facebook_publish_api_key",
                    return_value=PUBLISH_KEY,
                ),
                patch.object(
                    main,
                    "get_facebook_page_access_token",
                    return_value="test-page-token",
                ),
                TestClient(main.app, base_url="https://testserver") as client,
            ):
                publish_headers = {"X-Facebook-Publish-Key": PUBLISH_KEY}
                unauthenticated = client.post(
                    f"/posts/{self.post.id}/publish/facebook/video",
                    headers=publish_headers,
                )
                self.assertEqual(unauthenticated.status_code, 401)

                client.cookies.set(
                    facebook_oauth.BACKEND_SESSION_COOKIE,
                    owner_session[0],
                    path="/",
                )
                client.cookies.set(
                    facebook_oauth.BACKEND_CSRF_COOKIE,
                    owner_session[1],
                    path="/",
                )
                csrf_required = client.post(
                    f"/posts/{self.post.id}/publish/facebook/video",
                    headers=publish_headers,
                )
                self.assertEqual(csrf_required.status_code, 403)

                queued = client.post(
                    f"/posts/{self.post.id}/publish/facebook/video",
                    headers={
                        **publish_headers,
                        "X-CSRF-Token": owner_session[1],
                    },
                )
                self.assertEqual(queued.status_code, 202)
                self.assertEqual(queued.json()["state"], "queued")

                status = client.get(
                    f"/posts/{self.post.id}/publish/facebook/video"
                )
                self.assertEqual(status.status_code, 200)

                client.cookies.set(
                    facebook_oauth.BACKEND_SESSION_COOKIE,
                    other_session[0],
                    path="/",
                )
                client.cookies.set(
                    facebook_oauth.BACKEND_CSRF_COOKIE,
                    other_session[1],
                    path="/",
                )
                foreign_status = client.get(
                    f"/posts/{self.post.id}/publish/facebook/video"
                )
                self.assertEqual(foreign_status.status_code, 404)
        finally:
            if previous_override is None:
                main.app.dependency_overrides.pop(main.get_db, None)
            else:
                main.app.dependency_overrides[main.get_db] = previous_override

    def create_backend_session(self, internal_user_id, subject):
        profile = FacebookProfile(
            user_id=f"facebook:test-app:{subject}",
            user_name=subject,
            authority="test-app",
            subject=subject,
        )
        with patch.object(
            facebook_oauth,
            "get_backend_session_signing_key",
            return_value=SIGNING_KEY,
        ):
            session_token, csrf_token, session_id, expires_at = (
                facebook_oauth.create_backend_session(profile, internal_user_id)
            )
        self.db.add(
            BackendSessionRecord(
                session_id_hash=facebook_oauth.backend_session_id_hash(session_id),
                user_id=profile.user_id,
                internal_user_id=internal_user_id,
                expires_at=datetime.fromtimestamp(expires_at, timezone.utc),
            )
        )
        self.db.commit()
        return session_token, csrf_token

    def test_concurrent_queue_requests_create_one_job(self):
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "concurrent.sqlite"
            engine = create_engine(
                f"sqlite:///{database_path}",
                connect_args={"check_same_thread": False, "timeout": 20},
            )
            with engine.connect() as connection:
                connection.exec_driver_sql("PRAGMA journal_mode=WAL")
            Base.metadata.create_all(engine)
            session_factory = sessionmaker(bind=engine)
            with session_factory() as seed:
                seed.add(User(id=OWNER_ID))
                seed.add(
                    FacebookPageCredential(
                        internal_user_id=OWNER_ID,
                        page_id="owner-page",
                        is_active=True,
                        encrypted_access_token=b"test-encrypted-token",
                        encryption_key_version=1,
                    )
                )
                asset = MediaAsset(
                    owner_user_id=OWNER_ID,
                    storage_key="{}.mp4".format(uuid4().hex),
                    media_type="video",
                    mime_type="video/mp4",
                    file_size=4096,
                    sha256_hex="b" * 64,
                )
                seed.add(asset)
                seed.flush()
                post = Post(
                    owner_user_id=OWNER_ID,
                    facebook_page_id="owner-page",
                    media_asset_id=asset.id,
                    media_type="video",
                    platform="facebook",
                    status="pending",
                )
                seed.add(post)
                seed.commit()
                post_id = post.id

            barrier = threading.Barrier(2)

            def enqueue_from_separate_session():
                with session_factory() as db:
                    barrier.wait()
                    return main.queue_facebook_video_post(
                        post_id,
                        db,
                        PUBLISH_KEY,
                        OWNER,
                    )

            try:
                with (
                    patch.object(
                        main,
                        "get_facebook_publish_api_key",
                        return_value=PUBLISH_KEY,
                    ),
                    patch.object(
                        main,
                        "get_facebook_page_access_token",
                        return_value="test-page-token",
                    ),
                    ThreadPoolExecutor(max_workers=2) as executor,
                ):
                    results = list(
                        executor.map(
                            lambda _index: enqueue_from_separate_session(),
                            range(2),
                        )
                    )

                self.assertEqual(
                    [result["state"] for result in results],
                    ["queued", "queued"],
                )
                with session_factory() as db:
                    jobs = db.scalars(select(FacebookVideoJob)).all()
                    self.assertEqual(len(jobs), 1)
                    self.assertEqual(jobs[0].post_id, post_id)
            finally:
                engine.dispose()


if __name__ == "__main__":
    unittest.main()
