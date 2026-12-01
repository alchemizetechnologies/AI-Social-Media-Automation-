import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker

import main
from authentication import AuthenticatedUser
from database import Base
from facebook_publishing import FacebookGraphAPIError, FacebookTransportError
from instagram_publishing import (
    InstagramConfigurationError,
    InstagramContainerStatusError,
    InstagramGraphAPIError,
    InstagramInputError,
    InstagramPublishingError,
    InstagramTransportError,
    _graph_request,
    _raise_graph_error,
    create_image_container,
    get_instagram_credentials,
    get_instagram_graph_api_version,
    get_media_permalink,
    publish_container,
    validate_public_image_url,
    wait_for_container,
)
from instagram_reconciliation import (
    InstagramReconciliationError,
    reconcile_post,
)
from models import FacebookPageCredential, Post
from reconcile_instagram import operator_key_matches


TEST_USER = AuthenticatedUser(
    user_id="test-subject",
    user_name="Test User",
    internal_user_id="00000000-0000-4000-8000-000000000003",
)


class InstagramPublishingTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.session = sessionmaker(bind=self.engine)()
        self.session.add(
            FacebookPageCredential(
                internal_user_id=TEST_USER.internal_user_id,
                page_id="page-id",
                is_active=True,
                encrypted_access_token=b"encrypted-test-token",
                encryption_key_version=1,
            )
        )
        self.session.commit()
        self.instagram_credentials_patch = patch.object(
            main,
            "_get_instagram_credentials_for_owner",
            side_effect=lambda _db, _owner_id: main.get_instagram_credentials(),
        )
        self.instagram_credentials_patch.start()
        publish_instagram = main.publish_instagram_post

        def publish_as_test_user(*args, **kwargs):
            kwargs.setdefault("current_user", TEST_USER)
            return publish_instagram(*args, **kwargs)

        self.publish_patch = patch.object(
            main,
            "publish_instagram_post",
            side_effect=publish_as_test_user,
        )
        self.publish_patch.start()
        self.crosspost_patch = patch.object(
            main,
            "_cross_post_to_facebook",
            return_value={
                "status": "published",
                "facebook_post_id": "page-post-1",
                "permalink": "https://facebook.example/page-post-1",
            },
        )
        self.crosspost_patch.start()

    def tearDown(self):
        self.crosspost_patch.stop()
        self.publish_patch.stop()
        self.instagram_credentials_patch.stop()
        self.session.close()
        self.engine.dispose()

    def create_post(
        self,
        status="pending",
        media_id=None,
        publish_started_at=None,
    ):
        post = Post(
            user_id=TEST_USER.user_id,
            owner_user_id=TEST_USER.internal_user_id,
            user_name=TEST_USER.user_name,
            caption="test caption",
            image_url="https://cdn.example.com/image.jpg",
            media_type="image",
            platform="instagram",
            status=status,
            facebook_page_id="page-id",
            instagram_media_id=media_id,
            instagram_publish_started_at=publish_started_at,
        )
        self.session.add(post)
        self.session.commit()
        return post

    def test_publishing_saves_instagram_media_details(self):
        post = self.create_post()
        with (
            patch.object(main, "get_instagram_credentials", return_value=("private-token", "ig-user")),
            patch.object(main, "get_instagram_graph_api_version", return_value="v27.0"),
            patch.object(main, "get_instagram_publish_api_key", return_value="publish-key"),
            patch.object(main, "validate_public_image_url"),
            patch.object(main, "create_image_container", return_value="container-1"),
            patch.object(main, "wait_for_container"),
            patch.object(main, "publish_container", return_value="media-1"),
            patch.object(
                main,
                "get_media_permalink",
                return_value="https://www.instagram.com/p/example/",
            ),
        ):
            result = main.publish_instagram_post(
                post.id,
                self.session,
                x_instagram_publish_key="publish-key",
            )

        self.session.refresh(post)
        self.assertEqual(post.status, "published")
        self.assertEqual(post.instagram_container_id, "container-1")
        self.assertEqual(post.instagram_media_id, "media-1")
        self.assertEqual(
            post.instagram_permalink,
            "https://www.instagram.com/p/example/",
        )
        self.assertNotIn("private-token", str(result))
        self.assertNotIn("publish-key", str(result))

    def test_publishing_is_blocked_without_owner_specific_credentials(self):
        post = self.create_post()
        self.instagram_credentials_patch.stop()

        with (
            patch.object(main, "get_instagram_publish_api_key", return_value="ig-key"),
            patch.object(main, "get_instagram_credentials") as shared_credentials,
            patch.object(main, "create_image_container") as create_container,
            patch.object(main, "publish_container") as publish,
        ):
            with self.assertRaises(HTTPException) as raised:
                main.publish_instagram_post(
                    post.id,
                    self.session,
                    x_instagram_publish_key="ig-key",
                )

        self.session.refresh(post)
        self.assertEqual(raised.exception.status_code, 503)
        self.assertEqual(post.status, "pending")
        self.assertIsNone(post.instagram_publish_started_at)
        shared_credentials.assert_not_called()
        create_container.assert_not_called()
        publish.assert_not_called()

    def test_instagram_publish_crossposts_exact_post_and_returns_facebook_result(self):
        self.crosspost_patch.stop()
        post = self.create_post()
        publish_order = []

        def publish_instagram(*args):
            publish_order.append("instagram")
            return "media-1"

        def publish_facebook(*args):
            publish_order.append("facebook")
            return "page-post-1"

        with (
            patch.object(main, "get_instagram_credentials", return_value=("ig-token", "ig-user")),
            patch.object(main, "get_instagram_graph_api_version", return_value="v27.0"),
            patch.object(main, "get_instagram_publish_api_key", return_value="ig-key"),
            patch.object(main, "validate_public_image_url"),
            patch.object(main, "create_image_container", return_value="container-1"),
            patch.object(main, "wait_for_container"),
            patch.object(main, "publish_container", side_effect=publish_instagram),
            patch.object(main, "get_media_permalink", return_value="https://instagram.example/media-1"),
            patch.object(
                main,
                "get_facebook_page_access_token",
                return_value="fb-token",
            ) as page_token_lookup,
            patch.object(main, "get_facebook_graph_api_version", return_value="v27.0"),
            patch.object(main, "validate_facebook_image_url"),
            patch.object(main, "publish_page_photo", side_effect=publish_facebook) as facebook_publish,
            patch.object(
                main,
                "get_facebook_permalink",
                return_value="https://facebook.example/page-post-1",
            ),
        ):
            result = main.publish_instagram_post(
                post.id,
                self.session,
                x_instagram_publish_key="ig-key",
            )

        self.session.refresh(post)
        self.assertEqual(publish_order, ["instagram", "facebook"])
        facebook_publish.assert_called_once_with(
            "fb-token",
            "page-id",
            post.image_url,
            post.caption,
            "v27.0",
        )
        self.assertEqual(page_token_lookup.call_count, 2)
        page_token_lookup.assert_called_with(
            self.session, post.owner_user_id, "page-id"
        )
        self.assertEqual(post.status, "published")
        self.assertEqual(post.instagram_media_id, "media-1")
        self.assertEqual(post.facebook_post_id, "page-post-1")
        self.assertEqual(
            result["facebook"],
            {
                "status": "published",
                "facebook_post_id": "page-post-1",
                "permalink": "https://facebook.example/page-post-1",
            },
        )

    def test_uncertain_facebook_result_keeps_instagram_published_and_blocks_retry(self):
        self.crosspost_patch.stop()
        post = self.create_post()

        with (
            patch.object(main, "get_instagram_credentials", return_value=("ig-token", "ig-user")),
            patch.object(main, "get_instagram_graph_api_version", return_value="v27.0"),
            patch.object(main, "get_instagram_publish_api_key", return_value="ig-key"),
            patch.object(main, "validate_public_image_url"),
            patch.object(main, "create_image_container", return_value="container-1"),
            patch.object(main, "wait_for_container"),
            patch.object(main, "publish_container", return_value="media-1"),
            patch.object(main, "get_media_permalink", return_value="https://instagram.example/media-1"),
            patch.object(
                main,
                "get_facebook_page_access_token",
                return_value="fb-token",
            ),
            patch.object(main, "get_facebook_graph_api_version", return_value="v27.0"),
            patch.object(main, "validate_facebook_image_url"),
            patch.object(
                main,
                "publish_page_photo",
                side_effect=FacebookTransportError("publish"),
            ) as facebook_publish,
            patch.object(main, "get_facebook_publish_api_key", return_value="fb-key"),
        ):
            result = main.publish_instagram_post(
                post.id,
                self.session,
                x_instagram_publish_key="ig-key",
            )
            self.session.refresh(post)

            self.assertEqual(post.status, "published")
            self.assertEqual(result["status"], "published")
            self.assertEqual(
                result["facebook"]["status"],
                "reconciliation_required",
            )
            self.assertIsNotNone(post.facebook_publish_started_at)

            with self.assertRaises(HTTPException) as instagram_retry:
                main.publish_instagram_post(
                    post.id,
                    self.session,
                    x_instagram_publish_key="ig-key",
                )
            with self.assertRaises(HTTPException) as retry:
                main.retry_facebook_post(
                    post.id,
                    self.session,
                    x_facebook_publish_key="fb-key",
                    current_user=TEST_USER,
                )

        self.assertEqual(instagram_retry.exception.status_code, 409)
        self.assertEqual(retry.exception.status_code, 409)
        facebook_publish.assert_called_once()

    def test_facebook_graph_error_is_returned_without_changing_instagram_status(self):
        self.crosspost_patch.stop()
        post = self.create_post(status="published", media_id="media-1")
        graph_error = FacebookGraphAPIError(
            403,
            "The Page does not allow this publishing action.",
            error_code=200,
        )

        with (
            patch.object(
                main,
                "get_facebook_page_access_token",
                return_value="fb-token",
            ),
            patch.object(main, "get_facebook_graph_api_version", return_value="v27.0"),
            patch.object(main, "validate_facebook_image_url"),
            patch.object(main, "publish_page_photo", side_effect=graph_error),
        ):
            result = main._cross_post_to_facebook(self.session, post)

        self.session.refresh(post)
        self.assertEqual(post.status, "published")
        self.assertIsNotNone(post.facebook_publish_started_at, result)
        self.assertEqual(result["status"], "facebook_failed")
        self.assertEqual(result["message"], graph_error.message)
        self.assertEqual(result["error_code"], 200)

    def test_invalid_publish_key_does_not_load_post_or_instagram_token(self):
        post = self.create_post()
        with (
            patch.object(main, "get_instagram_publish_api_key", return_value="publish-key"),
            patch.object(main, "get_instagram_credentials") as credentials,
            patch.object(self.session, "get", wraps=self.session.get) as get_post,
        ):
            with self.assertRaises(HTTPException) as raised:
                main.publish_instagram_post(
                    post.id,
                    self.session,
                    x_instagram_publish_key="wrong-key",
                )

        self.assertEqual(raised.exception.status_code, 401)
        credentials.assert_not_called()
        get_post.assert_not_called()

    def test_already_submitted_post_is_not_sent_to_graph_api(self):
        post = self.create_post(status="published", media_id="existing-media")
        with (
            patch.object(main, "get_instagram_publish_api_key", return_value="publish-key"),
            patch.object(main, "get_instagram_credentials") as credentials,
        ):
            with self.assertRaises(HTTPException) as raised:
                main.publish_instagram_post(
                    post.id,
                    self.session,
                    x_instagram_publish_key="publish-key",
                )

        self.assertEqual(raised.exception.status_code, 409)
        credentials.assert_not_called()

    def test_graph_api_error_marks_post_failed_without_exposing_token(self):
        post = self.create_post()
        token = "private-token"

        def make_graph_error():
            try:
                _raise_graph_error(
                    {
                        "error": {
                            "message": "The token private-token was rejected.",
                            "type": "OAuthException",
                            "code": 190,
                        }
                    },
                    400,
                    token,
                )
            except InstagramGraphAPIError as error:
                return error
            raise AssertionError("Expected Instagram Graph API error.")

        graph_error = make_graph_error()
        with (
            patch.object(main, "get_instagram_publish_api_key", return_value="publish-key"),
            patch.object(
                main,
                "get_instagram_credentials",
                return_value=(token, "ig-user"),
            ),
            patch.object(main, "get_instagram_graph_api_version", return_value="v27.0"),
            patch.object(main, "validate_public_image_url"),
            patch.object(
                main,
                "create_image_container",
                side_effect=graph_error,
            ),
        ):
            with self.assertRaises(HTTPException) as raised:
                main.publish_instagram_post(
                    post.id,
                    self.session,
                    x_instagram_publish_key="publish-key",
                )

        self.session.refresh(post)
        self.assertEqual(raised.exception.status_code, 502)
        self.assertEqual(post.status, "failed")
        self.assertNotIn(token, str(raised.exception.detail))
        self.assertEqual(raised.exception.detail["error_code"], 190)

    def test_publish_timeout_blocks_retries_for_reconciliation(self):
        post = self.create_post()
        with (
            patch.object(main, "get_instagram_publish_api_key", return_value="publish-key"),
            patch.object(
                main,
                "get_instagram_credentials",
                return_value=("private-token", "ig-user"),
            ),
            patch.object(main, "get_instagram_graph_api_version", return_value="v27.0"),
            patch.object(main, "validate_public_image_url"),
            patch.object(main, "create_image_container", return_value="container-1"),
            patch.object(main, "wait_for_container"),
            patch.object(
                main,
                "publish_container",
                side_effect=InstagramTransportError("publish"),
            ) as publish,
        ):
            with self.assertRaises(HTTPException) as raised:
                main.publish_instagram_post(
                    post.id,
                    self.session,
                    x_instagram_publish_key="publish-key",
                )

            self.session.refresh(post)
            self.assertEqual(post.status, "reconciliation_required")
            self.assertEqual(raised.exception.status_code, 503)
            self.assertFalse(raised.exception.detail["retry_publish"])

            with self.assertRaises(HTTPException) as retry:
                main.publish_instagram_post(
                    post.id,
                    self.session,
                    x_instagram_publish_key="publish-key",
                )

        self.assertEqual(retry.exception.status_code, 409)
        publish.assert_called_once()

    def test_container_failure_never_calls_publish(self):
        post = self.create_post()
        with (
            patch.object(main, "get_instagram_publish_api_key", return_value="publish-key"),
            patch.object(
                main,
                "get_instagram_credentials",
                return_value=("private-token", "ig-user"),
            ),
            patch.object(main, "get_instagram_graph_api_version", return_value="v27.0"),
            patch.object(main, "validate_public_image_url"),
            patch.object(main, "create_image_container", return_value="container-1"),
            patch.object(
                main,
                "wait_for_container",
                side_effect=InstagramPublishingError(
                    "Instagram media container is not publishable."
                ),
            ),
            patch.object(main, "publish_container") as publish,
        ):
            with self.assertRaises(HTTPException) as raised:
                main.publish_instagram_post(
                    post.id,
                    self.session,
                    x_instagram_publish_key="publish-key",
                )

        self.session.refresh(post)
        self.assertEqual(raised.exception.status_code, 502)
        self.assertEqual(post.status, "failed")
        self.assertIsNone(post.instagram_media_id)
        publish.assert_not_called()

    def test_failed_unpublished_container_resumes_without_creating_another_container(self):
        post = self.create_post(status="failed")
        post.instagram_container_id = "container-ready"
        self.session.commit()

        with (
            patch.object(main, "get_instagram_publish_api_key", return_value="publish-key"),
            patch.object(
                main,
                "get_instagram_credentials",
                return_value=("private-token", "ig-user"),
            ),
            patch.object(main, "get_instagram_graph_api_version", return_value="v27.0"),
            patch.object(main, "validate_public_image_url"),
            patch.object(main, "create_image_container") as create_container,
            patch.object(main, "wait_for_container") as wait,
            patch.object(main, "publish_container", return_value="media-1") as publish,
            patch.object(
                main,
                "get_media_permalink",
                return_value="https://www.instagram.com/p/resumed/",
            ),
        ):
            result = main.publish_instagram_post(
                post.id,
                self.session,
                x_instagram_publish_key="publish-key",
            )

        self.session.refresh(post)
        create_container.assert_not_called()
        wait.assert_called_once_with("private-token", "container-ready", "v27.0")
        publish.assert_called_once_with(
            "private-token",
            "ig-user",
            "container-ready",
            "v27.0",
        )
        self.assertIsNotNone(post.instagram_publish_started_at)
        self.assertEqual(post.instagram_media_id, "media-1")
        self.assertEqual(post.status, "published")
        self.assertEqual(result["status"], "published")

    def test_unknown_media_type_blocks_instagram_reconciliation_before_graph_request(self):
        post = self.create_post(
            status="reconciliation_required",
            media_id="media-saved",
        )
        post.media_type = "unknown"
        post.instagram_permalink = None
        self.session.commit()

        with patch(
            "instagram_reconciliation.get_media_permalink"
        ) as get_permalink:
            with self.assertRaises(InstagramReconciliationError):
                reconcile_post(
                    self.session,
                    post.id,
                    TEST_USER.internal_user_id,
                    "private-token",
                    "ig-user",
                    "v27.0",
                )

        self.session.refresh(post)
        self.assertEqual(post.status, "reconciliation_required")
        self.assertEqual(post.instagram_media_id, "media-saved")
        self.assertIsNone(post.instagram_permalink)
        get_permalink.assert_not_called()

    def test_container_status_errors_report_meta_status_without_secrets(self):
        class FakeResponse:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                return (
                    b'{"status_code":"ERROR",'
                    b'"status":"container failed private-token https://private.example/path"}'
                )

        with patch("instagram_publishing.urlopen", return_value=FakeResponse()):
            with self.assertRaises(InstagramContainerStatusError) as raised:
                wait_for_container("private-token", "container-1", "v27.0")

        self.assertEqual(raised.exception.container_status_code, "ERROR")
        self.assertEqual(
            raised.exception.container_status,
            "container failed [REDACTED] [REDACTED_URL]",
        )
        self.assertNotIn("private-token", raised.exception.message)

    def test_published_container_is_blocked_for_reconciliation(self):
        self.crosspost_patch.stop()
        post = self.create_post(status="failed")
        post.instagram_container_id = "already-published-container"
        self.session.commit()
        container_error = InstagramContainerStatusError(
            "PUBLISHED",
            "Media has already been published.",
            "private-token",
        )

        with (
            patch.object(main, "get_instagram_publish_api_key", return_value="publish-key"),
            patch.object(
                main,
                "get_instagram_credentials",
                return_value=("private-token", "ig-user"),
            ),
            patch.object(main, "get_instagram_graph_api_version", return_value="v27.0"),
            patch.object(main, "validate_public_image_url"),
            patch.object(main, "create_image_container") as create_container,
            patch.object(main, "wait_for_container", side_effect=container_error),
            patch.object(main, "publish_container") as publish,
        ):
            with self.assertRaises(HTTPException) as raised:
                main.publish_instagram_post(
                    post.id,
                    self.session,
                    x_instagram_publish_key="publish-key",
                )

        self.session.refresh(post)
        self.assertEqual(raised.exception.status_code, 503)
        self.assertEqual(post.status, "reconciliation_required")
        self.assertIsNone(post.instagram_publish_started_at)
        self.assertEqual(
            raised.exception.detail["container_status_code"],
            "PUBLISHED",
        )
        self.assertNotIn("private-token", str(raised.exception.detail))
        create_container.assert_not_called()
        publish.assert_not_called()

    def test_permalink_failure_keeps_published_media_and_never_republishes(self):
        post = self.create_post()
        with (
            patch.object(main, "get_instagram_publish_api_key", return_value="publish-key"),
            patch.object(
                main,
                "get_instagram_credentials",
                return_value=("private-token", "ig-user"),
            ),
            patch.object(main, "get_instagram_graph_api_version", return_value="v27.0"),
            patch.object(main, "validate_public_image_url"),
            patch.object(main, "create_image_container", return_value="container-1"),
            patch.object(main, "wait_for_container"),
            patch.object(main, "publish_container", return_value="media-1") as publish,
            patch.object(
                main,
                "get_media_permalink",
                side_effect=InstagramGraphAPIError(400, "permalink lookup failed"),
            ),
        ):
            with self.assertRaises(HTTPException) as raised:
                main.publish_instagram_post(
                    post.id,
                    self.session,
                    x_instagram_publish_key="publish-key",
                )

            self.session.refresh(post)
            self.assertEqual(post.status, "published")
            self.assertEqual(post.instagram_media_id, "media-1")
            self.assertIsNone(post.instagram_permalink)
            self.assertTrue(raised.exception.detail["permalink_recovery_only"])

            with self.assertRaises(HTTPException) as retry:
                main.publish_instagram_post(
                    post.id,
                    self.session,
                    x_instagram_publish_key="publish-key",
                )

        self.assertEqual(retry.exception.status_code, 409)
        publish.assert_called_once()

    def test_database_save_failure_after_publish_recovers_without_republish(self):
        post = self.create_post()
        original_commit = self.session.commit
        commit_count = 0

        def fail_result_commit():
            nonlocal commit_count
            commit_count += 1
            if commit_count == 4:
                raise SQLAlchemyError("simulated database commit failure")
            original_commit()

        with (
            patch.object(main, "get_instagram_publish_api_key", return_value="publish-key"),
            patch.object(
                main,
                "get_instagram_credentials",
                return_value=("private-token", "ig-user"),
            ),
            patch.object(main, "get_instagram_graph_api_version", return_value="v27.0"),
            patch.object(main, "validate_public_image_url"),
            patch.object(main, "create_image_container", return_value="container-1"),
            patch.object(main, "wait_for_container"),
            patch.object(main, "publish_container", return_value="media-1") as publish,
            patch.object(self.session, "commit", side_effect=fail_result_commit),
        ):
            with self.assertRaises(HTTPException) as raised:
                main.publish_instagram_post(
                    post.id,
                    self.session,
                    x_instagram_publish_key="publish-key",
                )

        self.assertEqual(raised.exception.status_code, 503)
        self.assertEqual(
            raised.exception.detail["instagram_media_id"],
            "media-1",
        )
        self.session.refresh(post)
        self.assertEqual(post.status, "publishing")
        self.assertEqual(post.instagram_container_id, "container-1")
        self.assertIsNone(post.instagram_media_id)
        self.assertIsNotNone(post.instagram_publish_started_at)

        candidate = {
            "id": "media-1",
            "caption": "test caption",
            "timestamp": post.instagram_publish_started_at.isoformat(),
            "permalink": "https://www.instagram.com/p/recovered/",
        }
        with patch(
            "instagram_reconciliation.get_account_media",
            return_value=[candidate],
        ):
            recovered = reconcile_post(
                self.session,
                post.id,
                TEST_USER.internal_user_id,
                "private-token",
                "ig-user",
                "v27.0",
                confirmed_media_id="media-1",
                operator_confirmed=True,
            )

        self.session.refresh(post)
        self.assertEqual(recovered["status"], "published")
        self.assertEqual(post.instagram_media_id, "media-1")
        self.assertEqual(
            post.instagram_permalink,
            "https://www.instagram.com/p/recovered/",
        )
        publish.assert_called_once()

    def test_saved_media_id_recovery_fetches_only_permalink(self):
        post = self.create_post(status="published", media_id="media-saved")
        with (
            patch(
                "instagram_reconciliation.get_media_permalink",
                return_value="https://www.instagram.com/p/saved/",
            ) as get_permalink,
            patch("instagram_reconciliation.get_account_media") as get_media,
        ):
            result = reconcile_post(
                self.session,
                post.id,
                TEST_USER.internal_user_id,
                "private-token",
                "ig-user",
                "v27.0",
            )

        self.assertEqual(
            result["permalink"],
            "https://www.instagram.com/p/saved/",
        )
        get_permalink.assert_called_once_with(
            "private-token",
            "media-saved",
            "v27.0",
        )
        get_media.assert_not_called()

    def test_reconciliation_rejects_mismatched_or_unowned_posts(self):
        post = self.create_post(status="published", media_id="media-saved")
        with (
            patch("instagram_reconciliation.get_media_permalink") as get_permalink,
            patch("instagram_reconciliation.get_account_media") as get_media,
        ):
            for expected_owner_user_id in (
                "00000000-0000-4000-8000-000000000099",
                None,
            ):
                with self.subTest(owner=expected_owner_user_id):
                    with self.assertRaises(InstagramReconciliationError):
                        reconcile_post(
                            self.session,
                            post.id,
                            expected_owner_user_id,
                            "private-token",
                            "ig-user",
                            "v27.0",
                        )

        get_permalink.assert_not_called()
        get_media.assert_not_called()

    def test_permalink_commit_failure_recovers_without_media_listing(self):
        post = self.create_post()
        original_commit = self.session.commit
        commit_count = 0

        def fail_permalink_commit():
            nonlocal commit_count
            commit_count += 1
            if commit_count == 5:
                raise SQLAlchemyError("simulated permalink commit failure")
            original_commit()

        with (
            patch.object(main, "get_instagram_publish_api_key", return_value="publish-key"),
            patch.object(
                main,
                "get_instagram_credentials",
                return_value=("private-token", "ig-user"),
            ),
            patch.object(main, "get_instagram_graph_api_version", return_value="v27.0"),
            patch.object(main, "validate_public_image_url"),
            patch.object(main, "create_image_container", return_value="container-1"),
            patch.object(main, "wait_for_container"),
            patch.object(main, "publish_container", return_value="media-1") as publish,
            patch.object(
                main,
                "get_media_permalink",
                return_value="https://www.instagram.com/p/recovered/",
            ),
            patch.object(self.session, "commit", side_effect=fail_permalink_commit),
        ):
            with self.assertRaises(HTTPException) as raised:
                main.publish_instagram_post(
                    post.id,
                    self.session,
                    x_instagram_publish_key="publish-key",
                )

        self.assertEqual(raised.exception.status_code, 503)
        self.session.refresh(post)
        self.assertEqual(post.status, "published")
        self.assertEqual(post.instagram_media_id, "media-1")
        self.assertIsNone(post.instagram_permalink)

        with (
            patch(
                "instagram_reconciliation.get_media_permalink",
                return_value="https://www.instagram.com/p/recovered/",
            ) as get_permalink,
            patch("instagram_reconciliation.get_account_media") as get_media,
        ):
            reconcile_post(
                self.session,
                post.id,
                TEST_USER.internal_user_id,
                "private-token",
                "ig-user",
                "v27.0",
            )

        self.session.refresh(post)
        self.assertEqual(
            post.instagram_permalink,
            "https://www.instagram.com/p/recovered/",
        )
        get_permalink.assert_called_once()
        get_media.assert_not_called()
        publish.assert_called_once()

    def test_operator_authorization_compares_keys(self):
        self.assertTrue(operator_key_matches("operator-key", "operator-key"))
        self.assertFalse(operator_key_matches("operator-key", "wrong-key"))

    def test_graph_error_redacts_token_and_urls(self):
        token = "private-token"
        with self.assertRaises(InstagramGraphAPIError) as raised:
            _raise_graph_error(
                {
                    "error": {
                        "message": "Rejected private-token at https://example.com/?key=secret",
                        "type": "OAuthException",
                        "code": 190,
                    }
                },
                400,
                token,
            )

        self.assertNotIn(token, raised.exception.message)
        self.assertNotIn("https://example.com", raised.exception.message)
        self.assertEqual(raised.exception.error_code, 190)

    def test_graph_request_keeps_token_out_of_url(self):
        class FakeResponse:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                return b'{"id":"container-1"}'

        token = "private-token"
        with patch("instagram_publishing.urlopen", return_value=FakeResponse()) as urlopen:
            response = _graph_request("GET", "/me", token, "v27.0")

        request = urlopen.call_args.args[0]
        self.assertNotIn(token, request.full_url)
        self.assertEqual(request.get_header("Authorization"), "Bearer " + token)
        self.assertEqual(response["id"], "container-1")

    def test_graph_workflow_uses_container_before_publish(self):
        class FakeResponse:
            status = 200

            def __init__(self, body):
                self.body = body

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                return self.body

        responses = [
            FakeResponse(b'{"id":"container-1"}'),
            FakeResponse(b'{"status_code":"FINISHED"}'),
            FakeResponse(b'{"id":"media-1"}'),
            FakeResponse(
                b'{"id":"media-1","permalink":"https://instagram.com/p/example/"}'
            ),
        ]
        token = "private-token"
        with patch("instagram_publishing.urlopen", side_effect=responses) as urlopen:
            container_id = create_image_container(
                token,
                "ig-user",
                "https://cdn.example.com/image.jpg",
                "caption",
                "v27.0",
            )
            wait_for_container(token, container_id, "v27.0")
            media_id = publish_container(
                token,
                "ig-user",
                container_id,
                "v27.0",
            )
            permalink = get_media_permalink(token, media_id, "v27.0")

        requests = [call.args[0] for call in urlopen.call_args_list]
        self.assertEqual(
            [request.full_url.split("?")[0] for request in requests],
            [
                "https://graph.facebook.com/v27.0/ig-user/media",
                "https://graph.facebook.com/v27.0/container-1",
                "https://graph.facebook.com/v27.0/ig-user/media_publish",
                "https://graph.facebook.com/v27.0/media-1",
            ],
        )
        self.assertEqual(requests[2].data, b"creation_id=container-1")
        self.assertEqual(media_id, "media-1")
        self.assertEqual(permalink, "https://instagram.com/p/example/")

    def test_credentials_are_read_only_from_dotenv_file(self):
        with tempfile.TemporaryDirectory() as directory:
            env_file = os.path.join(directory, ".env")
            with open(env_file, "w", encoding="utf-8") as file:
                file.write("OTHER_SETTING=value\n")
            with (
                patch("instagram_publishing.ENV_FILE", Path(env_file)),
                patch.dict(
                    os.environ,
                    {
                        "INSTAGRAM_ACCESS_TOKEN": "environment-token",
                        "INSTAGRAM_USER_ID": "environment-user",
                    },
                ),
            ):
                with self.assertRaises(InstagramConfigurationError):
                    get_instagram_credentials()

    def test_graph_api_version_requires_supported_dotenv_value(self):
        with tempfile.TemporaryDirectory() as directory:
            env_file = Path(directory) / ".env"
            with patch("instagram_publishing.ENV_FILE", env_file):
                with self.assertRaises(InstagramConfigurationError):
                    get_instagram_graph_api_version()

                env_file.write_text(
                    "INSTAGRAM_GRAPH_API_VERSION=v26.0\n",
                    encoding="utf-8",
                )
                with self.assertRaises(InstagramConfigurationError):
                    get_instagram_graph_api_version()

                env_file.write_text(
                    "INSTAGRAM_GRAPH_API_VERSION=v27.0\n",
                    encoding="utf-8",
                )
                self.assertEqual(get_instagram_graph_api_version(), "v27.0")

    def test_private_image_urls_are_rejected(self):
        for image_url in (
            "http://cdn.example.com/image.jpg",
            "https://localhost/image.jpg",
            "https://127.0.0.1/image.jpg",
        ):
            with self.subTest(image_url=image_url):
                with self.assertRaises(InstagramInputError):
                    validate_public_image_url(image_url)


if __name__ == "__main__":
    unittest.main()
