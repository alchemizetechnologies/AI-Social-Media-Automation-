import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs

from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import main
from authentication import AuthenticatedUser
from database import Base
from facebook_publishing import (
    FacebookGraphAPIError,
    FacebookTransportError,
    _raise_graph_error,
    get_facebook_credentials,
    get_facebook_graph_api_version,
    get_facebook_publish_api_key,
    publish_page_photo,
)
from models import Post


TEST_USER = AuthenticatedUser(user_id="test-subject", user_name="Test User")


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
        self.engine = create_engine("sqlite:///:memory:")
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
    ):
        post = Post(
            user_id=TEST_USER.user_id,
            user_name=TEST_USER.user_name,
            caption="test caption",
            image_url=image_url,
            media_type="image",
            platform="facebook",
            status=status,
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
                "get_facebook_credentials",
                return_value=("test-page-id", "test-page-token"),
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
            ),
            patch.object(
                main,
                "get_facebook_permalink",
                return_value="https://www.facebook.com/page/posts/page-post-1",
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
        self.assertEqual(
            post.facebook_permalink,
            "https://www.facebook.com/page/posts/page-post-1",
        )
        self.assertNotIn("test-page-token", str(result))
        self.assertNotIn("test-publish-key", str(result))

    def test_invalid_publish_key_does_not_read_page_credentials(self):
        post = self.create_post()
        with (
            patch.object(
                main,
                "get_facebook_publish_api_key",
                return_value="test-publish-key",
            ),
            patch.object(main, "get_facebook_credentials") as credentials,
        ):
            with self.assertRaises(HTTPException) as raised:
                main.publish_facebook_post(
                    post.id,
                    self.session,
                    x_facebook_publish_key="wrong-key",
                )

        self.assertEqual(raised.exception.status_code, 401)
        credentials.assert_not_called()

    def test_already_submitted_post_is_not_sent_to_facebook(self):
        post = self.create_post(status="published", facebook_post_id="page-post-1")
        with (
            patch.object(
                main,
                "get_facebook_publish_api_key",
                return_value="test-publish-key",
            ),
            patch.object(main, "get_facebook_credentials"),
            patch.object(main, "publish_page_photo") as publish,
        ):
            with self.assertRaises(HTTPException) as raised:
                main.publish_facebook_post(
                    post.id,
                    self.session,
                    x_facebook_publish_key="test-publish-key",
                )

        self.assertEqual(raised.exception.status_code, 409)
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
                "get_facebook_credentials",
                return_value=("test-page-id", "test-page-token"),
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
                "get_facebook_credentials",
                return_value=("test-page-id", token),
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
                "get_facebook_credentials",
                return_value=("test-page-id", "test-page-token"),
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

    def test_credentials_and_keys_are_read_from_dotenv_file(self):
        with tempfile.TemporaryDirectory() as directory:
            env_file = Path(directory) / ".env"
            env_file.write_text(
                "FACEBOOK_PAGE_ID=test-page-id\n"
                "FACEBOOK_PAGE_ACCESS_TOKEN=test-page-token\n"
                "FACEBOOK_GRAPH_API_VERSION=v27.0\n"
                "FACEBOOK_PUBLISH_API_KEY=test-publish-key\n",
                encoding="utf-8",
            )
            with patch("facebook_publishing.ENV_FILE", env_file):
                self.assertEqual(
                    get_facebook_credentials(),
                    ("test-page-id", "test-page-token"),
                )
                self.assertEqual(get_facebook_graph_api_version(), "v27.0")
                self.assertEqual(
                    get_facebook_publish_api_key(),
                    "test-publish-key",
                )


if __name__ == "__main__":
    unittest.main()
