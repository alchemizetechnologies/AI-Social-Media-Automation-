import hashlib
import io
import json
import os
import tempfile
import unittest
from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import ANY, Mock, call, patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs
from uuid import uuid4

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import facebook_video_submission as submission
import facebook_video_worker as worker
from database import Base
from facebook_publishing import FacebookInputError, validate_facebook_video_url
from models import (
    FacebookPageCredential,
    FacebookVideoJob,
    MediaAsset,
    Post,
    User,
)


OWNER_ID = "00000000-0000-4000-8000-000000000221"
OTHER_OWNER_ID = "00000000-0000-4000-8000-000000000222"
PAGE_ID = "owner-page"
OTHER_PAGE_ID = "other-owner-page"
PAGE_TOKEN = "owner-a-secret-page-token"
SIGNING_SECRET = "test-video-signing-secret-that-is-long-enough"
MEDIA_CONTENT = (
    b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2"
    b"\x00\x00\x00\x20mdatregistered-video-content"
)


class FakeResponse:
    def __init__(self, payload, status=200):
        self.status = status
        self.payload = (
            payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        )

    def read(self, size=-1):
        return self.payload if size < 0 else self.payload[:size]

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False


class FacebookVideoSubmissionTests(unittest.TestCase):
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
        self.environment_patch = patch.dict(
            os.environ,
            {
                "PUBLIC_MEDIA_BASE_URL": "https://media.example",
                "FACEBOOK_VIDEO_MEDIA_SIGNING_SECRET": SIGNING_SECRET,
            },
        )
        self.environment_patch.start()
        with self.session_factory() as db:
            db.add_all((User(id=OWNER_ID), User(id=OTHER_OWNER_ID)))
            db.add_all(
                (
                    FacebookPageCredential(
                        internal_user_id=OWNER_ID,
                        page_id=PAGE_ID,
                        is_active=True,
                        encrypted_access_token=b"owner-a-ciphertext",
                        encryption_key_version=1,
                    ),
                    FacebookPageCredential(
                        internal_user_id=OTHER_OWNER_ID,
                        page_id=OTHER_PAGE_ID,
                        is_active=True,
                        encrypted_access_token=b"owner-b-ciphertext",
                        encryption_key_version=1,
                    ),
                )
            )
            db.flush()
            self.asset, self.media_path = self._create_asset(db, OWNER_ID)
            self.post = Post(
                owner_user_id=OWNER_ID,
                facebook_page_id=PAGE_ID,
                media_asset_id=self.asset.id,
                media_type="video",
                platform="facebook",
                status="pending",
                caption="A safe test caption",
            )
            db.add(self.post)
            db.flush()
            db.add(
                FacebookVideoJob(
                    post_id=self.post.id,
                    owner_user_id=OWNER_ID,
                    facebook_page_id=PAGE_ID,
                    media_asset_id=self.asset.id,
                    platform="facebook",
                    media_type="video",
                    state="queued",
                    phase="preflight",
                )
            )
            db.commit()

    def tearDown(self):
        self.environment_patch.stop()
        self.engine.dispose()
        self.temporary_directory.cleanup()

    def _create_asset(self, db, owner_id):
        storage_key = "{}.mp4".format(uuid4().hex)
        media_path = self.media_directory / storage_key
        media_path.write_bytes(MEDIA_CONTENT)
        asset = MediaAsset(
            owner_user_id=owner_id,
            storage_key=storage_key,
            media_type="video",
            mime_type="video/mp4",
            file_size=len(MEDIA_CONTENT),
            sha256_hex=hashlib.sha256(MEDIA_CONTENT).hexdigest(),
        )
        db.add(asset)
        db.flush()
        return asset, media_path

    def _create_extra_post_job(self):
        with self.session_factory() as db:
            asset, _media_path = self._create_asset(db, OWNER_ID)
            post = Post(
                owner_user_id=OWNER_ID,
                facebook_page_id=PAGE_ID,
                media_asset_id=asset.id,
                media_type="video",
                platform="facebook",
                status="pending",
                caption="A safe test caption",
            )
            db.add(post)
            db.flush()
            db.add(
                FacebookVideoJob(
                    post_id=post.id,
                    owner_user_id=OWNER_ID,
                    facebook_page_id=PAGE_ID,
                    media_asset_id=asset.id,
                    platform="facebook",
                    media_type="video",
                    state="queued",
                    phase="preflight",
                )
            )
            db.commit()
            return post.id

    def _commit_marker_and_get_authorization(self, post_id=None):
        post_id = self.post.id if post_id is None else post_id
        claimed_at = datetime.now(timezone.utc)
        with self.session_factory() as db:
            job = db.get(FacebookVideoJob, post_id)
            lease = worker.claim_next_job(
                db,
                "submission-test-worker",
                now=claimed_at,
            )
            self.assertEqual(lease.post_id, post_id)
            binding = (
                job.owner_user_id,
                job.facebook_page_id,
                job.media_asset_id,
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
                return_value=PAGE_TOKEN,
            ),
            self.session_factory() as db,
        ):
            self.assertTrue(
                worker.mark_external_request_started(
                    db,
                    lease,
                    now=claimed_at + timedelta(seconds=1),
                )
            )

        return submission._issue_committed_external_request_authorization(
            post_id=post_id,
            owner_user_id=binding[0],
            facebook_page_id=binding[1],
            media_asset_id=binding[2],
            worker_id=lease.worker_id,
            lease_generation=lease.generation,
        )

    def _run_submission(self, authorization, opener, token_lookup=None):
        token_lookup = token_lookup or (
            lambda db, owner_id, page_id: PAGE_TOKEN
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
                side_effect=token_lookup,
            ) as worker_token_lookup,
            patch.object(
                submission,
                "get_facebook_page_access_token",
                side_effect=token_lookup,
            ) as submission_token_lookup,
            patch.object(
                submission,
                "get_facebook_graph_api_version",
                return_value="v27.0",
            ),
            patch.object(submission, "build_opener", return_value=opener) as opener_factory,
        ):
            result = submission.submit_authorized_facebook_video(
                self.session_factory,
                authorization,
            )
        return (
            result,
            worker_token_lookup,
            submission_token_lookup,
            opener_factory,
        )

    def test_submit_releases_authorization_transaction_before_http(self):
        authorization = self._commit_marker_and_get_authorization()
        opener = Mock()
        sessions = []

        def lookup(db, *args):
            sessions.append(db)
            return PAGE_TOKEN

        def request(*args, **kwargs):
            self.assertTrue(sessions)
            self.assertFalse(any(db.in_transaction() for db in sessions))
            return FakeResponse({"id": "page-video-id"})

        opener.open.side_effect = request
        self._run_submission(authorization, opener, token_lookup=lookup)
        opener.open.assert_called_once()

    def test_success_uses_owner_page_and_signed_internal_delivery_url(self):
        authorization = self._commit_marker_and_get_authorization()
        opener = Mock()
        opener.open.return_value = FakeResponse({"id": "page-video-id"})
        expected_owner_lookup = Mock(return_value=PAGE_TOKEN)

        result, worker_lookup, submission_lookup, opener_factory = (
            self._run_submission(
                authorization,
                opener,
                token_lookup=expected_owner_lookup,
            )
        )

        request = opener.open.call_args.args[0]
        body = parse_qs(request.data.decode("utf-8"))
        delivery_url = body["file_url"][0]
        self.assertEqual(result.video_id, "page-video-id")
        self.assertEqual(
            request.full_url,
            "https://graph-video.facebook.com/v27.0/owner-page/videos",
        )
        self.assertEqual(body["access_token"], [PAGE_TOKEN])
        self.assertEqual(body["description"], ["A safe test caption"])
        self.assertEqual(body["published"], ["true"])
        self.assertTrue(
            delivery_url.startswith(
                "https://media.example/media/facebook-video/deliver?cap="
            )
        )
        self.assertNotIn(PAGE_TOKEN, request.full_url)
        self.assertNotIn("cap=", request.full_url)
        with self.assertRaises(FacebookInputError):
            validate_facebook_video_url(delivery_url)
        self.assertEqual(
            expected_owner_lookup.call_args_list,
            [
                call(ANY, OWNER_ID, PAGE_ID),
                call(ANY, OWNER_ID, PAGE_ID),
            ],
        )
        self.assertEqual(expected_owner_lookup.call_count, 2)
        self.assertEqual(opener.open.call_count, 1)
        redirect_handler = opener_factory.call_args.args[0]
        self.assertIsInstance(redirect_handler, submission._RejectRedirects)
        self.assertIsNone(
            redirect_handler.redirect_request(
                request,
                None,
                302,
                "Found",
                {},
                "https://attacker.example/",
            )
        )
        self.assertEqual(worker_lookup.call_count, 1)
        self.assertEqual(submission_lookup.call_count, 1)

    def test_authorization_owner_and_page_binding_are_immutable(self):
        authorization = self._commit_marker_and_get_authorization()
        with self.assertRaises(FrozenInstanceError):
            authorization.owner_user_id = OTHER_OWNER_ID
        with self.assertRaises(FrozenInstanceError):
            authorization.facebook_page_id = OTHER_PAGE_ID

    def test_persisted_marker_without_worker_receipt_cannot_submit(self):
        self._commit_marker_and_get_authorization()
        opener = Mock()
        with patch.object(
            submission,
            "build_opener",
            return_value=opener,
        ) as opener_factory:
            with self.assertRaises(
                submission.FacebookVideoSubmissionAuthorizationError
            ):
                submission.submit_authorized_facebook_video(
                    self.session_factory,
                    None,
                )
        opener_factory.assert_not_called()
        opener.open.assert_not_called()

    def test_receipt_allows_only_one_outbound_attempt(self):
        authorization = self._commit_marker_and_get_authorization()
        opener = Mock()
        opener.open.return_value = FakeResponse({"id": "page-video-id"})
        self._run_submission(authorization, opener)
        self.assertEqual(opener.open.call_count, 1)

        with patch.object(submission, "build_opener") as opener_factory:
            with self.assertRaises(
                submission.FacebookVideoSubmissionAuthorizationError
            ):
                submission.submit_authorized_facebook_video(
                    self.session_factory,
                    authorization,
                )
        opener_factory.assert_not_called()
        self.assertEqual(opener.open.call_count, 1)

    def test_expired_lease_blocks_submission(self):
        authorization = self._commit_marker_and_get_authorization()
        with self.session_factory() as db:
            job = db.get(FacebookVideoJob, self.post.id)
            job.worker_lease_expires_at = datetime.now(timezone.utc) - timedelta(
                seconds=1
            )
            db.commit()

        with (
            patch.object(
                worker,
                "get_media_storage_dir",
                return_value=self.media_directory,
            ),
            patch.object(submission, "build_opener") as opener_factory,
        ):
            with self.assertRaises(
                submission.FacebookVideoSubmissionAuthorizationError
            ):
                submission.submit_authorized_facebook_video(
                    self.session_factory,
                    authorization,
                )
        opener_factory.assert_not_called()

    def test_disconnected_owner_page_credential_blocks_submission(self):
        authorization = self._commit_marker_and_get_authorization()
        with self.session_factory() as db:
            credential = db.query(FacebookPageCredential).filter_by(
                internal_user_id=OWNER_ID,
                page_id=PAGE_ID,
            ).one()
            credential.is_active = False
            credential.encrypted_access_token = None
            db.commit()

        with (
            patch.object(
                worker,
                "get_media_storage_dir",
                return_value=self.media_directory,
            ),
            patch.object(
                worker,
                "get_facebook_page_access_token",
                return_value=PAGE_TOKEN,
            ),
            patch.object(submission, "build_opener") as opener_factory,
        ):
            with self.assertRaises(submission.FacebookVideoSubmissionError) as raised:
                submission.submit_authorized_facebook_video(
                    self.session_factory,
                    authorization,
                )
        self.assertTrue(raised.exception.uncertain)
        opener_factory.assert_not_called()

    def test_timeout_and_connection_failures_are_sanitized_and_not_retried(self):
        for index, transport_error in enumerate((
            TimeoutError(
                "response contained {} and {}".format(
                    PAGE_TOKEN,
                    "cap=private-signed-capability",
                )
            ),
            URLError("connection failed with {}".format(PAGE_TOKEN)),
        )):
            with self.subTest(error=type(transport_error).__name__):
                post_id = (
                    self.post.id
                    if index == 0
                    else self._create_extra_post_job()
                )
                authorization = self._commit_marker_and_get_authorization(post_id)
                opener = Mock()
                opener.open.side_effect = transport_error
                with self.assertRaises(
                    submission.FacebookVideoSubmissionError
                ) as raised:
                    self._run_submission(authorization, opener)
                self.assertTrue(raised.exception.uncertain)
                self.assertNotIn(PAGE_TOKEN, str(raised.exception))
                self.assertNotIn("private-signed-capability", str(raised.exception))
                self.assertEqual(opener.open.call_count, 1)

    def test_http_and_malformed_responses_are_sanitized(self):
        cases = (
            (
                HTTPError(
                    "https://graph-video.facebook.com/v27.0/owner-page/videos",
                    400,
                    "rejected",
                    {},
                    io.BytesIO(
                        "{} {}".format(
                            PAGE_TOKEN,
                            "cap=private-signed-capability",
                        ).encode()
                    ),
                ),
                "meta_http_rejected",
                False,
            ),
            (FakeResponse(b"not-json"), "meta_response_malformed", True),
            (FakeResponse({"error": {"message": PAGE_TOKEN}}), "meta_response_error", True),
            (FakeResponse({}), "meta_video_id_missing", True),
            (
                FakeResponse({"id": "invalid video id"}),
                "meta_video_id_missing",
                True,
            ),
        )
        for index, (fake_response, expected_code, uncertain) in enumerate(cases):
            with self.subTest(code=expected_code):
                post_id = (
                    self.post.id
                    if index == 0
                    else self._create_extra_post_job()
                )
                authorization = self._commit_marker_and_get_authorization(post_id)
                opener = Mock()
                opener.open.side_effect = (
                    fake_response
                    if isinstance(fake_response, HTTPError)
                    else None
                )
                if not isinstance(fake_response, HTTPError):
                    opener.open.return_value = fake_response
                with self.assertRaises(
                    submission.FacebookVideoSubmissionError
                ) as raised:
                    self._run_submission(authorization, opener)
                self.assertEqual(raised.exception.code, expected_code)
                self.assertEqual(raised.exception.uncertain, uncertain)
                self.assertNotIn(PAGE_TOKEN, str(raised.exception))
                self.assertNotIn("private-signed-capability", str(raised.exception))
                self.assertEqual(opener.open.call_count, 1)

    def test_redirect_is_rejected_without_following_it(self):
        authorization = self._commit_marker_and_get_authorization()
        redirect_error = HTTPError(
            "https://graph-video.facebook.com/v27.0/owner-page/videos",
            302,
            "redirect",
            {"Location": "https://attacker.example/collect"},
            io.BytesIO(b""),
        )
        opener = Mock()
        opener.open.side_effect = redirect_error

        with self.assertRaises(submission.FacebookVideoSubmissionError) as raised:
            self._run_submission(authorization, opener)

        self.assertEqual(raised.exception.code, "meta_http_uncertain")
        self.assertTrue(raised.exception.uncertain)
        self.assertEqual(opener.open.call_count, 1)


