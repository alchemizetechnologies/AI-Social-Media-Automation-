import io
import json
import unittest
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import facebook_video_verification as verification
from facebook_credentials import FacebookPageCredential
from models import Base, FacebookVideoJob, MediaAsset, Post, User


PAGE_ID = "123456789"
VIDEO_ID = "video_123456"
NOW = datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc)
POST_ID = PAGE_ID + "_987654321"
PERMALINK = "https://www.facebook.com/{}/posts/987654321".format(PAGE_ID)


class FakeResponse:
    def __init__(self, payload, status=200):
        self.status = status
        self.body = json.dumps(payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def read(self, size=-1):
        return self.body if size < 0 else self.body[:size]


class FakeOpener:
    def __init__(self, response, requests):
        self.response = response
        self.requests = requests

    def open(self, request, timeout):
        self.requests.append((request, timeout))
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


class FacebookVideoVerificationTests(unittest.TestCase):
    def setUp(self):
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
        self.owner_id = str(uuid4())
        self.foreign_owner_id = str(uuid4())
        self.page_id = PAGE_ID
        self.video_id = VIDEO_ID
        self.started_at = NOW - timedelta(minutes=2)
        with self.session_factory() as db:
            db.add_all(
                (
                    User(id=self.owner_id),
                    User(id=self.foreign_owner_id),
                )
            )
            self.credential = FacebookPageCredential(
                internal_user_id=self.owner_id,
                page_id=self.page_id,
                is_active=True,
                encrypted_access_token=b"encrypted-test-token",
                encryption_key_version=1,
            )
            self.asset = MediaAsset(
                owner_user_id=self.owner_id,
                storage_key=uuid4().hex + ".mp4",
                media_type="video",
                mime_type="video/mp4",
                file_size=4096,
                sha256_hex="a" * 64,
            )
            db.add_all((self.credential, self.asset))
            db.flush()
            self.post = Post(
                owner_user_id=self.owner_id,
                facebook_page_id=self.page_id,
                media_asset_id=self.asset.id,
                media_type="video",
                platform="facebook",
                status="pending",
                facebook_video_id=self.video_id,
            )
            db.add(self.post)
            db.flush()
            self.post_id = self.post.id
            self.job = FacebookVideoJob(
                post_id=self.post.id,
                owner_user_id=self.owner_id,
                facebook_page_id=self.page_id,
                media_asset_id=self.asset.id,
                platform="facebook",
                media_type="video",
                state="processing",
                phase="processing",
                external_request_started_at=self.started_at,
                worker_lease_owner="verification-worker",
                worker_lease_expires_at=NOW + timedelta(minutes=2),
                lease_generation=3,
                claim_count=4,
            )
            db.add(self.job)
            db.commit()
        from facebook_video_worker import JobLease

        self.lease = JobLease(
            self.post_id,
            "verification-worker",
            3,
            NOW + timedelta(minutes=2),
        )

    def tearDown(self):
        self.engine.dispose()

    @staticmethod
    def direct_payload(status=None, *, video_id=VIDEO_ID):
        payload = {
            "id": video_id,
            "created_time": "2026-12-03T10:00:00+0000",
            "description": "test",
        }
        if status is not None:
            payload["status"] = status
        return payload

    def feed_post(
        self,
        *,
        page_id=PAGE_ID,
        is_published=True,
        media_type="video",
        target_id=VIDEO_ID,
        post_id=POST_ID,
        permalink=PERMALINK,
    ):
        return {
            "id": post_id,
            "from": {"id": page_id, "name": "Page"},
            "is_published": is_published,
            "permalink_url": permalink,
            "created_time": "2026-12-03T10:00:00+0000",
            "attachments": {
                "data": [
                    {
                        "media_type": media_type,
                        "target": {"id": target_id},
                    }
                ]
            },
        }

    def run_verification(self, responses, *, page_id=PAGE_ID):
        requests = []
        with (
            patch.object(
                verification,
                "get_facebook_graph_api_version",
                return_value="v27.0",
            ),
            patch.object(
                verification,
                "get_facebook_page_access_token",
                return_value="private-page-token",
            ),
            patch.object(
                verification,
                "build_opener",
                side_effect=[
                    FakeOpener(response, requests) for response in responses
                ],
            ),
        ):
            result = verification.verify_authorized_facebook_video(
                self.session_factory,
                self.lease,
                now=NOW,
            )
        return result, requests

    def test_published_requires_matching_page_feed_evidence(self):
        direct = self.direct_payload(
            {
                "video_status": "ready",
                "processing_phase": {"status": "complete"},
                "publishing_phase": {"status": "complete"},
                "publish_status": "published",
            }
        )
        result, requests = self.run_verification(
            [FakeResponse(direct), FakeResponse({"data": [self.feed_post()]})]
        )

        self.assertEqual(result.outcome, "published")
        self.assertEqual(result.facebook_post_id, POST_ID)
        self.assertEqual(result.permalink, PERMALINK)
        self.assertEqual(len(requests), 2)
        self.assertEqual(
            requests[0][1],
            verification.FACEBOOK_VIDEO_VERIFICATION_TIMEOUT_SECONDS,
        )
        self.assertEqual(
            requests[0][0].full_url,
            "https://graph.facebook.com/v27.0/{}?fields={}".format(
                VIDEO_ID,
                "id%2Ccreated_time%2Cdescription%2Cpermalink_url%2Cstatus",
            ),
        )
        self.assertEqual(
            requests[1][0].get_header("Authorization"),
            "Bearer private-page-token",
        )
        self.assertNotIn("private-page-token", requests[1][0].full_url)
        self.assertEqual(
            requests[1][0].full_url.split("?")[1].split("&")[0],
            "fields=id%2Cfrom%2Cis_published%2Cpermalink_url%2Ccreated_time%2C"
            "attachments%7Bmedia_type%2Ctarget%7D",
        )

    def test_ready_status_without_feed_evidence_is_not_published(self):
        result, _requests = self.run_verification(
            [
                FakeResponse(
                    self.direct_payload({"video_status": "ready"})
                ),
                FakeResponse({"data": []}),
            ]
        )
        self.assertEqual(result.outcome, "processing")
        self.assertIsNone(result.facebook_post_id)

    def test_missing_direct_status_fields_do_not_override_feed_confirmation(self):
        result, _requests = self.run_verification(
            [
                FakeResponse(self.direct_payload()),
                FakeResponse({"data": [self.feed_post()]}),
            ]
        )
        self.assertEqual(result.outcome, "published")

    def test_unsupported_direct_status_fields_fall_back_to_page_feed(self):
        unsupported = HTTPError(
            "https://graph.facebook.com/",
            400,
            "Bad Request",
            {},
            io.BytesIO(
                json.dumps(
                    {
                        "error": {
                            "code": 100,
                            "message": "Tried accessing nonexisting field (status)",
                        }
                    }
                ).encode("utf-8")
            ),
        )
        result, _requests = self.run_verification(
            [unsupported, FakeResponse({"data": [self.feed_post()]})]
        )
        self.assertEqual(result.outcome, "published")

    def test_direct_video_id_mismatch_is_uncertain(self):
        result, requests = self.run_verification(
            [
                FakeResponse(self.direct_payload(video_id="different-video-id")),
                FakeResponse({"data": [self.feed_post()]}),
            ]
        )
        self.assertEqual(result.outcome, "uncertain")
        self.assertEqual(len(requests), 1)

    def test_feed_rejects_nonpublished_and_wrong_attachment(self):
        cases = (
            (self.feed_post(is_published=False), "processing"),
            (self.feed_post(target_id="different-video-id"), "processing"),
            (self.feed_post(media_type="photo"), "uncertain"),
        )
        for feed, expected in cases:
            with self.subTest(feed=feed):
                result, _requests = self.run_verification(
                    [
                        FakeResponse(self.direct_payload()),
                        FakeResponse({"data": [feed]}),
                    ]
                )
                self.assertEqual(result.outcome, expected)

    def test_feed_rejects_foreign_page_and_invalid_post_or_permalink(self):
        cases = (
            self.feed_post(page_id="987654321"),
            self.feed_post(post_id="987654321_1"),
            self.feed_post(permalink="https://attacker.example/post"),
            self.feed_post(permalink="https://user@www.facebook.com/post"),
        )
        for feed in cases:
            with self.subTest(feed=feed):
                result, _requests = self.run_verification(
                    [
                        FakeResponse(self.direct_payload()),
                        FakeResponse({"data": [feed]}),
                    ]
                )
                self.assertEqual(result.outcome, "uncertain")

    def test_direct_processing_conflicting_with_feed_is_uncertain(self):
        result, _requests = self.run_verification(
            [
                FakeResponse(
                    self.direct_payload(
                        {
                            "video_status": "processing",
                            "publishing_phase": {"status": "in_progress"},
                        }
                    )
                ),
                FakeResponse({"data": [self.feed_post()]}),
            ]
        )
        self.assertEqual(result.outcome, "uncertain")

    def test_malformed_direct_and_feed_responses_are_uncertain(self):
        result, _requests = self.run_verification(
            [
                FakeResponse({"id": VIDEO_ID}),
                FakeResponse({"data": "not-a-list"}),
            ]
        )
        self.assertEqual(result.outcome, "uncertain")

    def test_foreign_user_page_credentials_are_never_selected(self):
        with self.session_factory() as db:
            db.delete(
                db.scalar(
                    select(FacebookPageCredential).where(
                        FacebookPageCredential.internal_user_id == self.owner_id,
                        FacebookPageCredential.page_id == self.page_id,
                    )
                )
            )
            db.add(
                FacebookPageCredential(
                    internal_user_id=self.foreign_owner_id,
                    page_id=self.page_id,
                    is_active=True,
                    encrypted_access_token=b"foreign-token",
                    encryption_key_version=1,
                )
            )
            db.commit()
        with patch.object(verification, "build_opener") as build_opener:
            result = verification.verify_authorized_facebook_video(
                self.session_factory,
                self.lease,
                now=NOW,
            )
        self.assertEqual(result.outcome, "credential_unavailable")
        build_opener.assert_not_called()

    def test_inactive_and_expired_page_credentials_fail_closed(self):
        with self.session_factory() as db:
            credential = db.scalar(
                select(FacebookPageCredential).where(
                    FacebookPageCredential.internal_user_id == self.owner_id,
                    FacebookPageCredential.page_id == self.page_id,
                )
            )
            credential.is_active = False
            credential.encrypted_access_token = None
            db.commit()
        result, requests = self.run_verification([])
        self.assertEqual(result.outcome, "credential_unavailable")
        self.assertEqual(requests, [])

        with self.session_factory() as db:
            credential = db.scalar(
                select(FacebookPageCredential).where(
                    FacebookPageCredential.internal_user_id == self.owner_id,
                    FacebookPageCredential.page_id == self.page_id,
                )
            )
            credential.is_active = True
            credential.encrypted_access_token = b"encrypted-test-token"
            credential.token_expires_at = NOW - timedelta(seconds=1)
            db.commit()
        result, requests = self.run_verification([])
        self.assertEqual(result.outcome, "expired_credentials")
        self.assertEqual(requests, [])

    def test_meta_permission_expiry_rate_limit_and_transient_errors_are_distinct(self):
        cases = (
            (403, {"code": 200, "message": "permission denied"}, "permission_error"),
            (401, {"code": 190, "message": "token expired"}, "expired_credentials"),
            (429, {"code": 4, "message": "rate limit"}, "rate_limited"),
            (503, {"code": 2, "message": "temporary", "is_transient": True}, "transient_error"),
        )
        for status, error, expected in cases:
            with self.subTest(status=status):
                response = HTTPError(
                    "https://graph.facebook.com/",
                    status,
                    "Graph error",
                    {},
                    io.BytesIO(json.dumps({"error": error}).encode("utf-8")),
                )
                result, requests = self.run_verification([response])
                self.assertEqual(result.outcome, expected)
                self.assertEqual(len(requests), 1)
                self.assertNotIn("private-page-token", result.error_code or "")

    def test_graph_error_body_and_permalink_never_expose_tokens(self):
        response = HTTPError(
            "https://graph.facebook.com/",
            403,
            "Forbidden",
            {},
            io.BytesIO(
                json.dumps(
                    {
                        "error": {
                            "code": 200,
                            "message": "private-page-token must not escape",
                        }
                    }
                ).encode("utf-8")
            ),
        )
        result, requests = self.run_verification([response])
        self.assertEqual(result.outcome, "permission_error")
        self.assertNotIn("private-page-token", repr(result))
        self.assertNotIn("private-page-token", requests[0][0].full_url)

    def test_missing_page_feed_permission_is_reported_without_publication(self):
        permission_error = HTTPError(
            "https://graph.facebook.com/",
            403,
            "Forbidden",
            {},
            io.BytesIO(
                json.dumps(
                    {
                        "error": {
                            "code": 200,
                            "message": "missing pages_read_user_content",
                        }
                    }
                ).encode("utf-8")
            ),
        )
        result, requests = self.run_verification(
            [FakeResponse(self.direct_payload()), permission_error]
        )
        self.assertEqual(result.outcome, "permission_error")
        self.assertNotIn("pages_read_user_content", result.error_code or "")
        self.assertEqual(len(requests), 2)

    def test_feed_pagination_is_bounded_and_never_follows_meta_next_url(self):
        pages = [
            FakeResponse(
                {
                    "data": [],
                    "paging": {
                        "cursors": {"after": "cursor-{}".format(index)},
                        "next": "https://evil.example/steal-token",
                    },
                }
            )
            for index in range(verification.MAX_PAGE_FEED_PAGES)
        ]
        result, requests = self.run_verification(
            [FakeResponse(self.direct_payload())] + pages
        )
        self.assertEqual(result.outcome, "processing")
        self.assertEqual(len(requests), 1 + verification.MAX_PAGE_FEED_PAGES)
        for request, _timeout in requests:
            self.assertTrue(request.full_url.startswith("https://graph.facebook.com/"))
            self.assertNotIn("evil.example", request.full_url)

    def test_duplicate_matching_feed_publications_are_uncertain(self):
        duplicate = self.feed_post(
            post_id=PAGE_ID + "_987654322",
            permalink="https://www.facebook.com/{}/posts/987654322".format(PAGE_ID),
        )
        result, _requests = self.run_verification(
            [
                FakeResponse(self.direct_payload()),
                FakeResponse({"data": [self.feed_post(), duplicate]}),
            ]
        )
        self.assertEqual(result.outcome, "uncertain")

    def test_invalid_lease_does_not_make_graph_requests(self):
        with self.session_factory() as db:
            job = db.get(FacebookVideoJob, self.post_id)
            job.lease_generation += 1
            job.worker_lease_owner = "replacement-worker"
            job.worker_lease_expires_at = NOW + timedelta(minutes=3)
            db.commit()
        with patch.object(verification, "build_opener") as build_opener:
            result = verification.verify_authorized_facebook_video(
                self.session_factory,
                self.lease,
                now=NOW,
            )
        self.assertEqual(result.outcome, "stale")
        build_opener.assert_not_called()


if __name__ == "__main__":
    unittest.main()
