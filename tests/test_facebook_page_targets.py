import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

import main
import facebook_publishing
from authentication import AuthenticatedUser
from database import Base
from models import FacebookPageCredential, Post, User
from schma import FacebookPageTargetUpdate, PostCreate


OWNER_ID = "00000000-0000-4000-8000-000000000101"
OTHER_OWNER_ID = "00000000-0000-4000-8000-000000000102"
OWNER = AuthenticatedUser(
    user_id="facebook:app:owner",
    user_name="Owner",
    internal_user_id=OWNER_ID,
)
OTHER_OWNER = AuthenticatedUser(
    user_id="facebook:app:other",
    user_name="Other owner",
    internal_user_id=OTHER_OWNER_ID,
)


class FacebookPageTargetTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")

        @event.listens_for(self.engine, "connect")
        def enable_foreign_keys(connection, _record):
            cursor = connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        Base.metadata.create_all(self.engine)
        self.session = sessionmaker(bind=self.engine)()
        self.session.add_all((User(id=OWNER_ID), User(id=OTHER_OWNER_ID)))
        self.session.commit()

    def tearDown(self):
        self.session.close()
        self.engine.dispose()

    def add_page(self, owner_id=OWNER_ID, page_id="page-1", active=True):
        credential = FacebookPageCredential(
            internal_user_id=owner_id,
            page_id=page_id,
            page_name=page_id,
            is_active=active,
            encrypted_access_token=b"encrypted-test-token" if active else None,
            encryption_key_version=1,
        )
        self.session.add(credential)
        self.session.commit()
        return credential

    def create_post(
        self,
        platform="instagram",
        page_id=None,
        status="pending",
        facebook_status="pending",
        facebook_publish_started_at=None,
        facebook_post_id=None,
        owner=OWNER,
    ):
        data = {
            "caption": "Target-selection test",
            "platform": platform,
            "media_type": "image",
            "media_url": "https://cdn.example.com/image.jpg",
        }
        if page_id is not None:
            data["facebook_page_id"] = page_id
        request = PostCreate(**data)
        with patch.object(main, "validate_public_image_url"):
            result = main.create_post(
                request,
                db=self.session,
                current_user=owner,
            )
        post = self.session.get(Post, result["post_id"])
        if (
            status != "pending"
            or facebook_status != "pending"
            or facebook_publish_started_at is not None
            or facebook_post_id is not None
        ):
            post.status = status
            post.facebook_status = facebook_status
            post.facebook_publish_started_at = facebook_publish_started_at
            post.facebook_post_id = facebook_post_id
            self.session.commit()
        return post, result

    def assign_target(self, post, page_id="page-1", owner=OWNER):
        return main.assign_facebook_page_target(
            post.id,
            FacebookPageTargetUpdate(facebook_page_id=page_id),
            db=self.session,
            current_user=owner,
        )

    def test_connected_page_selection_persists_target_and_supports_multiple_pages(self):
        self.add_page(page_id="page-1")
        self.add_page(page_id="page-2")

        first, first_response = self.create_post(
            platform="facebook",
            page_id="page-1",
        )
        second, second_response = self.create_post(
            platform="facebook",
            page_id="page-2",
        )

        self.assertEqual(first.facebook_page_id, "page-1")
        self.assertEqual(second.facebook_page_id, "page-2")
        self.assertEqual(first_response["facebook_page_id"], "page-1")
        self.assertEqual(second_response["facebook_page_id"], "page-2")
        self.assertNotIn("encrypted_access_token", first_response)
        self.assertNotIn("access_token", first_response)

    def test_facebook_post_requires_page_while_instagram_target_is_optional(self):
        with self.assertRaises(ValidationError):
            PostCreate(
                caption="Missing Page",
                platform="facebook",
                media_type="image",
                media_url="https://cdn.example.com/image.jpg",
            )

        instagram_post, response = self.create_post(platform="instagram")
        self.assertIsNone(instagram_post.facebook_page_id)
        self.assertIsNone(response["facebook_page_id"])

        self.add_page(page_id="page-1")
        instagram_with_target, response_with_target = self.create_post(
            platform="instagram",
            page_id="page-1",
        )
        self.assertEqual(instagram_with_target.facebook_page_id, "page-1")
        self.assertEqual(response_with_target["facebook_page_id"], "page-1")

    def test_other_users_and_unknown_pages_are_rejected(self):
        self.add_page(owner_id=OTHER_OWNER_ID, page_id="other-page")

        for page_id in ("other-page", "missing-page"):
            with self.subTest(page_id=page_id):
                with self.assertRaises(HTTPException) as raised:
                    self.create_post(platform="facebook", page_id=page_id)
                self.assertEqual(raised.exception.status_code, 404)

    def test_invalid_page_ids_are_rejected(self):
        for page_id in ("", " page-1 ", 123):
            with self.subTest(page_id=page_id):
                with self.assertRaises(ValidationError):
                    PostCreate(
                        caption="Invalid Page",
                        platform="instagram",
                        media_type="image",
                        media_url="https://cdn.example.com/image.jpg",
                        facebook_page_id=page_id,
                    )

    def test_inactive_or_missing_encrypted_credentials_are_rejected(self):
        self.add_page(page_id="disconnected-page", active=False)
        with self.assertRaises(HTTPException) as disconnected:
            self.create_post(platform="facebook", page_id="disconnected-page")
        self.assertEqual(disconnected.exception.status_code, 409)

        credential_without_ciphertext = SimpleNamespace(
            is_active=True,
            encrypted_access_token=None,
        )
        with patch.object(
            self.session,
            "scalar",
            return_value=credential_without_ciphertext,
        ):
            with self.assertRaises(HTTPException) as missing_token:
                main.validate_facebook_page_target(
                    self.session,
                    OWNER_ID,
                    "page-without-token",
                )
        self.assertEqual(missing_token.exception.status_code, 409)

    def test_target_assignment_updates_legacy_post_and_is_one_time(self):
        self.add_page()
        legacy_post = Post(
            owner_user_id=OWNER_ID,
            user_id=OWNER.user_id,
            user_name=OWNER.user_name,
            caption="Legacy post",
            platform="facebook",
            media_type="image",
            status="pending",
            facebook_status="pending",
        )
        self.session.add(legacy_post)
        self.session.commit()

        response = self.assign_target(legacy_post)
        self.assertEqual(response["facebook_page_id"], "page-1")
        self.assertEqual(legacy_post.facebook_page_id, "page-1")

        with self.assertRaises(HTTPException) as second_assignment:
            self.assign_target(legacy_post, page_id="another-page")
        self.assertEqual(second_assignment.exception.status_code, 409)
        self.assertEqual(legacy_post.facebook_page_id, "page-1")

    def test_target_assignment_enforces_post_ownership(self):
        self.add_page()
        post, _ = self.create_post(owner=OTHER_OWNER)

        with self.assertRaises(HTTPException) as raised:
            self.assign_target(post, owner=OWNER)

        self.assertEqual(raised.exception.status_code, 404)
        self.assertIsNone(post.facebook_page_id)

    def test_target_assignment_rejects_started_uncertain_or_published_posts(self):
        self.add_page()
        blocked_posts = (
            self.create_post(
                facebook_publish_started_at=datetime.now(timezone.utc)
            )[0],
            self.create_post(status="publishing")[0],
            self.create_post(status="reconciliation_required")[0],
            self.create_post(facebook_status="publishing")[0],
            self.create_post(facebook_status="reconciliation_required")[0],
            self.create_post(facebook_post_id="page-post-1")[0],
        )

        for post in blocked_posts:
            with self.subTest(post_id=post.id):
                with self.assertRaises(HTTPException) as raised:
                    self.assign_target(post)
                self.assertEqual(raised.exception.status_code, 409)
                self.assertIsNone(post.facebook_page_id)

    def test_page_target_is_returned_in_history_and_detail(self):
        self.add_page()
        post, _ = self.create_post(platform="facebook", page_id="page-1")

        history = main.get_post_history(
            page=1,
            page_size=20,
            db=self.session,
            current_user=OWNER,
        )
        detail = main.get_post_by_id(post.id, db=self.session, current_user=OWNER)

        self.assertEqual(history["items"][0]["facebook_page_id"], "page-1")
        self.assertEqual(detail["facebook_page_id"], "page-1")

    def test_target_selection_does_not_read_global_page_configuration(self):
        self.add_page()
        with patch.object(
            facebook_publishing,
            "_dotenv_values",
            side_effect=AssertionError("Global publishing configuration must not be read."),
        ):
            post, response = self.create_post(
                platform="facebook",
                page_id="page-1",
            )

        self.assertEqual(post.facebook_page_id, "page-1")
        self.assertEqual(response["facebook_page_id"], "page-1")

    def test_openapi_documents_page_target_in_create_and_assignment(self):
        openapi = main.app.openapi()
        create_schema_ref = openapi["paths"]["/posts/create"]["post"][
            "requestBody"
        ]["content"]["application/json"]["schema"]["$ref"]
        create_schema_name = create_schema_ref.rsplit("/", 1)[-1]
        create_schema = openapi["components"]["schemas"][create_schema_name]
        self.assertIn("facebook_page_id", create_schema["properties"])

        target_schema_ref = openapi["paths"][
            "/posts/{post_id}/facebook-target"
        ]["put"]["requestBody"]["content"]["application/json"]["schema"]["$ref"]
        target_schema_name = target_schema_ref.rsplit("/", 1)[-1]
        target_schema = openapi["components"]["schemas"][target_schema_name]
        self.assertIn("facebook_page_id", target_schema["required"])


if __name__ == "__main__":
    unittest.main()
