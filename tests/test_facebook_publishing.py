import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs

from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import authentication
import main
import facebook_credentials
import facebook_publishing
import facebook_oauth
from authentication import AuthenticatedUser
from database import Base
from facebook_credentials import (
    FacebookCredentialDecryptionError,
    store_facebook_page_credential,
)
from facebook_publishing import (
    FacebookGraphAPIError,
    FacebookTransportError,
    _raise_graph_error,
    get_facebook_graph_api_version,
    get_facebook_publish_api_key,
    publish_page_photo,
)
from models import BackendSessionRecord, FacebookPageCredential, Post, User


TEST_USER = AuthenticatedUser(
    user_id="test-subject",
    user_name="Test User",
    internal_user_id="00000000-0000-4000-8000-000000000004",
)
TEST_ENCRYPTION_KEY = bytes(range(32))


class FakeResponse:
    def __init__(self, payload):
        self.status = 200
        self.payload = json.dumps(payload).encode("utf-8")

    def read(self):
        return self.payload

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False


class FacebookPublishingTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(self.engine)
        self.session = sessionmaker(bind=self.engine)()
        publish_facebook = main.publish_facebook_post

        def publish_as_test_user(*args, **kwargs):
            kwargs.setdefault("current_user", TEST_USER)
            return publish_facebook(*args, **kwargs)

        self.publish_patch = patch.object(
            main,
            "publish_facebook_post",
            side_effect=publish_as_test_user,
        )
        self.publish_patch.start()

    def tearDown(self):
        self.publish_patch.stop()
        self.session.close()
        self.engine.dispose()

    def create_post(
        self,
        status="pending",
        facebook_post_id=None,
        publish_started_at=None,
        image_url="https://cdn.example.com/image.jpg",
        page_id="test-page-id",
        token_expires_at=None,
    ):
        credential = self.session.scalar(
            select(FacebookPageCredential).where(
                FacebookPageCredential.internal_user_id
                == TEST_USER.internal_user_id,
                FacebookPageCredential.page_id == page_id,
            )
        )
        if credential is None:
            self.session.add(
                FacebookPageCredential(
                    internal_user_id=TEST_USER.internal_user_id,
                    page_id=page_id,
                    is_active=True,
                    encrypted_access_token=b"test-encrypted-token",
                    encryption_key_version=1,
                    token_expires_at=token_expires_at,
                )
            )
        elif token_expires_at is not None:
            credential.token_expires_at = token_expires_at

        post = Post(
            user_id=TEST_USER.user_id,
            owner_user_id=TEST_USER.internal_user_id,
            user_name=TEST_USER.user_name,
            caption="test caption",
            image_url=image_url,
            media_type="image",
            platform="facebook",
            status=status,
            facebook_page_id=page_id,
            facebook_post_id=facebook_post_id,
            facebook_publish_started_at=publish_started_at,
        )
        self.session.add(post)
        self.session.commit()
        return post

    def test_publishing_saves_facebook_post_and_permalink(self):
        post = self.create_post()
        with (
            patch.object(
                main,
                "get_facebook_publish_api_key",
                return_value="test-publish-key",
            ),
            patch.object(
                main,
                "get_facebook_page_access_token",
                return_value="test-page-token",
            ) as page_token_lookup,
            patch.object(
                main,
                "get_facebook_graph_api_version",
                return_value="v27.0",
            ),
            patch.object(main, "validate_facebook_image_url"),
            patch.object(
                main,
                "publish_page_photo",
                return_value="page-post-1",
            ) as publish,
            patch.object(
                main,
                "get_facebook_permalink",
                return_value="https://www.facebook.com/page/posts/page-post-1",
            ),
            patch.object(
                facebook_publishing,
                "get_facebook_page_id",
                side_effect=AssertionError("Global Page ID must not be used."),
                create=True,
            ),
        ):
            result = main.publish_facebook_post(
                post.id,
                self.session,
                x_facebook_publish_key="test-publish-key",
            )

        self.session.refresh(post)
        self.assertEqual(post.status, "published")
        self.assertEqual(post.facebook_post_id, "page-post-1")
        self.assertIsNone(post.facebook_video_id)
        self.assertIsNone(post.media_asset_id)
        self.assertEqual(
            post.facebook_permalink,
            "https://www.facebook.com/page/posts/page-post-1",
        )
        self.assertNotIn("test-page-token", str(result))
        self.assertNotIn("test-publish-key", str(result))
        self.assertEqual(page_token_lookup.call_count, 2)
        page_token_lookup.assert_called_with(
            self.session, TEST_USER.internal_user_id, "test-page-id"
        )
        publish.assert_called_once_with(
            "test-page-token",
            "test-page-id",
            post.image_url,
            post.caption,
            "v27.0",
        )

    def test_invalid_publish_key_does_not_read_page_credentials(self):
        post = self.create_post()
        with (
            patch.object(
                main,
                "get_facebook_publish_api_key",
                return_value="test-publish-key",
            ),
            patch.object(main, "get_facebook_page_access_token") as credentials,
        ):
            with self.assertRaises(HTTPException) as raised:
                main.publish_facebook_post(
                    post.id,
                    self.session,
                    x_facebook_publish_key="wrong-key",
                )

        self.assertEqual(raised.exception.status_code, 401)
        credentials.assert_not_called()

    def test_missing_page_target_is_rejected_without_global_fallback(self):
        post = self.create_post()
        post.facebook_page_id = None
        self.session.commit()

        with (
            patch.object(
                main,
                "get_facebook_publish_api_key",
                return_value="test-publish-key",
            ),
            patch.object(main, "get_facebook_page_access_token") as credentials,
            patch.object(main, "publish_page_photo") as publish,
        ):
            with self.assertRaises(HTTPException) as raised:
                main.publish_facebook_post(
                    post.id,
                    self.session,
                    x_facebook_publish_key="test-publish-key",
                )

        self.assertEqual(raised.exception.status_code, 409)
        credentials.assert_not_called()
        publish.assert_not_called()

    def test_user_cannot_publish_another_owners_post_or_read_credentials(self):
        other_owner_id = "00000000-0000-4000-8000-000000000005"
        self.session.add(User(id=other_owner_id))
        post = self.create_post()
        post.owner_user_id = other_owner_id
        self.session.commit()

        with (
            patch.object(
                main,
                "get_facebook_publish_api_key",
                return_value="test-publish-key",
            ),
            patch.object(main, "_get_facebook_credentials_for_post") as credentials,
            patch.object(main, "publish_page_photo") as publish,
        ):
            with self.assertRaises(HTTPException) as raised:
                main.publish_facebook_post(
                    post.id,
                    self.session,
                    x_facebook_publish_key="test-publish-key",
                )

        self.assertEqual(raised.exception.status_code, 404)
        credentials.assert_not_called()
        publish.assert_not_called()

    def test_http_publish_enforces_csrf_and_rejects_another_owners_post(self):
        personal_user_id = "00000000-0000-4000-8000-000000000005"
        self.session.add_all(
            (User(id=TEST_USER.internal_user_id), User(id=personal_user_id))
        )
        self.session.commit()
        post = self.create_post()

        profile = facebook_oauth.FacebookProfile(
            user_id="facebook:test-meta-app-id:personal-user",
            user_name="Personal User",
            authority="test-meta-app-id",
            subject="personal-user",
        )
        with patch.object(
            facebook_oauth,
            "get_backend_session_signing_key",
            return_value="isolated-test-signing-key-with-at-least-32-bytes",
        ):
            session_token, csrf_token, session_id, expires_at = (
                facebook_oauth.create_backend_session(profile, personal_user_id)
            )
        self.session.add(
            BackendSessionRecord(
                session_id_hash=facebook_oauth.backend_session_id_hash(session_id),
                user_id=profile.user_id,
                internal_user_id=personal_user_id,
                expires_at=datetime.fromtimestamp(expires_at, timezone.utc),
            )
        )
        self.session.commit()

        def test_db_dependency():
            with sessionmaker(bind=self.engine)() as db:
                yield db

        previous_override = main.app.dependency_overrides.get(main.get_db)
        main.app.dependency_overrides[main.get_db] = test_db_dependency
        try:
            with (
                patch.object(
                    authentication,
                    "SessionLocal",
                    sessionmaker(bind=self.engine),
                ),
                patch.object(
                    facebook_oauth,
                    "get_backend_session_signing_key",
                    return_value="isolated-test-signing-key-with-at-least-32-bytes",
                ),
                patch.object(
                    main,
                    "get_facebook_publish_api_key",
                    return_value="test-publish-key",
                ),
                patch.object(main, "_get_facebook_credentials_for_post") as credentials,
                patch.object(main, "publish_page_photo") as publish,
                TestClient(main.app, base_url="https://testserver") as client,
            ):
                client.cookies.set(
                    facebook_oauth.BACKEND_SESSION_COOKIE,
                    session_token,
                    path="/",
                )
                client.cookies.set(
                    facebook_oauth.BACKEND_CSRF_COOKIE,
                    csrf_token,
                    path="/",
                )
                publish_headers = {"X-Facebook-Publish-Key": "test-publish-key"}

                csrf_response = client.post(
                    f"/posts/{post.id}/publish/facebook",
                    headers=publish_headers,
                )
                self.assertEqual(csrf_response.status_code, 403)

                unauthorized_response = client.post(
                    f"/posts/{post.id}/publish/facebook",
                    headers={
                        **publish_headers,
                        "X-CSRF-Token": csrf_token,
                    },
                )
                self.assertEqual(unauthorized_response.status_code, 404)
                credentials.assert_not_called()
                publish.assert_not_called()
        finally:
            if previous_override is None:
                main.app.dependency_overrides.pop(main.get_db, None)
            else:
                main.app.dependency_overrides[main.get_db] = previous_override

    def test_owner_credentials_are_resolved_by_user_and_page(self):
        owner_a = TEST_USER.internal_user_id
        owner_b = "00000000-0000-4000-8000-000000000005"
        self.session.add_all((User(id=owner_a), User(id=owner_b)))
        self.session.flush()
        with patch.object(
            facebook_credentials,
            "_encryption_key",
            return_value=TEST_ENCRYPTION_KEY,
        ):
            store_facebook_page_credential(
                self.session,
                owner_a,
                "page-a",
                "owner-a-page-token",
            )
            store_facebook_page_credential(
                self.session,
                owner_b,
                "page-b",
                "owner-b-page-token",
            )
            store_facebook_page_credential(
                self.session,
                owner_a,
                "page-b",
                "owner-a-second-page-token",
            )
            self.session.commit()

            post_a = Post(
                owner_user_id=owner_a,
                facebook_page_id="page-a",
                platform="facebook",
                status="pending",
            )
            post_b = Post(
                owner_user_id=owner_b,
                facebook_page_id="page-b",
                platform="facebook",
                status="pending",
            )
            post_a_second_page = Post(
                owner_user_id=owner_a,
                facebook_page_id="page-b",
                platform="facebook",
                status="pending",
            )
            self.session.add_all((post_a, post_b, post_a_second_page))
            self.session.commit()

            self.assertEqual(
                main._get_facebook_credentials_for_post(self.session, post_a),
                ("page-a", "owner-a-page-token"),
            )
            self.assertEqual(
                main._get_facebook_credentials_for_post(self.session, post_b),
                ("page-b", "owner-b-page-token"),
            )
            self.assertEqual(
                main._get_facebook_credentials_for_post(
                    self.session,
                    post_a_second_page,
                ),
                ("page-b", "owner-a-second-page-token"),
            )

    def test_already_submitted_post_is_not_sent_to_facebook(self):
        post = self.create_post(status="published", facebook_post_id="page-post-1")
        with (
            patch.object(
                main,
                "get_facebook_publish_api_key",
                return_value="test-publish-key",
            ),
            patch.object(
                main,
                "_get_facebook_credentials_for_post",
            ) as credentials,
            patch.object(main, "publish_page_photo") as publish,
        ):
            with self.assertRaises(HTTPException) as raised:
                main.publish_facebook_post(
                    post.id,
                    self.session,
                    x_facebook_publish_key="test-publish-key",
                )

        self.assertEqual(raised.exception.status_code, 409)
        credentials.assert_not_called()
        publish.assert_not_called()

    def test_missing_or_undecryptable_owner_credential_prevents_publishing(self):
        for credential_error in (
            None,
            FacebookCredentialDecryptionError(
                "Facebook Page credential cannot be decrypted."
            ),
        ):
            with self.subTest(credential_error=credential_error):
                post = self.create_post()
                with (
                    patch.object(
                        main,
                        "get_facebook_publish_api_key",
                        return_value="test-publish-key",
                    ),
                    patch.object(
                        main,
                        "get_facebook_page_access_token",
                        return_value=None,
                        side_effect=credential_error,
                    ) as credentials,
                    patch.object(
                        main,
                        "get_facebook_graph_api_version",
                        return_value="v27.0",
                    ),
                    patch.object(main, "validate_facebook_image_url"),
                    patch.object(main, "publish_page_photo") as publish,
                ):
                    with self.assertRaises(HTTPException) as raised:
                        main.publish_facebook_post(
                            post.id,
                            self.session,
                            x_facebook_publish_key="test-publish-key",
                        )

                self.session.refresh(post)
                self.assertEqual(raised.exception.status_code, 503)
                self.assertEqual(post.status, "pending")
                self.assertIsNone(post.facebook_publish_started_at)
                self.assertNotIn("owner-a-page-token", str(raised.exception.detail))
                credentials.assert_called_once_with(
                    self.session,
                    TEST_USER.internal_user_id,
                    "test-page-id",
                )
                publish.assert_not_called()

    def test_expired_or_disconnected_page_blocks_before_meta_request(self):
        post = self.create_post(
            token_expires_at=datetime.now(timezone.utc) - timedelta(minutes=1)
        )
        with (
            patch.object(
                main,
                "get_facebook_publish_api_key",
                return_value="test-publish-key",
            ),
            patch.object(main, "get_facebook_page_access_token") as credentials,
            patch.object(main, "publish_page_photo") as publish,
        ):
            with self.assertRaises(HTTPException) as expired:
                main.publish_facebook_post(
                    post.id,
                    self.session,
                    x_facebook_publish_key="test-publish-key",
                )
        self.assertEqual(expired.exception.status_code, 503)
        credentials.assert_not_called()
        publish.assert_not_called()

    def test_page_is_revalidated_after_claim_before_meta_request(self):
        post = self.create_post()
        lookup_count = 0

        def disconnect_on_revalidation(db, owner_id, page_id):
            nonlocal lookup_count
            lookup_count += 1
            if lookup_count == 1:
                return "test-page-token"
            credential = db.scalar(
                select(FacebookPageCredential).where(
                    FacebookPageCredential.internal_user_id == owner_id,
                    FacebookPageCredential.page_id == page_id,
                )
            )
            credential.is_active = False
            credential.encrypted_access_token = None
            db.commit()
            return None

        with (
            patch.object(
                main,
                "get_facebook_publish_api_key",
                return_value="test-publish-key",
            ),
            patch.object(
                main,
                "get_facebook_page_access_token",
                side_effect=disconnect_on_revalidation,
            ),
            patch.object(main, "get_facebook_graph_api_version", return_value="v27.0"),
            patch.object(main, "validate_facebook_image_url"),
            patch.object(main, "publish_page_photo") as publish,
        ):
            with self.assertRaises(HTTPException) as raised:
                main.publish_facebook_post(
                    post.id,
                    self.session,
                    x_facebook_publish_key="test-publish-key",
                )

        self.session.refresh(post)
        self.assertEqual(raised.exception.status_code, 503)
        self.assertEqual(lookup_count, 2)
        self.assertEqual(post.status, "pending")
        self.assertIsNone(post.facebook_publish_started_at)
        publish.assert_not_called()

        post = self.create_post()
        credential = self.session.scalar(
            select(FacebookPageCredential).where(
                FacebookPageCredential.internal_user_id
                == TEST_USER.internal_user_id,
                FacebookPageCredential.page_id == "test-page-id",
            )
        )
        credential.is_active = False
        credential.encrypted_access_token = None
        credential.token_expires_at = None
        self.session.commit()
        with (
            patch.object(
                main,
                "get_facebook_publish_api_key",
                return_value="test-publish-key",
            ),
            patch.object(main, "get_facebook_page_access_token") as credentials,
            patch.object(main, "publish_page_photo") as publish,
        ):
            with self.assertRaises(HTTPException) as disconnected:
                main.publish_facebook_post(
                    post.id,
                    self.session,
                    x_facebook_publish_key="test-publish-key",
                )
        self.assertEqual(disconnected.exception.status_code, 503)
        credentials.assert_not_called()
        publish.assert_not_called()

    def test_publish_timeout_blocks_retries(self):
        post = self.create_post()
        with (
            patch.object(
                main,
                "get_facebook_publish_api_key",
                return_value="test-publish-key",
            ),
            patch.object(
                main,
                "get_facebook_page_access_token",
                return_value="test-page-token",
            ),
            patch.object(
                main,
                "get_facebook_graph_api_version",
                return_value="v27.0",
            ),
            patch.object(main, "validate_facebook_image_url"),
            patch.object(
                main,
                "publish_page_photo",
                side_effect=FacebookTransportError("publish"),
            ) as publish,
        ):
            with self.assertRaises(HTTPException) as raised:
                main.publish_facebook_post(
                    post.id,
                    self.session,
                    x_facebook_publish_key="test-publish-key",
                )

            self.session.refresh(post)
            self.assertEqual(post.status, "reconciliation_required")
            self.assertEqual(raised.exception.status_code, 503)
            self.assertFalse(raised.exception.detail["retry_publish"])

            with self.assertRaises(HTTPException) as retry:
                main.publish_facebook_post(
                    post.id,
                    self.session,
                    x_facebook_publish_key="test-publish-key",
                )

        self.assertEqual(retry.exception.status_code, 409)
        publish.assert_called_once()

    def test_concurrent_publish_attempts_only_claim_once(self):
        post = self.create_post()
        concurrent_statuses = []

        def publish_with_concurrent_attempt(*_args):
            concurrent_session = sessionmaker(bind=self.engine)()
            try:
                with self.assertRaises(HTTPException) as concurrent_attempt:
                    main.publish_facebook_post(
                        post.id,
                        concurrent_session,
                        x_facebook_publish_key="test-publish-key",
                    )
                concurrent_statuses.append(concurrent_attempt.exception.status_code)
            finally:
                concurrent_session.close()
            return "page-post-1"

        with (
            patch.object(
                main,
                "get_facebook_publish_api_key",
                return_value="test-publish-key",
            ),
            patch.object(
                main,
                "get_facebook_page_access_token",
                return_value="test-page-token",
            ),
            patch.object(main, "get_facebook_graph_api_version", return_value="v27.0"),
            patch.object(main, "validate_facebook_image_url"),
            patch.object(
                main,
                "publish_page_photo",
                side_effect=publish_with_concurrent_attempt,
            ) as publish,
            patch.object(main, "get_facebook_permalink", return_value="https://fb.test/post"),
        ):
            result = main.publish_facebook_post(
                post.id,
                self.session,
                x_facebook_publish_key="test-publish-key",
            )

        self.assertEqual(result["status"], "published")
        self.assertEqual(concurrent_statuses, [409])
        publish.assert_called_once()

    def test_graph_error_marks_post_failed_and_redacts_token(self):
        token = "test-page-token"
        with self.assertRaises(FacebookGraphAPIError) as graph_error:
            _raise_graph_error(
                {
                    "error": {
                        "message": "Token test-page-token was rejected.",
                        "type": "OAuthException",
                        "code": 190,
                    }
                },
                400,
                token,
            )

        post = self.create_post()
        with (
            patch.object(
                main,
                "get_facebook_publish_api_key",
                return_value="test-publish-key",
            ),
            patch.object(
                main,
                "get_facebook_page_access_token",
                return_value=token,
            ),
            patch.object(
                main,
                "get_facebook_graph_api_version",
                return_value="v27.0",
            ),
            patch.object(main, "validate_facebook_image_url"),
            patch.object(
                main,
                "publish_page_photo",
                side_effect=graph_error.exception,
            ),
        ):
            with self.assertRaises(HTTPException) as raised:
                main.publish_facebook_post(
                    post.id,
                    self.session,
                    x_facebook_publish_key="test-publish-key",
                )

        self.session.refresh(post)
        self.assertEqual(raised.exception.status_code, 502)
        self.assertEqual(post.status, "failed")
        self.assertNotIn(token, str(raised.exception.detail))
        self.assertEqual(raised.exception.detail["error_code"], 190)

    def test_permalink_failure_does_not_republish(self):
        post = self.create_post()
        with (
            patch.object(
                main,
                "get_facebook_publish_api_key",
                return_value="test-publish-key",
            ),
            patch.object(
                main,
                "get_facebook_page_access_token",
                return_value="test-page-token",
            ),
            patch.object(
                main,
                "get_facebook_graph_api_version",
                return_value="v27.0",
            ),
            patch.object(main, "validate_facebook_image_url"),
            patch.object(
                main,
                "publish_page_photo",
                return_value="page-post-1",
            ) as publish,
            patch.object(
                main,
                "get_facebook_permalink",
                side_effect=FacebookTransportError("permalink"),
            ),
        ):
            with self.assertRaises(HTTPException) as raised:
                main.publish_facebook_post(
                    post.id,
                    self.session,
                    x_facebook_publish_key="test-publish-key",
                )

            self.session.refresh(post)
            self.assertEqual(raised.exception.status_code, 502)
            self.assertEqual(post.status, "published")
            self.assertEqual(post.facebook_post_id, "page-post-1")
            self.assertTrue(raised.exception.detail["permalink_recovery_only"])

            with self.assertRaises(HTTPException) as retry:
                main.publish_facebook_post(
                    post.id,
                    self.session,
                    x_facebook_publish_key="test-publish-key",
                )

        self.assertEqual(retry.exception.status_code, 409)
        publish.assert_called_once()

    def test_page_photo_request_uses_bearer_token_and_versioned_endpoint(self):
        response = FakeResponse({"id": "photo-1", "post_id": "page-post-1"})
        with patch("facebook_publishing.urlopen", return_value=response) as urlopen_mock:
            post_id = publish_page_photo(
                "test-page-token",
                "test-page-id",
                "https://cdn.example.com/image.jpg",
                "test caption",
                "v27.0",
            )

        request = urlopen_mock.call_args.args[0]
        self.assertEqual(post_id, "page-post-1")
        self.assertEqual(
            request.full_url,
            "https://graph.facebook.com/v27.0/test-page-id/photos",
        )
        self.assertEqual(
            request.get_header("Authorization"),
            "Bearer test-page-token",
        )
        self.assertNotIn("test-page-token", request.full_url)
        self.assertEqual(
            parse_qs(request.data.decode("utf-8")),
            {
                "url": ["https://cdn.example.com/image.jpg"],
                "caption": ["test caption"],
                "published": ["true"],
            },
        )
        urlopen_mock.assert_called_once()

    def test_publishing_keys_are_read_from_dotenv_file_without_shared_token(self):
        with tempfile.TemporaryDirectory() as directory:
            env_file = Path(directory) / ".env"
            env_file.write_text(
                "FACEBOOK_GRAPH_API_VERSION=v27.0\n"
                "FACEBOOK_PUBLISH_API_KEY=test-publish-key\n",
                encoding="utf-8",
            )
            with patch("facebook_publishing.ENV_FILE", env_file):
                self.assertEqual(get_facebook_graph_api_version(), "v27.0")
                self.assertEqual(
                    get_facebook_publish_api_key(),
                    "test-publish-key",
                )


if __name__ == "__main__":
    unittest.main()
