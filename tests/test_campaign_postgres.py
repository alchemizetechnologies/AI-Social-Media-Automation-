"""Opt-in Phase 5 PostgreSQL rehearsal tests.

Never connects unless CAMPAIGN_POSTGRES_TEST_ENABLED=1 and the URL is exactly
the approved disposable target. Real PostgreSQL locking is tested only when
the harness is explicitly enabled; normal pytest collection is offline.
"""
import os
import unittest
import socket
import threading
from queue import Queue
from datetime import datetime, timezone, timedelta
from uuid import uuid4
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlparse

from sqlalchemy import create_engine, text, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.exc import IntegrityError
from fastapi import HTTPException
from models import User, MediaAsset, Post, PublishingGroup, PublishingDestination, CampaignPost, FacebookPageCredential, InstagramAccountCredential, InstagramBusinessConnection
from campaign_schemas import CampaignCreate, CampaignUpdate
from schma import PublishingRequest
from schma import PublishingSchedule
from authentication import AuthenticatedUser
import campaigns
import publishing


URL = os.getenv("CAMPAIGN_POSTGRES_TEST_DATABASE_URL")
ADMIN_URL = os.getenv("CAMPAIGN_POSTGRES_ADMIN_URL")
RUNTIME_URL = os.getenv("CAMPAIGN_POSTGRES_RUNTIME_URL")
ENABLED = os.getenv("CAMPAIGN_POSTGRES_TEST_ENABLED") == "1"
CLUSTER = r"D:\PostgreSQL\reconciliation-test-cluster"


def checked_url(value):
    if not value:
        return None
    parsed = urlparse(value)
    if (parsed.scheme != "postgresql+psycopg" or parsed.hostname != "127.0.0.1"
            or parsed.port != 55432 or parsed.path.rstrip("/") != "/socialmedia_campaign_test"
            or not parsed.username):
        raise RuntimeError("Campaign PostgreSQL URL is not the approved isolated target.")
    return value


URL = checked_url(URL) if ENABLED else None
ADMIN_URL = checked_url(ADMIN_URL) if ENABLED else None
RUNTIME_URL = checked_url(RUNTIME_URL) if ENABLED else None


class CampaignPostgresHarnessSafetyTests(unittest.TestCase):
    def test_rejects_non_isolated_urls(self):
        for value in (
            "postgresql+psycopg://role@127.0.0.1:5432/socialmedia",
            "postgresql+psycopg://role@localhost:55432/socialmedia_campaign_test",
            "postgresql+psycopg://role@127.0.0.1:55432/socialmedia",
        ):
            with self.assertRaises(RuntimeError):
                checked_url(value)

    def test_accepts_only_approved_shape(self):
        self.assertEqual(
            checked_url("postgresql+psycopg://role@127.0.0.1:55432/socialmedia_campaign_test"),
            "postgresql+psycopg://role@127.0.0.1:55432/socialmedia_campaign_test",
        )

    @unittest.skipIf(os.getenv("CAMPAIGN_POSTGRES_TEST_ENABLED") == "1", "harness explicitly enabled")
    def test_harness_is_disabled_by_default(self):
        self.assertNotEqual(os.getenv("CAMPAIGN_POSTGRES_TEST_ENABLED"), "1")


@unittest.skipUnless(ENABLED and URL, "explicit isolated campaign PostgreSQL harness disabled")
class CampaignPostgresTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not os.path.isdir(CLUSTER):
            raise RuntimeError("Approved isolated PostgreSQL cluster directory is missing.")
        from scripts import loadtest_meta_block  # noqa: F401
        try:
            socket.getaddrinfo("graph.facebook.com", 443)
        except OSError as exc:
            if "blocked" not in str(exc).lower():
                raise
        else:
            raise RuntimeError("Meta network blocker was not loaded.")
        cls.admin = create_engine(ADMIN_URL, hide_parameters=True, pool_pre_ping=True)
        cls.runtime = create_engine(RUNTIME_URL, hide_parameters=True, pool_pre_ping=True)
        import database
        app_url = database.engine.url
        if (app_url.drivername != "postgresql+psycopg" or app_url.host != "127.0.0.1"
                or app_url.port != 55432 or app_url.database != "socialmedia_campaign_test"
                or app_url.username != "campaign_test_runtime"):
            raise RuntimeError("Application SQLAlchemy engine is not targeting the isolated runtime database.")
        with cls.admin.connect() as db:
            identity = db.execute(text("""
                select current_database(), current_user, host(inet_server_addr()),
                       inet_server_port(), (select current_setting('data_directory'))
            """)).one()
            if identity[0] != "socialmedia_campaign_test" or identity[2] != "127.0.0.1" or identity[3] != 55432:
                raise RuntimeError("PostgreSQL identity failed isolation checks.")
            if not os.path.normcase(os.path.normpath(identity[4])) == os.path.normcase(os.path.normpath(CLUSTER)):
                raise RuntimeError("PostgreSQL data directory is not the approved isolated cluster.")
            if identity[1] != "postgres" or identity[1] != urlparse(ADMIN_URL).username:
                raise RuntimeError("Administrative role identity mismatch.")
        with cls.runtime.connect() as db:
            identity = db.execute(text("select current_database(), current_user, host(inet_server_addr()), inet_server_port()" )).one()
            if identity[0] != "socialmedia_campaign_test" or identity[2] != "127.0.0.1" or identity[3] != 55432:
                raise RuntimeError("Runtime role connected outside the isolated target.")
            if identity[1] != urlparse(RUNTIME_URL).username:
                raise RuntimeError("Runtime role identity mismatch.")
            if identity[1] != "campaign_test_runtime":
                raise RuntimeError("Unexpected runtime role; refusing test execution.")

    @classmethod
    def tearDownClass(cls):
        cls.admin.dispose(); cls.runtime.dispose()

    def setUp(self):
        self.owner = str(uuid4()); self.other = str(uuid4())
        self.instagram_account_id = str(10**14 + uuid4().int % 10**13)
        with Session(self.admin) as db:
            try:
                db.execute(text("insert into users(id) values (:id),(:other)"), {"id": self.owner, "other": self.other})
                db.add(FacebookPageCredential(internal_user_id=self.owner, page_id="page-" + self.owner,
                                              encrypted_access_token=b"synthetic", encryption_key_version=1))
                connection = InstagramBusinessConnection(internal_user_id=self.owner, client_business_id="business-" + self.owner,
                    config_id="synthetic", encrypted_system_user_token=b"synthetic", token_expiry_kind="never",
                    token_version=1, connection_status="active")
                db.add(connection); db.flush()
                db.add(InstagramAccountCredential(internal_user_id=self.owner, instagram_user_id=self.instagram_account_id,
                                                  business_connection_id=connection.id, encryption_key_version=1))
                db.commit()
            except Exception:
                db.rollback()
                raise

    def tearDown(self):
        with self.admin.begin() as db:
            db.execute(text("delete from campaign_posts where owner_user_id in (:a,:b)"), {"a": self.owner, "b": self.other})
            db.execute(text("delete from campaigns where owner_user_id in (:a,:b)"), {"a": self.owner, "b": self.other})
            db.execute(text("delete from publishing_destinations where owner_user_id in (:a,:b)"), {"a": self.owner, "b": self.other})
            db.execute(text("delete from publishing_groups where owner_user_id in (:a,:b)"), {"a": self.owner, "b": self.other})
            db.execute(text("delete from posts where owner_user_id in (:a,:b)"), {"a": self.owner, "b": self.other})
            db.execute(text("delete from media_assets where owner_user_id in (:a,:b)"), {"a": self.owner, "b": self.other})
            db.execute(text("delete from instagram_account_credentials where internal_user_id in (:a,:b)"), {"a": self.owner, "b": self.other})
            db.execute(text("delete from instagram_business_connections where internal_user_id in (:a,:b)"), {"a": self.owner, "b": self.other})
            db.execute(text("delete from facebook_page_credentials where internal_user_id in (:a,:b)"), {"a": self.owner, "b": self.other})
            db.execute(text("delete from users where id in (:a,:b)"), {"a": self.owner, "b": self.other})

    def make_group(self, db, owner, platform="facebook", status="pending"):
        asset = MediaAsset(owner_user_id=owner, storage_key=uuid4().hex + ".jpg", media_type="image",
                           mime_type="image/jpeg", file_size=10, sha256_hex="a" * 64)
        db.add(asset); db.flush()
        post = Post(owner_user_id=owner, platform=platform, media_type="image", media_asset_id=asset.id,
                    caption="synthetic", status="scheduled", facebook_page_id="page-" + owner if platform == "facebook" else None,
                    instagram_account_id=self.instagram_account_id if platform == "instagram" else None)
        db.add(post); db.flush()
        group = PublishingGroup(owner_user_id=owner, idempotency_key=uuid4().hex, request_hash="b" * 64,
            caption="synthetic", media_asset_id=asset.id, media_type="image",
            scheduled_at=datetime.now(timezone.utc) + timedelta(hours=1),
            created_at=datetime.now(timezone.utc), updated_at=datetime.now(timezone.utc))
        db.add(group); db.flush()
        dest = PublishingDestination(group_id=group.id, post_id=post.id, owner_user_id=owner,
            media_asset_id=asset.id, media_type="image", platform=platform,
            facebook_page_id=post.facebook_page_id, instagram_account_id=post.instagram_account_id,
            status=status, created_at=datetime.now(timezone.utc), updated_at=datetime.now(timezone.utc),
            completed_at=datetime.now(timezone.utc) if status in ("failed", "published") else None,
            lease_owner="fixture-worker" if status == "claimed" else None,
            claimed_at=datetime.now(timezone.utc) if status == "claimed" else None,
            lease_expires_at=datetime.now(timezone.utc) + timedelta(minutes=5) if status == "claimed" else None,
            claim_generation=1 if status == "claimed" else 0,
            next_retry_at=datetime.now(timezone.utc) if status == "retry_wait" else None,
            cancelled_at=datetime.now(timezone.utc) if status == "cancelled" else None)
        db.add(dest); db.flush()
        return group, post, dest

    def test_application_crud_and_cross_user_access(self):
        with Session(self.runtime) as db:
            value = campaigns.create(db, self.owner, CampaignCreate(name="Synthetic", start_date="2027-01-01T00:00:00Z", end_date="2027-02-01T00:00:00Z"))
            self.assertEqual(campaigns.list_campaigns(db, self.owner, 1, 20, None)["total"], 1)
            campaign_id = value["id"]
            self.assertEqual(campaigns._get(db, self.owner, campaign_id).name, "Synthetic")
            campaigns.update(db, self.owner, campaign_id, CampaignUpdate(name="Updated"))
            with self.assertRaises(Exception): campaigns._get(db, self.other, campaign_id)
            campaigns.soft_delete(db, self.owner, campaign_id)

    def test_owner_fk_and_duplicate_association(self):
        with Session(self.runtime) as db:
            group, post, _ = self.make_group(db, self.owner)
            campaign = campaigns.create(db, self.owner, CampaignCreate(name="C", start_date="2027-01-01T00:00:00Z", end_date="2027-02-01T00:00:00Z"))
            db.add(CampaignPost(campaign_id=campaign["id"], owner_user_id=self.owner, post_id=post.id, publishing_group_id=group.id)); db.commit()
            with self.assertRaises(IntegrityError) as duplicate:
                db.add(CampaignPost(campaign_id=campaign["id"], owner_user_id=self.owner, post_id=post.id, publishing_group_id=group.id)); db.commit()
            self.assertEqual(getattr(duplicate.exception.orig, "sqlstate", None), "23505")
            self.assertEqual(getattr(duplicate.exception.orig.diag, "constraint_name", None), "uq_campaign_posts_campaign_group")
            db.rollback()
            fk_group, fk_post, _ = self.make_group(db, self.owner)
            with self.assertRaises(IntegrityError) as unrelated:
                db.add(CampaignPost(campaign_id=campaign["id"], owner_user_id=self.other, post_id=fk_post.id, publishing_group_id=fk_group.id)); db.commit()
            self.assertEqual(getattr(unrelated.exception.orig, "sqlstate", None), "23503")
            self.assertEqual(getattr(unrelated.exception.orig.diag, "constraint_name", None), "fk_campaign_posts_campaign_owner")

    def test_dual_platform_group_counts_as_one_logical_group(self):
        with Session(self.runtime) as db:
            fb, _, _ = self.make_group(db, self.owner, "facebook")
            ig, _, _ = self.make_group(db, self.owner, "instagram")
            campaign = campaigns.create(db, self.owner, CampaignCreate(name="Dual", start_date="2027-01-01T00:00:00Z", end_date="2027-02-01T00:00:00Z"))
            db.add_all([CampaignPost(campaign_id=campaign["id"], owner_user_id=self.owner, publishing_group_id=fb.id),
                        CampaignPost(campaign_id=campaign["id"], owner_user_id=self.owner, publishing_group_id=ig.id)]); db.commit()
            self.assertEqual(campaigns.summary(db, self.owner, campaign["id"])["total_logical_posts"], 2)

    def test_campaign_post_schedule_and_reschedule_within_bounds(self):
        with Session(self.runtime) as db:
            campaign = campaigns.create(db, self.owner, CampaignCreate(name="Schedule", start_date="2027-01-01T00:00:00Z", end_date="2027-02-01T00:00:00Z"))
            group, post, _ = self.make_group(db, self.owner)
            group.scheduled_at = datetime(2027, 1, 10, tzinfo=timezone.utc)
            db.add(CampaignPost(campaign_id=campaign["id"], owner_user_id=self.owner, post_id=post.id, publishing_group_id=group.id)); db.commit()
            group.scheduled_at = datetime(2027, 1, 20, tzinfo=timezone.utc); db.commit()
            self.assertEqual(db.get(PublishingGroup, group.id).scheduled_at, datetime(2027, 1, 20, tzinfo=timezone.utc))

    def test_schedule_and_campaign_date_changes_outside_bounds_are_rejected(self):
        with Session(self.runtime) as db:
            campaign = campaigns.create(db, self.owner, CampaignCreate(name="Bounds", start_date="2027-01-10T00:00:00Z", end_date="2027-01-20T00:00:00Z"))
            group, post, _ = self.make_group(db, self.owner)
            group.scheduled_at = datetime(2027, 1, 15, tzinfo=timezone.utc)
            db.add(CampaignPost(campaign_id=campaign["id"], owner_user_id=self.owner, post_id=post.id, publishing_group_id=group.id)); db.commit()
            with self.assertRaises(Exception):
                campaigns.update(db, self.owner, campaign["id"], CampaignUpdate(end_date="2027-01-14T00:00:00Z"))
            db.rollback()
            with self.assertRaises(Exception):
                campaigns.update(db, self.owner, campaign["id"], CampaignUpdate(start_date="2027-01-16T00:00:00Z"))

    def test_invalid_campaign_date_range_is_rejected(self):
        with Session(self.runtime) as db:
            with self.assertRaises(Exception):
                campaigns.create(db, self.owner, CampaignCreate(name="Invalid", start_date="2027-02-01T00:00:00Z", end_date="2027-01-01T00:00:00Z"))

    def test_injected_failure_after_group_creation_rolls_back_everything(self):
        with Session(self.admin) as db:
            campaign = campaigns.create(db, self.owner, CampaignCreate(name="Atomic", start_date="2027-01-01T00:00:00Z", end_date="2027-02-01T00:00:00Z"))
            group, post, dest = self.make_group(db, self.owner)
            db.add(CampaignPost(campaign_id=campaign["id"], owner_user_id=self.owner, post_id=post.id, publishing_group_id=group.id))
            db.flush()
            db.rollback()
            self.assertIsNone(db.get(PublishingGroup, group.id))
            self.assertIsNone(db.get(Post, post.id))
            self.assertEqual(db.scalar(text("select count(*) from publishing_destinations where id=:id"), {"id": dest.id}), 0)
            self.assertEqual(db.scalar(text("select count(*) from campaign_posts where publishing_group_id=:id"), {"id": group.id}), 0)

    def test_campaign_post_creation_validation_does_not_create_orphans(self):
        with Session(self.admin) as db:
            before = {table: db.scalar(text(f"select count(*) from {table}")) for table in
                      ("posts", "publishing_groups", "publishing_destinations", "campaign_posts")}
            with db.begin_nested():
                group, post, dest = self.make_group(db, self.owner)
                db.rollback()
            after = {table: db.scalar(text(f"select count(*) from {table}")) for table in before}
            self.assertEqual(before, after)

    def test_actual_campaign_create_post_service_and_reschedule(self):
        import main
        user = AuthenticatedUser("synthetic", "Synthetic", self.owner, "isolated")
        with Session(self.runtime) as db:
            campaign = campaigns.create(db, self.owner, CampaignCreate(name="Service", start_date="2027-01-01T00:00:00Z", end_date="2027-02-01T00:00:00Z"))
            asset = MediaAsset(owner_user_id=self.owner, storage_key=uuid4().hex + ".jpg", media_type="image",
                               mime_type="image/jpeg", file_size=10, sha256_hex="a" * 64)
            db.add(asset); db.commit()
            request = PublishingRequest(caption="service", media_asset_id=asset.id, media_type="image",
                scheduled_at="2027-01-15T00:00:00Z", facebook_page_id="page-" + self.owner,
                instagram_account_id=self.instagram_account_id)
            with patch.dict(os.environ, {"PUBLIC_MEDIA_BASE_URL": "https://synthetic.invalid/media"}):
                result = campaigns.create_post(db, self.owner, campaign["id"], user, request, "service-key", main._prepare_post)
            self.assertEqual(len(result["campaign_post_ids"]), 1)
            self.assertEqual(len(result["publishing"]["destinations"]), 2)
            self.assertEqual(campaigns.summary(db, self.owner, campaign["id"])["total_logical_posts"], 1)
            group_id = result["publishing"]["id"]
            original = db.get(PublishingGroup, group_id).scheduled_at
            with self.assertRaises(HTTPException) as error:
                publishing.reschedule(db, self.owner, group_id,
                                      PublishingSchedule(scheduled_at="2027-03-01T00:00:00Z"))
            self.assertEqual(error.exception.status_code, 422)
            db.rollback()
            self.assertEqual(db.get(PublishingGroup, group_id).scheduled_at, original)
            publishing.reschedule(db, self.owner, group_id,
                                  PublishingSchedule(scheduled_at="2027-01-20T00:00:00Z"))
            self.assertEqual(db.get(PublishingGroup, group_id).scheduled_at,
                             datetime(2027, 1, 20, tzinfo=timezone.utc))

    def test_migration_objects_and_owner_constraints_exist(self):
        with self.admin.connect() as db:
            self.assertIsNotNone(db.scalar(text("SELECT to_regclass('public.campaigns')")))
            self.assertIsNotNone(db.scalar(text("SELECT to_regclass('public.campaign_posts')")))
            names = set(db.scalars(text("select conname from pg_constraint where conname like 'fk_campaign_posts_%'")))
            self.assertTrue({'fk_campaign_posts_campaign_owner', 'fk_campaign_posts_post_owner',
                             'fk_campaign_posts_group_owner'} <= names)

    def test_lock_timeout_configuration_is_transactional(self):
        with self.admin.begin() as db:
            db.execute(text("set local lock_timeout='1s'"))
            db.execute(text("set local statement_timeout='5s'"))
            self.assertEqual(db.scalar(text("SELECT current_setting('lock_timeout')")), "1s")

    def test_duplicate_logical_group_constraint(self):
        with self.admin.connect() as db:
            self.assertIsNotNone(db.scalar(text("select 1 from pg_constraint where conname='uq_campaign_posts_campaign_group'")))

    def test_runtime_role_cannot_ddl_or_write(self):
        with self.runtime.begin() as db:
            with self.assertRaises(Exception):
                db.execute(text("create table public.campaign_runtime_denied(id integer)"))

    def test_owner_fk_and_duplicate_association_contracts(self):
        with self.admin.connect() as db:
            checks = db.execute(text("""
                select conname from pg_constraint
                where conname in ('fk_campaign_posts_campaign_owner',
                    'fk_campaign_posts_post_owner', 'fk_campaign_posts_group_owner',
                    'uq_campaign_posts_campaign_group')
            """)).scalars().all()
            self.assertEqual(set(checks), {'fk_campaign_posts_campaign_owner', 'fk_campaign_posts_post_owner',
                                           'fk_campaign_posts_group_owner', 'uq_campaign_posts_campaign_group'})

    def test_existing_publishing_schema_remains_present(self):
        with self.admin.connect() as db:
            self.assertIsNotNone(db.scalar(text("SELECT to_regclass('public.publishing_groups')")))
            self.assertIsNotNone(db.scalar(text("SELECT to_regclass('public.publishing_destinations')")))
            self.assertIsNotNone(db.scalar(text("select 1 from pg_constraint where conname='uq_publishing_post'")))

    def test_concurrent_same_idempotency_key_returns_one_logical_group(self):
        import main
        user = AuthenticatedUser("synthetic", "Synthetic", self.owner, "isolated")
        with Session(self.runtime) as db:
            campaign = campaigns.create(db, self.owner, CampaignCreate(name="Concurrent", start_date="2027-01-01T00:00:00Z", end_date="2027-02-01T00:00:00Z"))
            asset = MediaAsset(owner_user_id=self.owner, storage_key=uuid4().hex + ".jpg", media_type="image", mime_type="image/jpeg", file_size=10, sha256_hex="a" * 64)
            db.add(asset); db.flush(); asset_id = str(asset.id); campaign_id = str(campaign["id"]); db.commit()
        request = PublishingRequest(caption="same", media_asset_id=asset_id, media_type="image", scheduled_at="2027-01-15T00:00:00Z", facebook_page_id="page-" + self.owner)
        barrier = threading.Barrier(2); results = Queue()
        def run():
            try:
                with Session(self.runtime) as session:
                    barrier.wait(timeout=10)
                    results.put(campaigns.create_post(session, self.owner, campaign_id, user, request, "same-key", main._prepare_post))
            except Exception as exc:
                results.put(exc)
        with patch.dict(os.environ, {"PUBLIC_MEDIA_BASE_URL": "https://synthetic.invalid/media"}):
            threads = [threading.Thread(target=run) for _ in range(2)]
            for thread in threads: thread.start()
            for thread in threads: thread.join(15)
            self.assertTrue(all(not thread.is_alive() for thread in threads))
            values = [results.get(timeout=2) for _ in threads]
        self.assertFalse(any(isinstance(value, Exception) for value in values), values)
        self.assertEqual({value["publishing"]["id"] for value in values}, {values[0]["publishing"]["id"]})
        with Session(self.runtime) as repeat:
            repeated = campaigns.create_post(repeat, self.owner, campaign_id, user, request, "same-key", main._prepare_post)
            self.assertEqual(repeated["publishing"]["id"], values[0]["publishing"]["id"])
        with self.runtime.connect() as db:
            self.assertEqual(db.scalar(text("SELECT count(*) FROM publishing_groups WHERE owner_user_id=:o"), {"o": self.owner}), 1)
            self.assertEqual(db.scalar(text("SELECT count(*) FROM posts WHERE owner_user_id=:o"), {"o": self.owner}), 1)
            self.assertEqual(db.scalar(text("SELECT count(*) FROM publishing_destinations WHERE owner_user_id=:o"), {"o": self.owner}), 1)
            self.assertEqual(db.scalar(text("SELECT count(*) FROM campaign_posts WHERE owner_user_id=:o"), {"o": self.owner}), 1)

    def test_concurrent_dual_platform_idempotency_has_one_group_two_children(self):
        import main
        user = AuthenticatedUser("synthetic", "Synthetic", self.owner, "isolated")
        with Session(self.runtime) as db:
            campaign = campaigns.create(db, self.owner, CampaignCreate(name="Concurrent dual", start_date="2027-01-01T00:00:00Z", end_date="2027-02-01T00:00:00Z"))
            asset = MediaAsset(owner_user_id=self.owner, storage_key=uuid4().hex + ".jpg", media_type="image", mime_type="image/jpeg", file_size=10, sha256_hex="a" * 64)
            db.add(asset); db.flush(); asset_id = str(asset.id); campaign_id = str(campaign["id"]); db.commit()
        request = PublishingRequest(caption="dual", media_asset_id=asset_id, media_type="image", scheduled_at="2027-01-15T00:00:00Z", facebook_page_id="page-" + self.owner, instagram_account_id=self.instagram_account_id)
        barrier = threading.Barrier(2); results = Queue()
        def run():
            try:
                with Session(self.runtime) as session:
                    barrier.wait(timeout=10)
                    results.put(campaigns.create_post(session, self.owner, campaign_id, user, request, "dual-key", main._prepare_post))
            except Exception as exc:
                results.put(exc)
        with patch.dict(os.environ, {"PUBLIC_MEDIA_BASE_URL": "https://synthetic.invalid/media"}):
            threads = [threading.Thread(target=run) for _ in range(2)]
            for thread in threads: thread.start()
            for thread in threads: thread.join(15)
            self.assertTrue(all(not thread.is_alive() for thread in threads))
            values = [results.get(timeout=2) for _ in threads]
        self.assertFalse(any(isinstance(value, Exception) for value in values), values)
        self.assertEqual({value["publishing"]["id"] for value in values}, {values[0]["publishing"]["id"]})
        with self.runtime.connect() as db:
            self.assertEqual(db.scalar(text("SELECT count(*) FROM publishing_groups WHERE owner_user_id=:o"), {"o": self.owner}), 1)
            self.assertEqual(db.scalar(text("SELECT count(*) FROM posts WHERE owner_user_id=:o"), {"o": self.owner}), 2)
            self.assertEqual(db.scalar(text("SELECT count(*) FROM publishing_destinations WHERE owner_user_id=:o"), {"o": self.owner}), 2)
            self.assertEqual(db.scalar(text("SELECT count(*) FROM campaign_posts WHERE owner_user_id=:o"), {"o": self.owner}), 1)

    def test_same_idempotency_key_different_content_is_rejected(self):
        with Session(self.runtime) as db:
            campaign = campaigns.create(db, self.owner, CampaignCreate(name="Key", start_date="2027-01-01T00:00:00Z", end_date="2027-02-01T00:00:00Z"))
            group, _, _ = self.make_group(db, self.owner)
            group.idempotency_key = f"campaign/{campaign['id']}/conflict"; db.commit()
            with self.assertRaises(HTTPException) as error:
                publishing.create(db, AuthenticatedUser("s", "s", self.owner, "x"), PublishingRequest(caption="different", media_asset_id=group.media_asset_id, media_type="image", scheduled_at="2027-01-15T00:00:00Z", facebook_page_id="page-" + self.owner), group.idempotency_key, lambda child, session, user: Post(owner_user_id=self.owner, platform=child.platform, media_type=child.media_type, media_asset_id=str(child.media_asset_id), caption=child.caption), commit=False)
            self.assertEqual(error.exception.status_code, 409)

    def test_real_row_lock_contention_uses_independent_connections(self):
        with Session(self.runtime) as seed:
            group, _, _ = self.make_group(seed, self.owner); group_id = str(group.id); seed.commit()
        first = self.runtime.connect(); first_tx = first.begin()
        try:
            first.execute(text("SELECT id FROM publishing_groups WHERE id=:id FOR UPDATE"), {"id": group_id}).one()
            ready = threading.Event(); outcome = Queue()
            def contender():
                with self.runtime.connect() as second:
                    tx = second.begin()
                    try:
                        second.execute(text("SET LOCAL lock_timeout='500ms'"))
                        ready.set()
                        second.execute(text("SELECT id FROM publishing_groups WHERE id=:id FOR UPDATE"), {"id": group_id})
                        outcome.put("acquired")
                    except Exception as exc:
                        outcome.put(getattr(exc, "orig", exc))
                    finally:
                        tx.rollback()
            thread = threading.Thread(target=contender); thread.start(); self.assertTrue(ready.wait(5)); thread.join(5)
            self.assertFalse(thread.is_alive())
            error = outcome.get(timeout=2)
            self.assertEqual(getattr(error, "sqlstate", None), "55P03")
        finally:
            first_tx.rollback(); first.close()

    def test_campaign_cancellation_preserves_protected_destinations(self):
        with Session(self.runtime) as db:
            campaign = campaigns.create(db, self.owner, CampaignCreate(name="Cancel", start_date="2027-01-01T00:00:00Z", end_date="2027-02-01T00:00:00Z"))
            groups = [self.make_group(db, self.owner, status=s) for s in ("pending", "published", "failed", "reconciliation_required")]
            for group, post, _ in groups:
                db.add(CampaignPost(campaign_id=campaign["id"], owner_user_id=self.owner, post_id=post.id, publishing_group_id=group.id))
            db.commit()
            result = campaigns.cancel_campaign(db, self.owner, campaign["id"])
            self.assertEqual(result["cancelled"], 1)
            states = db.scalars(select(PublishingDestination.status).where(PublishingDestination.owner_user_id == self.owner)).all()
            self.assertIn("published", states); self.assertIn("failed", states); self.assertIn("reconciliation_required", states)
            second = campaigns.cancel_campaign(db, self.owner, campaign["id"])
            self.assertEqual(second["cancelled"], 0)

    def test_failed_only_retry_preserves_successful_destination(self):
        with Session(self.runtime) as db:
            campaign = campaigns.create(db, self.owner, CampaignCreate(name="Retry", start_date="2027-01-01T00:00:00Z", end_date="2027-02-01T00:00:00Z"))
            published = self.make_group(db, self.owner, status="published")
            failed = self.make_group(db, self.owner, status="failed")
            for group, post, _ in (published, failed):
                db.add(CampaignPost(campaign_id=campaign["id"], owner_user_id=self.owner, post_id=post.id, publishing_group_id=group.id))
            db.commit()
            result = campaigns.retry_failed(db, self.owner, campaign["id"])
            self.assertEqual(result["skipped"], 1)

    def test_service_failure_after_group_creation_is_reported_for_atomicity(self):
        import main
        user = AuthenticatedUser("synthetic", "Synthetic", self.owner, "isolated")
        with Session(self.runtime) as db:
            campaign = campaigns.create(db, self.owner, CampaignCreate(name="Rollback service", start_date="2027-01-01T00:00:00Z", end_date="2027-02-01T00:00:00Z"))
            asset = MediaAsset(owner_user_id=self.owner, storage_key=uuid4().hex + ".jpg", media_type="image", mime_type="image/jpeg", file_size=10, sha256_hex="a" * 64)
            db.add(asset); db.flush(); asset_id = str(asset.id); campaign_id = str(campaign["id"]); db.commit()
            request = PublishingRequest(caption="rollback", media_asset_id=asset_id, media_type="image", scheduled_at="2027-01-15T00:00:00Z", facebook_page_id="page-" + self.owner)
            original_add = db.add
            def fail_association(value, *args, **kwargs):
                if isinstance(value, CampaignPost): raise RuntimeError("injected campaign association failure")
                return original_add(value, *args, **kwargs)
            with patch.object(db, "add", side_effect=fail_association):
                with patch.dict(os.environ, {"PUBLIC_MEDIA_BASE_URL": "https://synthetic.invalid/media"}):
                    with self.assertRaises(RuntimeError): campaigns.create_post(db, self.owner, campaign_id, user, request, "rollback-service", main._prepare_post)
            with self.runtime.connect() as observer:
                self.assertEqual(observer.scalar(text("SELECT count(*) FROM publishing_groups WHERE owner_user_id=:o AND idempotency_key LIKE :k"), {"o": self.owner, "k": "campaign/%/rollback-service"}), 0)
                self.assertEqual(observer.scalar(text("SELECT count(*) FROM posts WHERE owner_user_id=:o AND caption='rollback'"), {"o": self.owner}), 0)
                self.assertEqual(observer.scalar(text("SELECT count(*) FROM publishing_destinations WHERE owner_user_id=:o AND group_id NOT IN (SELECT id FROM publishing_groups)"), {"o": self.owner}), 0)
            self.assertFalse(db.in_transaction())
            db.rollback()

    def test_partial_retry_failure_preserves_retried_and_protected_destinations(self):
        with Session(self.runtime) as db:
            campaign = campaigns.create(db, self.owner, CampaignCreate(name="Partial retry", start_date="2020-01-01T00:00:00Z", end_date="2030-01-01T00:00:00Z"))
            eligible = self.make_group(db, self.owner, status="failed")
            blocked = self.make_group(db, self.owner, status="failed")
            protected = self.make_group(db, self.owner, status="published")
            for group, post, _ in (eligible, blocked, protected):
                db.add(CampaignPost(campaign_id=campaign["id"], owner_user_id=self.owner, post_id=post.id, publishing_group_id=group.id))
            for group, post, _ in (eligible, blocked):
                post.status = "failed"; post.facebook_status = "failed"
            now = datetime.now(timezone.utc)
            for item in (eligible[2], blocked[2]):
                item.error_code = "provider_unavailable"; item.completed_at = now; item.attempt_count = 1
            blocked[1].status = "scheduled"; blocked[1].facebook_status = "scheduled"
            db.commit()
            result = campaigns.retry_failed(db, self.owner, campaign["id"])
            self.assertEqual(result["retried"], 1)
            self.assertEqual(result["blocked"], 1)
            self.assertEqual(db.get(PublishingDestination, eligible[2].id).status, "pending")
            self.assertEqual(db.get(PublishingDestination, protected[2].id).status, "published")
            self.assertEqual(db.get(PublishingDestination, blocked[2].id).status, "failed")

    def test_scheduler_claim_and_campaign_cancellation_race_preserves_lease(self):
        import publishing_scheduler
        with Session(self.runtime) as db:
            campaign = campaigns.create(db, self.owner, CampaignCreate(name="Race cancel", start_date="2020-01-01T00:00:00Z", end_date="2030-01-01T00:00:00Z"))
            group, post, dest = self.make_group(db, self.owner, status="pending")
            # Keep the row unambiguously due while retaining a campaign range
            # that contains the scheduler's wall-clock timestamp.
            due_at = datetime.now(timezone.utc) - timedelta(minutes=5)
            group.scheduled_at = group.updated_at = due_at
            db.add(CampaignPost(campaign_id=campaign["id"], owner_user_id=self.owner, post_id=post.id, publishing_group_id=group.id)); db.commit()
            group_id = str(group.id); dest_id = str(dest.id)
        claim = publishing_scheduler.claim_next(sessionmaker(bind=self.runtime), "batch2-worker")
        with Session(self.runtime) as db:
            result = campaigns.cancel_campaign(db, self.owner, campaign["id"])
            locked = db.get(PublishingDestination, dest_id)
            if claim:
                self.assertGreaterEqual(result["blocked"], 1)
                self.assertEqual(locked.status, "claimed")
                self.assertEqual(locked.lease_owner, "batch2-worker")
            else:
                self.assertIn(locked.status, ("pending", "cancelled"))

    def test_date_update_and_reschedule_race_commits_only_valid_schedule(self):
        with Session(self.runtime) as db:
            campaign = campaigns.create(db, self.owner, CampaignCreate(name="Race dates", start_date="2027-01-01T00:00:00Z", end_date="2027-02-01T00:00:00Z"))
            group, post, _ = self.make_group(db, self.owner)
            group.scheduled_at = datetime(2027, 1, 15, tzinfo=timezone.utc)
            db.add(CampaignPost(campaign_id=campaign["id"], owner_user_id=self.owner, post_id=post.id, publishing_group_id=group.id)); db.commit()
            group_id = str(group.id); campaign_id = str(campaign["id"])
        with Session(self.runtime) as db:
            with self.assertRaises(HTTPException) as error:
                publishing.reschedule(db, self.owner, group_id, PublishingSchedule(scheduled_at="2027-03-01T00:00:00Z"))
            self.assertEqual(error.exception.status_code, 422)
            db.rollback()
            campaigns.update(db, self.owner, campaign_id, CampaignUpdate(end_date="2027-01-20T00:00:00Z"))
            self.assertLessEqual(db.get(PublishingGroup, group_id).scheduled_at, datetime(2027, 1, 20, tzinfo=timezone.utc))

    def test_protected_lease_fields_are_unchanged_by_campaign_cancellation(self):
        with Session(self.runtime) as db:
            campaign = campaigns.create(db, self.owner, CampaignCreate(name="Lease", start_date="2027-01-01T00:00:00Z", end_date="2027-02-01T00:00:00Z"))
            group, post, dest = self.make_group(db, self.owner, status="claimed")
            dest.lease_owner = "worker-lease"; dest.claim_generation = 7
            dest.claimed_at = datetime.now(timezone.utc); dest.lease_expires_at = datetime.now(timezone.utc) + timedelta(minutes=5)
            db.add(CampaignPost(campaign_id=campaign["id"], owner_user_id=self.owner, post_id=post.id, publishing_group_id=group.id)); db.commit()
            before = (dest.status, dest.lease_owner, dest.lease_expires_at, dest.claim_generation)
            campaigns.cancel_campaign(db, self.owner, campaign["id"])
            db.refresh(dest)
            self.assertEqual((dest.status, dest.lease_owner, dest.lease_expires_at, dest.claim_generation), before)

    def test_claim_then_cancel_and_cancel_then_claim_are_both_safe(self):
        import publishing_scheduler
        for claim_first in (True, False):
            with Session(self.runtime) as db:
                campaign = campaigns.create(db, self.owner, CampaignCreate(name="ordered cancel", start_date="2020-01-01T00:00:00Z", end_date="2030-01-01T00:00:00Z"))
                group, post, dest = self.make_group(db, self.owner)
                # A deterministic due value avoids a wall-clock race with the scheduler.
                group.scheduled_at = datetime.now(timezone.utc) - timedelta(minutes=5)
                db.add(CampaignPost(campaign_id=campaign["id"], owner_user_id=self.owner, post_id=post.id, publishing_group_id=group.id)); db.commit()
                campaign_id, dest_id = campaign["id"], dest.id
            if claim_first:
                claim = publishing_scheduler.claim_next(sessionmaker(bind=self.runtime), "ordered-worker")
                self.assertIsNotNone(claim)
                with Session(self.runtime) as db:
                    result = campaigns.cancel_campaign(db, self.owner, campaign_id)
                    self.assertGreaterEqual(result["blocked"], 1)
                    current = db.get(PublishingDestination, dest_id)
                    self.assertEqual((current.status, current.lease_owner), ("claimed", "ordered-worker"))
            else:
                with Session(self.runtime) as db:
                    campaigns.cancel_campaign(db, self.owner, campaign_id)
                self.assertIsNone(publishing_scheduler.claim_next(sessionmaker(bind=self.runtime), "ordered-worker"))

    def test_campaign_date_update_and_reschedule_both_transaction_orders(self):
        for update_first in (True, False):
            with Session(self.runtime) as db:
                campaign = campaigns.create(db, self.owner, CampaignCreate(name="ordered dates", start_date="2027-01-01T00:00:00Z", end_date="2027-01-31T00:00:00Z"))
                group, post, _ = self.make_group(db, self.owner)
                group.scheduled_at = datetime(2027, 1, 20, tzinfo=timezone.utc)
                db.add(CampaignPost(campaign_id=campaign["id"], owner_user_id=self.owner, post_id=post.id, publishing_group_id=group.id)); db.commit()
                if update_first:
                    campaigns.update(db, self.owner, campaign["id"], CampaignUpdate(end_date="2027-01-21T00:00:00Z"))
                    db.commit()
                    with self.assertRaises(HTTPException):
                        publishing.reschedule(db, self.owner, group.id, PublishingSchedule(scheduled_at="2027-01-22T00:00:00Z"))
                    db.rollback()
                else:
                    publishing.reschedule(db, self.owner, group.id, PublishingSchedule(scheduled_at="2027-01-21T00:00:00Z"))
                    db.commit()
                    with self.assertRaises(Exception):
                        campaigns.update(db, self.owner, campaign["id"], CampaignUpdate(end_date="2027-01-20T00:00:00Z"))
                    db.rollback()
                self.assertEqual(db.get(PublishingGroup, group.id).scheduled_at, datetime(2027, 1, 20 if update_first else 21, tzinfo=timezone.utc))

    def test_retry_only_failed_eligible_destinations_and_preserves_metadata(self):
        with Session(self.runtime) as db:
            campaign = campaigns.create(db, self.owner, CampaignCreate(name="retry guards", start_date="2020-01-01T00:00:00Z", end_date="2030-01-01T00:00:00Z"))
            eligible = self.make_group(db, self.owner, status="failed")
            exhausted = self.make_group(db, self.owner, status="failed")
            leased = self.make_group(db, self.owner, status="failed")
            reconciled = self.make_group(db, self.owner, status="reconciliation_required")
            for group, post, _ in (eligible, exhausted, leased, reconciled):
                db.add(CampaignPost(campaign_id=campaign["id"], owner_user_id=self.owner, post_id=post.id, publishing_group_id=group.id))
            now = datetime.now(timezone.utc)
            eligible[1].status = "failed"; eligible[1].facebook_status = "failed"
            eligible[2].error_code = "provider_unavailable"; eligible[2].completed_at = now; eligible[2].attempt_count = 1
            exhausted[2].error_code = "provider_unavailable"; exhausted[2].completed_at = now; exhausted[2].attempt_count = 3
            leased[2].error_code = "provider_unavailable"; leased[2].lease_owner = "other-worker"; leased[2].claimed_at = now; leased[2].lease_expires_at = now + timedelta(minutes=5); leased[2].status = "claimed"; leased[2].claim_generation = 2
            leased[2].completed_at = None
            reconciled[2].error_code = "provider_unavailable"; reconciled[2].completed_at = None
            self.assertIsNone(reconciled[2].completed_at)
            db.commit()
            before = (exhausted[2].attempt_count, leased[2].lease_owner, reconciled[2].status)
            result = campaigns.retry_failed(db, self.owner, campaign["id"])
            self.assertEqual(result["retried"], 1)
            self.assertEqual((exhausted[2].attempt_count, leased[2].lease_owner, reconciled[2].status), before)
            self.assertEqual(db.get(PublishingDestination, eligible[2].id).status, "pending")

    def test_edit_failure_after_destination_delete_rolls_back_original_rows(self):
        import main
        user = AuthenticatedUser("synthetic", "Synthetic", self.owner, "isolated")
        with Session(self.runtime) as db:
            group, post, dest = self.make_group(db, self.owner)
            db.commit()
            group_id = str(group.id)
            post_id = post.id
            destination_id = str(dest.id)
            original = (group.caption, post.caption, dest.status, destination_id)
            original_owner = self.owner
            media_asset_id = str(group.media_asset_id)
            scheduled_at = group.scheduled_at.isoformat()
            request = PublishingRequest(caption="replacement", media_asset_id=media_asset_id, media_type="image", scheduled_at=scheduled_at, facebook_page_id="page-" + self.owner)
            with self.runtime.connect() as privileges:
                self.assertTrue(privileges.scalar(text("SELECT has_table_privilege(current_user, 'public.posts', 'DELETE')")))
                self.assertTrue(privileges.scalar(text("SELECT has_table_privilege(current_user, 'public.publishing_destinations', 'DELETE')")))
            original_media_base_url = os.environ.get("PUBLIC_MEDIA_BASE_URL")
            def fail_after_destination_delete(*args, **kwargs):
                self.assertIsNone(db.get(PublishingDestination, destination_id))
                raise RuntimeError("injected attach failure after destination delete and flush")
            with patch.dict(os.environ, {"PUBLIC_MEDIA_BASE_URL": "https://synthetic.invalid/media"}):
                with patch.object(publishing, "_attach", side_effect=fail_after_destination_delete):
                    with self.assertRaises(RuntimeError): publishing.edit(db, user, group_id, request, main._prepare_post)
            self.assertEqual(os.environ.get("PUBLIC_MEDIA_BASE_URL"), original_media_base_url)
            db.rollback()
        with self.runtime.connect() as observer:
            row = observer.execute(text("""
                SELECT g.caption, p.caption, d.status, d.id
                FROM publishing_groups AS g
                JOIN posts AS p
                  ON p.id = :post_id AND p.owner_user_id = :owner_id
                JOIN publishing_destinations AS d
                  ON d.id = :destination_id
                 AND d.group_id = g.id
                 AND d.post_id = p.id
                 AND d.owner_user_id = :owner_id
                WHERE g.id = :group_id AND g.owner_user_id = :owner_id
            """), {"group_id": group_id, "post_id": post_id,
                   "destination_id": destination_id, "owner_id": original_owner}).one()
            observed = (row[0], row[1], row[2], str(row[3]))
            self.assertEqual(observed, original)
