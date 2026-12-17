import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import authentication
import main
import reconcile_instagram
from instagram_business_credentials import (
    InstagramBusinessAccount,
    store_instagram_business_connection,
)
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
from models import (
    FacebookPageCredential, InstagramAccountCredential, InstagramBusinessConnection,
    InstagramBusinessConnectionPermission, Post, User,
)
from reconcile_instagram import operator_key_matches


TEST_USER = AuthenticatedUser(
    user_id="test-subject",
    user_name="Test User",
    internal_user_id="00000000-0000-4000-8000-000000000003",
)


class InstagramOwnerPublishingTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine(
            "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
        )
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        self.db = sessionmaker(bind=engine)()
        self.addCleanup(self.db.close)
        self.enterContext(patch.dict(main.app.dependency_overrides, {main.get_db: lambda: self.db}))
        self.enterContext(patch("instagram_credentials._encryption_key", return_value=os.urandom(32)))
        self.enterContext(patch("authentication._is_backend_session_active", return_value=True))
        self.identity = SimpleNamespace(
            user_id=TEST_USER.user_id, user_name=TEST_USER.user_name,
            internal_user_id=TEST_USER.internal_user_id, session_id="session", csrf_token="csrf",
        )
        self.enterContext(patch("authentication.decode_backend_session", return_value=self.identity))
        self.client = TestClient(main.app, base_url="https://testserver")
        self.addCleanup(self.client.close)
        self.client.cookies.set(authentication.BACKEND_SESSION_COOKIE, "session")
        self.client.cookies.set(authentication.BACKEND_CSRF_COOKIE, "csrf")
        self.headers = {"X-CSRF-Token": "csrf", "X-Instagram-Publish-Key": "test"}
        self.enterContext(patch.object(main, "get_instagram_publish_api_key", return_value="test"))
        self.enterContext(patch.object(main, "get_instagram_graph_api_version", return_value="v27.0"))
        self.enterContext(patch.object(main, "validate_public_image_url"))
        self.create = self.enterContext(patch.object(main, "create_image_container", return_value="container"))
        self.wait = self.enterContext(patch.object(main, "wait_for_container"))
        self.publish = self.enterContext(patch.object(main, "publish_container", return_value="media"))
        self.enterContext(patch.object(main, "get_media_permalink", return_value="https://example.com/post"))
        self.shared = self.enterContext(patch("instagram_publishing.get_instagram_credentials"))
        self.db.add(User(id=TEST_USER.internal_user_id))
        self.db.flush()
        for account in ("101", "102"):
            store_instagram_business_connection(
                self.db, TEST_USER.internal_user_id, account, "config", "fixture-" + account,
                [InstagramBusinessAccount(account)], main.INSTAGRAM_REQUIRED_PERMISSIONS,
                main.INSTAGRAM_REQUIRED_PERMISSIONS, "never",
            )
        self.post = Post(
            user_id=TEST_USER.user_id, owner_user_id=TEST_USER.internal_user_id,
            user_name=TEST_USER.user_name, platform="instagram", media_type="image",
            instagram_account_id="102", status="pending", caption="photo",
            image_url="https://cdn.example.com/image.jpg",
        )
        self.db.add(self.post)
        self.db.commit()
        self.url = f"/posts/{self.post.id}/publish/instagram"

    def tearDown(self):
        self.shared.assert_not_called()

    def test_only_persisted_target_and_no_duplicate(self):
        result = self.client.post(
            self.url + "?instagram_account_id=101", headers=self.headers,
            json={"instagram_account_id": "101"},
        )
        self.assertEqual(result.status_code, 200)
        self.assertNotIn("fixture-", result.text)
        self.assertEqual(self.create.call_args.args[:2], ("fixture-102", "102"))
        self.assertEqual(self.client.post(self.url, headers=self.headers).status_code, 409)
        self.publish.assert_called_once_with("fixture-102", "102", "container", "v27.0")
        self.db.refresh(self.post)
        self.assertEqual(self.post.instagram_media_id, "media")
        self.assertEqual(self.post.instagram_status, "published")

    def test_session_csrf_key_and_post_owner(self):
        for header, status in (("X-CSRF-Token", 403), ("X-Instagram-Publish-Key", 401)):
            result = self.client.post(self.url, headers={**self.headers, header: "wrong"})
            self.assertEqual(result.status_code, status)
        self.identity.internal_user_id = "other"
        self.assertEqual(self.client.post(self.url, headers=self.headers).status_code, 404)
        self.client.cookies.clear()
        self.assertEqual(self.client.post(self.url, headers=self.headers).status_code, 401)
        self.create.assert_not_called()
        self.publish.assert_not_called()

    def test_untargeted_post_cannot_be_targeted_by_request(self):
        self.post.instagram_account_id = None
        self.db.commit()
        result = self.client.post(self.url, headers=self.headers, json={"instagram_account_id": "101"})
        self.assertEqual(result.status_code, 409)
        self.create.assert_not_called()

    def remove_grant(self, *args):
        permission = InstagramBusinessConnectionPermission
        self.db.query(permission).filter(permission.permission == "instagram_content_publish").update(
            {permission.verified_granted_at: None}
        )
        self.db.commit()

    def test_unverified_grant_blocks_claim(self):
        self.remove_grant()
        self.assertEqual(self.client.post(self.url, headers=self.headers).status_code, 503)
        self.create.assert_not_called()
        self.assertEqual(self.post.status, "pending")

    def test_permission_loss_during_polling_blocks_publication(self):
        self.wait.side_effect = self.remove_grant
        self.assertEqual(self.client.post(self.url, headers=self.headers).status_code, 503)
        self.publish.assert_not_called()
        self.db.refresh(self.post)
        self.assertEqual(self.post.status, "failed")
        self.assertEqual(self.post.instagram_container_id, "container")
        self.assertIsNone(self.post.instagram_publish_started_at)

    def test_retry_requires_verified_grants_and_unambiguous_failure(self):
        self.post.status = "failed"
        self.post.instagram_status = "reconciliation_required"
        self.post.instagram_container_id = "existing"
        self.db.commit()
        self.assertEqual(self.client.post(self.url, headers=self.headers).status_code, 409)
        self.post.instagram_status = "failed"
        self.remove_grant()
        self.assertEqual(self.client.post(self.url, headers=self.headers).status_code, 503)
        self.create.assert_not_called()
        self.wait.assert_not_called()
        self.publish.assert_not_called()

    @patch("instagram_publishing._graph_request", return_value={"id": "existing", "owner": {"id": "102"}})
    def test_resume_uses_exact_account_and_existing_container(self, verify):
        self.post.status = self.post.instagram_status = "failed"
        self.post.instagram_container_id = "existing"
        self.db.commit()
        self.assertEqual(self.client.post(self.url, headers=self.headers).status_code, 200)
        self.create.assert_not_called()
        self.assertEqual(verify.call_args.args[:3], ("GET", "/existing", "fixture-102"))
        self.publish.assert_called_once_with("fixture-102", "102", "existing", "v27.0")

    def test_unverifiable_or_foreign_container_never_resumes(self):
        self.post.status = self.post.instagram_status = "failed"
        self.post.instagram_container_id = "existing"
        self.db.commit()
        for response in ({"id": "existing"}, {"id": "existing", "owner": {"id": "101"}},
                         {"id": "other", "owner": {"id": "102"}}):
            with patch("instagram_publishing._graph_request", return_value=response):
                self.assertEqual(self.client.post(self.url, headers=self.headers).status_code, 502)
        self.create.assert_not_called()
        self.wait.assert_not_called()
        self.publish.assert_not_called()

    def test_instagram_network_boundaries_have_no_transaction(self):
        def outside_transaction(value):
            def check(*args):
                self.assertFalse(self.db.in_transaction())
                return value
            return check

        self.create.side_effect = outside_transaction("container")
        self.wait.side_effect = outside_transaction(None)
        self.publish.side_effect = outside_transaction("media")
        with patch.object(main, "get_media_permalink", side_effect=outside_transaction("link")):
            self.assertEqual(self.client.post(self.url, headers=self.headers).status_code, 200)
        with patch("instagram_reconciliation.get_reconciliation_media", side_effect=outside_transaction({
            "id": "media", "owner": {"id": "102"}, "media_type": "IMAGE", "permalink": "link",
        })):
            self.recover()

    def rotate_version(self, *args):
        connection = InstagramBusinessConnection
        self.db.query(connection).filter(connection.client_business_id == "102").update(
            {connection.token_version: connection.token_version + 1}
        )
        self.db.commit()

    def test_version_change_with_identical_token_blocks_publish(self):
        self.wait.side_effect = self.rotate_version
        self.assertEqual(self.client.post(self.url, headers=self.headers).status_code, 503)
        self.publish.assert_not_called()
        self.assertIsNone(self.post.instagram_publish_started_at)

    def test_rotation_in_flight_leaves_durable_attempt_blocked(self):
        def publish(*args):
            self.rotate_version()
            return "remote-result"

        self.publish.side_effect = publish
        with patch.object(main, "_cross_post_to_facebook") as crosspost:
            result = self.client.post(self.url, headers=self.headers)
            self.assertEqual(result.status_code, 503)
            self.assertFalse(result.json()["detail"]["retry_publish"])
            crosspost.assert_not_called()
        self.db.refresh(self.post)
        self.assertIsNotNone(self.post.instagram_publish_started_at)
        self.assertIsNone(self.post.instagram_media_id)
        self.assertEqual(self.client.post(self.url, headers=self.headers).status_code, 409)
        self.publish.assert_called_once()

    def test_connection_reassignment_during_poll_blocks_publish(self):
        def reassign(*args):
            connection = self.db.query(InstagramBusinessConnection).filter_by(client_business_id="101").one()
            account = self.db.query(InstagramAccountCredential).filter_by(instagram_user_id="102").one()
            account.business_connection_id = connection.id
            self.db.commit()
        self.wait.side_effect = reassign
        self.assertEqual(self.client.post(self.url, headers=self.headers).status_code, 503)
        self.publish.assert_not_called()

    def test_reconciliation_rotation_blocks_write(self):
        self.post.status = "published"
        self.post.instagram_media_id = "saved"
        self.db.commit()
        def rotate(*args):
            self.rotate_version()
            return {"id": "saved", "owner": {"id": "102"}, "media_type": "IMAGE",
                    "timestamp": datetime.now(timezone.utc).isoformat(), "permalink": "link"}
        with patch("instagram_reconciliation.get_reconciliation_media", side_effect=rotate):
            with self.assertRaisesRegex(InstagramReconciliationError, "credentials changed"):
                self.recover()
        self.assertIsNone(self.post.instagram_permalink)
        self.publish.assert_not_called()

    def test_ambiguous_candidates_preserve_block_and_facebook_results(self):
        self.post.status = self.post.instagram_status = "reconciliation_required"
        self.post.instagram_publish_started_at = datetime.now(timezone.utc)
        self.post.facebook_status = "published"
        self.post.facebook_post_id = "facebook-result"
        self.post.facebook_permalink = "facebook-link"
        self.db.commit()
        candidate = {"id": "first", "caption": "photo", "media_type": "IMAGE",
                     "timestamp": datetime.now(timezone.utc).isoformat(), "permalink": "link"}
        def read(*args):
            self.assertFalse(self.db.in_transaction())
            return [candidate, {**candidate, "id": "second"}]
        with patch("instagram_reconciliation.get_account_media", side_effect=read):
            with self.assertRaisesRegex(InstagramReconciliationError, "Multiple images"):
                self.recover(confirmed_media_id="first", operator_confirmed=True)
        self.assertIsNone(self.post.instagram_media_id)
        self.assertEqual(self.post.status, "reconciliation_required")
        with patch("instagram_reconciliation.get_account_media", return_value=[candidate]):
            self.recover(confirmed_media_id="first", operator_confirmed=True)
        self.db.refresh(self.post)
        self.assertEqual(self.post.facebook_status, "published")
        self.assertEqual(self.post.facebook_post_id, "facebook-result")
        self.assertEqual(self.post.facebook_permalink, "facebook-link")
        self.create.assert_not_called()
        self.publish.assert_not_called()

    def recover(self, **kwargs):
        return reconcile_post(self.db, self.post.id, TEST_USER.internal_user_id, "v27.0", **kwargs)

    def test_reconciliation_rejects_unlinked_and_unverified_targets_before_remote_read(self):
        self.post.status = "published"
        self.post.instagram_media_id = "saved"
        self.remove_grant()
        with patch("instagram_reconciliation.get_reconciliation_media") as read:
            for target in ("102", None, "999"):
                self.post.instagram_account_id = target
                self.db.commit()
                with self.assertRaises(InstagramReconciliationError):
                    self.recover()
            read.assert_not_called()
        self.publish.assert_not_called()

    def test_reconciliation_checks_remote_owner_id_and_image_type(self):
        self.post.status = "published"
        self.post.instagram_media_id = "saved"
        self.db.commit()
        with patch("instagram_reconciliation.get_reconciliation_media") as read:
            for override in ({"owner": {"id": "101"}}, {"owner": None},
                             {"id": "different"}, {"media_type": "VIDEO"}):
                read.return_value = {
                    "id": "saved", "owner": {"id": "102"}, "media_type": "IMAGE",
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "permalink": "https://www.instagram.com/p/example/", **override,
                }
                with self.assertRaises(InstagramReconciliationError):
                    self.recover()
                read.assert_called_with("fixture-102", "saved", "v27.0")
                self.assertIsNone(self.post.instagram_permalink)
        self.publish.assert_not_called()

    def test_reconciliation_rejects_target_change_during_verification(self):
        self.post.status = "published"
        self.post.instagram_media_id = "saved"
        self.db.commit()

        def change_target(*args):
            self.post.instagram_account_id = "101"
            self.db.commit()
            return {
                "id": "saved", "owner": {"id": "102"}, "media_type": "IMAGE",
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "permalink": "https://www.instagram.com/p/example/",
            }

        with patch("instagram_reconciliation.get_reconciliation_media", side_effect=change_target):
            with self.assertRaisesRegex(InstagramReconciliationError, "state changed"):
                self.recover()
        self.db.refresh(self.post)
        self.assertIsNone(self.post.instagram_permalink)
        self.publish.assert_not_called()

    def test_uncertain_recovery_requires_confirmation_and_matching_account_media(self):
        self.post.status = self.post.instagram_status = "reconciliation_required"
        self.post.instagram_publish_started_at = datetime.now(timezone.utc)
        self.db.commit()
        with patch("instagram_reconciliation.get_account_media") as read:
            with self.assertRaises(InstagramReconciliationError):
                self.recover(confirmed_media_id="confirmed")
            read.assert_not_called()
            candidate = {
                "id": "confirmed", "owner": {"id": "102"}, "media_type": "IMAGE",
                "timestamp": datetime.now(timezone.utc).isoformat(), "caption": "photo",
                "permalink": "https://www.instagram.com/p/example/",
            }
            for override in ({"owner": {"id": "101"}}, {"id": "other"}, {"caption": "other"},
                             {"timestamp": "2000-01-01T00:00:00Z"}, {"media_type": "VIDEO"}):
                read.return_value = [{**candidate, **override}]
                with self.assertRaises(InstagramReconciliationError):
                    self.recover(confirmed_media_id="confirmed", operator_confirmed=True)
            read.return_value = [candidate]
            self.recover(confirmed_media_id="confirmed", operator_confirmed=True)
            read.assert_called_with("fixture-102", "102", "v27.0")
        self.db.refresh(self.post)
        self.assertEqual(self.post.status, "published")
        self.assertEqual(self.post.instagram_status, "published")
        self.assertEqual(self.post.instagram_media_id, "confirmed")
        self.assertIsNotNone(self.post.published_at)
        self.create.assert_not_called()
        self.publish.assert_not_called()

    def test_changed_account_during_polling_invalidates_claim(self):
        def change_target(*args):
            self.post.instagram_account_id = "101"
            self.db.commit()

        self.wait.side_effect = change_target
        self.assertEqual(self.client.post(self.url, headers=self.headers).status_code, 409)
        self.publish.assert_not_called()
        self.db.refresh(self.post)
        self.assertIsNone(self.post.instagram_publish_started_at)


class InstagramPublishingTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.session = sessionmaker(bind=self.engine)()
        self.enterContext(patch("instagram_credentials._encryption_key", return_value=os.urandom(32)))
        self.session.add(User(id=TEST_USER.internal_user_id))
        self.session.flush()
        store_instagram_business_connection(
            self.session, TEST_USER.internal_user_id, "101", "config", "private-token",
            [InstagramBusinessAccount("101")], main.INSTAGRAM_REQUIRED_PERMISSIONS,
            main.INSTAGRAM_REQUIRED_PERMISSIONS, "never",
        )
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
            instagram_account_id="101",
            instagram_media_id=media_id,
            instagram_publish_started_at=publish_started_at,
        )
        self.session.add(post)
        self.session.commit()
        return post

    def test_publishing_saves_instagram_media_details(self):
        post = self.create_post()
        with (
            patch.object(main, "_get_instagram_credentials_for_owner", return_value=("private-token", "101")),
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
        post.instagram_account_id = "999"
        self.session.commit()

        with (
            patch.object(main, "get_instagram_publish_api_key", return_value="ig-key"),
            patch("instagram_publishing.get_instagram_credentials") as shared_credentials,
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
            patch.object(main, "_get_instagram_credentials_for_owner", return_value=("ig-token", "101")),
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
            patch.object(main, "_get_instagram_credentials_for_owner", return_value=("ig-token", "101")),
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
            patch.object(main, "_get_instagram_credentials_for_owner") as credentials,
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
            patch.object(main, "_get_instagram_credentials_for_owner") as credentials,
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
                "_get_instagram_credentials_for_owner",
                return_value=(token, "101"),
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
                "_get_instagram_credentials_for_owner",
                return_value=("private-token", "101"),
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
                "_get_instagram_credentials_for_owner",
                return_value=("private-token", "101"),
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

    @patch("main.verify_saved_container_owner")
    def test_failed_unpublished_container_resumes_without_creating_another_container(self, verify):
        post = self.create_post(status="failed")
        post.instagram_container_id = "container-ready"
        self.session.commit()

        with (
            patch.object(main, "get_instagram_publish_api_key", return_value="publish-key"),
            patch.object(
                main,
                "_get_instagram_credentials_for_owner",
                return_value=("private-token", "101"),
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
            "101",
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
            "instagram_reconciliation.get_reconciliation_media"
        ) as get_permalink:
            with self.assertRaises(InstagramReconciliationError):
                reconcile_post(
                    self.session,
                    post.id,
                    TEST_USER.internal_user_id,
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

    @patch("main.verify_saved_container_owner")
    def test_published_container_is_blocked_for_reconciliation(self, verify):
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
                "_get_instagram_credentials_for_owner",
                return_value=("private-token", "101"),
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
                "_get_instagram_credentials_for_owner",
                return_value=("private-token", "101"),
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
                "_get_instagram_credentials_for_owner",
                return_value=("private-token", "101"),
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
            "media_type": "IMAGE",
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

    def test_saved_media_id_recovery_verifies_owner_without_listing(self):
        post = self.create_post(status="published", media_id="media-saved")
        with (
            patch(
                "instagram_reconciliation.get_reconciliation_media",
                return_value={
                    "id": "media-saved", "owner": {"id": "101"}, "media_type": "IMAGE",
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "permalink": "https://www.instagram.com/p/saved/",
                },
            ) as get_permalink,
            patch("instagram_reconciliation.get_account_media") as get_media,
        ):
            result = reconcile_post(
                self.session,
                post.id,
                TEST_USER.internal_user_id,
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
            patch("instagram_reconciliation.get_reconciliation_media") as get_permalink,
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
                "_get_instagram_credentials_for_owner",
                return_value=("private-token", "101"),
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
                "instagram_reconciliation.get_reconciliation_media",
                return_value={
                    "id": "media-1", "owner": {"id": "101"}, "media_type": "IMAGE",
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "permalink": "https://www.instagram.com/p/recovered/",
                },
            ) as get_permalink,
            patch("instagram_reconciliation.get_account_media") as get_media,
        ):
            reconcile_post(
                self.session,
                post.id,
                TEST_USER.internal_user_id,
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

    def test_operator_command_rejects_bad_key_or_missing_confirmation_before_database(self):
        with (
            patch("sys.argv", ["reconcile_instagram.py", "--post-id", "1",
                               "--owner-user-id", TEST_USER.internal_user_id, "--media-id", "123"]),
            patch.object(reconcile_instagram, "get_instagram_reconciliation_api_key", return_value="test"),
            patch("getpass.getpass", side_effect=["wrong", "test"]),
            patch("builtins.input", return_value="cancel") as confirm,
            patch("builtins.print"),
            patch("database.SessionLocal") as session,
            patch("instagram_publishing.get_instagram_credentials") as shared,
        ):
            self.assertEqual(reconcile_instagram.main(), 2)
            confirm.assert_not_called()
            self.assertEqual(reconcile_instagram.main(), 2)
            confirm.assert_called_once()
            session.assert_not_called()
            shared.assert_not_called()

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
