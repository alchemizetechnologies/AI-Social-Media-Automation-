"""Guarded ordinary-publishing compatibility tests for pre/post migration 018."""
import os
import unittest
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import create_engine, text, select
from sqlalchemy.orm import Session
from fastapi import HTTPException

from authentication import AuthenticatedUser
from models import (
    User, MediaAsset, Post, PublishingDestination, FacebookPageCredential,
    InstagramAccountCredential, InstagramBusinessConnection,
)
from schma import PublishingRequest, PublishingSchedule
import publishing


HOST = os.getenv("PUBLISHING_COMPAT_HOST")
PORT = os.getenv("PUBLISHING_COMPAT_PORT")
DB = os.getenv("PUBLISHING_COMPAT_DB")
RUNTIME_URL = os.getenv("PUBLISHING_COMPAT_RUNTIME_URL")
ADMIN_URL = os.getenv("PUBLISHING_COMPAT_ADMIN_URL")
MODE = os.getenv("PUBLISHING_COMPAT_MODE")
ENABLED = os.getenv("PUBLISHING_COMPAT_TEST_ENABLED") == "1"
APPROVED_DB = "socialmedia_campaign_pre018_verify"


def checked():
    if not ENABLED:
        return False
    if HOST != "127.0.0.1" or PORT != "55432" or DB != APPROVED_DB:
        raise RuntimeError("Compatibility test target is not an approved isolated database.")
    if MODE not in {"pre018", "post018"}:
        raise RuntimeError("PUBLISHING_COMPAT_MODE must be pre018 or post018.")
    if not RUNTIME_URL or not ADMIN_URL:
        raise RuntimeError("Both guarded runtime and admin URLs are required.")
    return True


@unittest.skipUnless(checked(), "explicit isolated publishing compatibility harness disabled")
class PublishingCompatibilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.runtime = create_engine(RUNTIME_URL, hide_parameters=True, pool_pre_ping=True)
        cls.admin = create_engine(ADMIN_URL, hide_parameters=True, pool_pre_ping=True)
        with cls.runtime.connect() as db:
            identity = db.execute(text("""
                SELECT current_database(), current_user, host(inet_server_addr()),
                       inet_server_port()
            """)).one()
        if tuple(identity) != (APPROVED_DB, "campaign_compat_runtime", "127.0.0.1", 55432):
            raise RuntimeError("Runtime PostgreSQL identity failed compatibility guard.")
        with cls.admin.connect() as db:
            admin_identity = db.execute(text("""
                SELECT current_database(), current_user, host(inet_server_addr()),
                       inet_server_port()
            """)).one()
        if tuple(admin_identity) != (APPROVED_DB, "postgres", "127.0.0.1", 55432):
            raise RuntimeError("Admin PostgreSQL identity failed compatibility guard.")
        from scripts import loadtest_meta_block  # noqa: F401
        import socket
        try:
            socket.getaddrinfo("graph.facebook.com", 443)
        except OSError as exc:
            if "blocked" not in str(exc).lower():
                raise
        else:
            raise RuntimeError("Meta network blocker is not installed.")
        with cls.runtime.connect() as db:
            campaign_tables = db.scalar(text("SELECT count(*) FROM pg_class WHERE relkind='r' AND relname IN ('campaigns','campaign_posts')"))
            campaign_constraints = db.scalar(text("SELECT count(*) FROM pg_constraint WHERE conname IN ('uq_publishing_id_owner','uq_campaigns_id_owner','uq_campaign_posts_campaign_group','fk_campaign_posts_campaign_owner','fk_campaign_posts_post_owner','fk_campaign_posts_group_owner')"))
        if MODE == "pre018" and (campaign_tables != 0 or campaign_constraints != 0):
            raise RuntimeError("pre018 target contains migration-018 objects.")
        if MODE == "post018" and (campaign_tables != 2 or campaign_constraints != 6):
            raise RuntimeError("post018 target is missing migration-018 objects.")

    @classmethod
    def tearDownClass(cls):
        cls.admin.dispose()
        cls.runtime.dispose()

    def setUp(self):
        self.owner = str(uuid4())
        self.other = str(uuid4())
        self.page_id = "page-" + self.owner
        self.instagram_account_id = str(10**14 + uuid4().int % 10**13)
        self.scheduled_at = datetime(2035, 1, 15, 12, 0, tzinfo=timezone.utc)
        self.user = AuthenticatedUser("compat", "Compatibility", self.owner, "compat-session")
        with Session(self.admin) as db:
            try:
                db.add_all([User(id=self.owner), User(id=self.other)])
                db.flush()
                db.add(FacebookPageCredential(
                    internal_user_id=self.owner, page_id=self.page_id,
                    encrypted_access_token=b"synthetic", encryption_key_version=1,
                ))
                connection = InstagramBusinessConnection(
                    internal_user_id=self.owner,
                    client_business_id="business-" + self.owner,
                    config_id="synthetic",
                    encrypted_system_user_token=b"synthetic",
                    token_expiry_kind="never", token_version=1,
                    connection_status="active",
                )
                db.add(connection)
                db.flush()
                db.add(InstagramAccountCredential(
                    internal_user_id=self.owner,
                    instagram_user_id=self.instagram_account_id,
                    business_connection_id=connection.id,
                    encryption_key_version=1,
                ))
                db.commit()
            except Exception:
                db.rollback()
                raise
        with Session(self.runtime) as db:
            asset = MediaAsset(owner_user_id=self.owner, storage_key=uuid4().hex + ".jpg",
                               media_type="image", mime_type="image/jpeg", file_size=10,
                               sha256_hex="a" * 64)
            db.add(asset); db.commit(); self.asset_id = str(asset.id)

    def tearDown(self):
        with self.admin.begin() as db:
            db.execute(text("DELETE FROM publishing_destinations WHERE owner_user_id IN (:a,:b)"), {"a": self.owner, "b": self.other})
            db.execute(text("DELETE FROM posts WHERE owner_user_id IN (:a,:b)"), {"a": self.owner, "b": self.other})
            db.execute(text("DELETE FROM publishing_groups WHERE owner_user_id IN (:a,:b)"), {"a": self.owner, "b": self.other})
            db.execute(text("DELETE FROM media_assets WHERE owner_user_id IN (:a,:b)"), {"a": self.owner, "b": self.other})
            db.execute(text("DELETE FROM instagram_account_credentials WHERE internal_user_id IN (:a,:b)"), {"a": self.owner, "b": self.other})
            db.execute(text("DELETE FROM instagram_business_connections WHERE internal_user_id IN (:a,:b)"), {"a": self.owner, "b": self.other})
            db.execute(text("DELETE FROM facebook_page_credentials WHERE internal_user_id IN (:a,:b)"), {"a": self.owner, "b": self.other})
            db.execute(text("DELETE FROM users WHERE id IN (:a,:b)"), {"a": self.owner, "b": self.other})

    def request(self, caption="compat"):
        return PublishingRequest(caption=caption, media_asset_id=self.asset_id, media_type="image",
                                 scheduled_at=self.scheduled_at,
                                 facebook_page_id=self.page_id)

    @staticmethod
    def prepare(child, db, user):
        return Post(owner_user_id=user.internal_user_id, platform=child.platform,
                    media_type=child.media_type, media_asset_id=str(child.media_asset_id),
                    caption=child.caption, facebook_page_id=child.facebook_page_id,
                    instagram_account_id=child.instagram_account_id)

    def test_create_destinations_idempotency_edit_reschedule_cancel_and_isolation(self):
        with Session(self.runtime) as db:
            first = publishing.create(db, self.user, self.request(), "compat-key", self.prepare)
            repeated = publishing.create(db, self.user, self.request(), "compat-key", self.prepare)
            self.assertEqual(first["id"], repeated["id"])
            with self.assertRaises(HTTPException) as different:
                publishing.create(db, self.user, self.request("different"), "compat-key", self.prepare)
            self.assertEqual(different.exception.status_code, 409)
            with self.assertRaises(HTTPException): publishing.detail(db, self.other, first["id"])
            edited = publishing.edit(db, self.user, first["id"], self.request("edited"), self.prepare)
            self.assertEqual(edited["caption"], "edited")
            publishing.reschedule(db, self.owner, first["id"], PublishingSchedule(
                scheduled_at=datetime.now(timezone.utc) + timedelta(hours=3)))
            cancelled = publishing.cancel(db, self.owner, first["id"])
            self.assertEqual(cancelled["status"], "cancelled")

    def test_eligible_retry_is_owner_scoped(self):
        with Session(self.runtime) as db:
            result = publishing.create(db, self.user, self.request(), "retry-key", self.prepare)
            destination = db.scalar(select(PublishingDestination).where(PublishingDestination.group_id == result["id"]))
            post = db.get(Post, destination.post_id)
            destination.status = "failed"; destination.error_code = "provider_unavailable"
            destination.attempt_count = 1; destination.completed_at = datetime.now(timezone.utc)
            post.status = "failed"; post.facebook_status = "failed"; db.commit()
            retried = publishing.retry(db, self.owner, result["id"], str(destination.id))
            self.assertEqual(retried["destinations"][0]["status"], "pending")
            with self.assertRaises(HTTPException): publishing.retry(db, self.other, result["id"], str(destination.id))
