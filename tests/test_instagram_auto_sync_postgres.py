"""Opt-in PostgreSQL checks. Run only via the restricted -AutoSync runner."""
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import insert, inspect, select, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.schema import CreateIndex, CreateTable

import instagram_auto_sync as consent
import instagram_auto_sync_worker as worker
import instagram_sync_dispatch as dispatch
import instagram_sync_pipeline as pipeline
import publishing
import publishing_scheduler as scheduler
from media_quota import enforce_media_storage_quota
from instagram_media_discovery import Source, SyncError
from models import (
    FacebookPageCredential as Page, FacebookReelJob as Reel, InstagramAccountCredential as Account,
    InstagramBusinessConnection as Business, InstagramAutoSyncItem as Item,
    InstagramAutoSyncSettings as Settings, MediaAsset, Post, PublishingDestination as Dest,
    PublishingGroup as Group, User,
)
from tests.test_facebook_reel_postgres import reel_statements
from tests.test_instagram_publishing_postgres import InstagramPostgresFixture, TIMEOUT


def sync_statements(schema):
    # The 014 helper validates both the generated schema name and the entire 013/014 chain.
    baseline = reel_statements(schema)
    path = Path(__file__).resolve().parents[1] / "migrations/postgres/015_add_instagram_auto_sync.sql"
    sql = "\n".join(s for s in path.read_text(encoding="utf-8").splitlines() if not s.startswith("--"))
    objects = [CreateIndex(i) for i in Dest.__table__.indexes if i.name == "uq_ig_sync_destination"]
    for model in (Settings, Item):
        objects.append(CreateTable(model.__table__))
        objects.extend(CreateIndex(i) for i in sorted(model.__table__.indexes, key=lambda i: i.name))
    approved = [str(obj.compile(dialect=postgresql.dialect(), schema_translate_map={None: "public"},
                                render_schema_translate=True)).strip() for obj in objects]
    if [s.split() for s in sql.split(";")] != [s.split() for s in ["BEGIN", *approved, "COMMIT", ""]]:
        raise ValueError("Unexpected migration 015 SQL")
    mapped = [s.strip().replace("public.", schema + ".") for s in sql.split(";")[1:-2]]
    if any("public." in s or schema + "." not in s for s in mapped):
        raise ValueError("Migration escaped test schema")
    return baseline, mapped


class AutoSyncMigrationGuardTests(unittest.TestCase):
    def test_requires_disposable_schema_and_reviewed_statements(self):
        schema = "test_instagram011_publish_" + uuid4().hex
        for invalid in ("public", "pg_catalog", schema + ".public", schema + ";"):
            with self.assertRaises(ValueError):
                sync_statements(invalid)
        old, new = sync_statements(schema)
        self.assertTrue(all(schema + "." in s and "public." not in s for s in old + new))
        self.assertEqual(sum(s.startswith("CREATE TABLE") for s in new), 2)
        original = Path.read_text
        def tamper(path, *args, **kwargs):
            sql = original(path, *args, **kwargs)
            return sql + " SELECT 1;" if path.name.startswith("015_") else sql
        with patch.object(Path, "read_text", tamper), self.assertRaises(ValueError):
            sync_statements(schema)

    def test_unittest_runs_cleanup_after_failure(self):
        events = []
        class FailingFixture(InstagramPostgresFixture, unittest.TestCase):
            @classmethod
            def drop_schema(cls):
                events.append("drop")

            def test_failure(self):
                self.fail("synthetic failure")

        with (patch.dict(os.environ, PYTHON_DOTENV_DISABLED="1", DATABASE_URL="sqlite:///:memory:"),
              patch("tests.test_instagram_publishing_postgres.create_engine") as engine):
            engine.return_value.dispose.side_effect = lambda: events.append("dispose")
            with patch.object(FailingFixture, "create_tables"):
                result = unittest.defaultTestLoader.loadTestsFromTestCase(FailingFixture).run(unittest.TestResult())
        self.assertEqual(len(result.failures), 1)
        self.assertEqual(events, ["drop", "dispose"])


@unittest.skipUnless(os.getenv("RUN_SYNC_015_TESTS") == "1", "Use the isolated -AutoSync runner")
class AutoSyncPostgresTests(InstagramPostgresFixture, unittest.TestCase):
    @classmethod
    def create_tables(cls, conn, metadata):
        old, new = sync_statements(cls.schema)
        later = {m.__table__ for m in (Group, Dest, Reel, Settings, Item)}
        metadata.create_all(conn, tables=[t for t in metadata.sorted_tables if t not in later])
        for statement in old:
            conn.exec_driver_sql(statement)
        now = datetime.now(timezone.utc)
        owner, asset, group = (str(uuid4()) for _ in range(3))
        conn.execute(insert(User).values(id=owner))
        conn.execute(insert(Page).values(internal_user_id=owner, page_id="123", encrypted_access_token=b"fixture"))
        binding = dict(owner_user_id=owner, media_type="reel")
        conn.execute(insert(MediaAsset).values(**binding, id=asset, storage_key=uuid4().hex + ".mp4",
                     mime_type="video/mp4", file_size=128, sha256_hex="a"*64))
        binding.update(media_asset_id=asset)
        conn.execute(insert(Group).values(**binding, id=group, caption="before", request_hash="a"*64,
                     idempotency_key="before", scheduled_at=now, created_at=now, updated_at=now, completed_at=now))
        binding.update(platform="facebook", facebook_page_id="123")
        post = conn.execute(insert(Post).values(**binding, caption="before", status="published",
                            facebook_status="published", published_at=now).returning(Post.id)).scalar_one()
        binding.update(post_id=post)
        conn.execute(insert(Dest).values(**binding, group_id=group, status="published",
                     created_at=now, updated_at=now, submitted_at=now, completed_at=now))
        conn.execute(insert(Reel).values(**binding, state="published", remote_reel_id="321", due_at=None,
                     publish_started_at=now, published_at=now))

        def snapshot():
            return [conn.execute(select(model.__table__)).all()
                    for model in (User, Page, MediaAsset, Post, Group, Dest, Reel)]

        before = snapshot()
        if not all(len(rows) == 1 for rows in before):
            raise RuntimeError("Missing baseline data")
        for statement in new:
            conn.exec_driver_sql(statement)
        if snapshot() != before or any(conn.execute(select(m.id if m is Item else m.owner_user_id)).first()
                                       for m in (Settings, Item)):
            raise RuntimeError("015 changed existing records or activated a user")

    def setUp(self):
        self.enterContext(patch.dict(os.environ, INSTAGRAM_AUTO_SYNC_ENABLED="1",
                                     PUBLIC_MEDIA_BASE_URL="https://media.example.org"))
        self.enterContext(patch.object(pipeline, "get_instagram_business_connection_token", return_value="fixture"))
        self.discover = self.enterContext(patch.object(pipeline, "discover"))
        self.refresh = self.enterContext(patch.object(pipeline, "refresh", side_effect=AssertionError))
        self.enterContext(patch.object(pipeline, "import_media", side_effect=AssertionError))
        self.facebook = self.enterContext(patch.object(self.app, "publish_page_photo", side_effect=AssertionError))
        self.addCleanup(self.facebook.assert_not_called)
        self.owner, self.account, self.page, self.asset = self.seed()
        self.addCleanup(self.retire)
        self.source = Source("777", "image", self.now - timedelta(minutes=1), "Caption 🌿", "https://example.org")
        self.discover.return_value = [self.source]

    def seed(self):
        owner, asset = str(uuid4()), str(uuid4())
        account, page = str(uuid4().int), str(uuid4().int)
        with self.session.begin() as db:
            now = publishing.database_now(db)
            self.now = now
            db.add(User(id=owner))
            db.flush()
            business = Business(internal_user_id=owner, client_business_id=account, config_id="1",
                                token_expiry_kind="never", encrypted_system_user_token=b"fixture")
            db.add(business)
            db.flush()
            db.add(Account(internal_user_id=owner, instagram_user_id=account, business_connection_id=business.id))
            db.add(Page(internal_user_id=owner, page_id=page, encrypted_access_token=b"fixture"))
            db.add(MediaAsset(id=asset, owner_user_id=owner, storage_key=uuid4().hex + ".jpg", media_type="image",
                              mime_type="image/jpeg", sha256_hex="a"*64, file_size=128))
            db.flush()
            db.add(Settings(owner_user_id=owner, instagram_account_id=account, facebook_page_id=page, enabled=True,
                            native_sharing_disabled_confirmed=True, activated_at=now - timedelta(hours=1),
                            next_poll_at=now))
        return owner, account, page, asset

    def retire(self):
        # Keep earlier test rows out of the next scheduler selection.
        with self.session.begin() as db:
            db.execute(update(Group).where(Group.owner_user_id == self.owner).values(completed_at=self.now))

    def item(self, **changes):
        values = dict(owner_user_id=self.owner, instagram_account_id=self.account, facebook_page_id=self.page,
                      instagram_media_id="777", activated_at=self.now - timedelta(hours=1),
                      published_at=self.source.published, media_type="image", caption=self.source.caption,
                      status="imported", media_asset_id=self.asset)
        with self.session.begin() as db:
            db.add(Item(**{**values, **changes}))

    def read(self):
        with self.session() as db:
            return db.scalars(select(Item).filter_by(owner_user_id=self.owner)).one()

    def toggle(self, enabled):
        with self.session() as db:
            return consent.set_enabled(db, self.owner, enabled, native_sharing_disabled=enabled)

    def race(self, operation):
        barrier = Barrier(2, timeout=TIMEOUT)
        def run(_):
            barrier.wait()
            return operation(self.session, self.owner)
        with ThreadPoolExecutor(2) as pool:
            return list(pool.map(run, range(2), timeout=TIMEOUT))

    def test_upgrade_preserves_014_and_installs_015(self):
        inspector = inspect(self.engine)
        for model in (Item, Settings):
            t = model.__table__
            cols = inspector.get_columns(t.name, schema=self.schema)
            self.assertEqual({c["name"]: c["nullable"] for c in cols}, {c.name: c.nullable for c in t.columns})
            indexes = inspector.get_indexes(t.name, schema=self.schema)
            self.assertEqual({i["name"] for i in indexes if not i.get("duplicates_constraint")},
                             {i.name for i in t.indexes})
            self.assertTrue(all(f["referred_schema"] == self.schema
                                for f in inspector.get_foreign_keys(t.name, schema=self.schema)))
        with self.session() as db:
            self.assertEqual(db.scalar(select(Reel.state).filter_by(remote_reel_id="321")), "published")

    def test_owner_foreign_keys_and_history(self):
        other, account, page, asset = self.seed()
        for changes, constraint in ((dict(instagram_account_id=account), "fk_ig_sync_item_instagram"),
                                    (dict(facebook_page_id=page), "fk_ig_sync_item_page"),
                                    (dict(media_asset_id=asset), "fk_ig_sync_asset")):
            with self.assertRaises(IntegrityError) as failure:
                self.item(**changes)
            self.assertEqual(failure.exception.orig.diag.constraint_name, constraint)
        self.item()
        with self.session() as db:
            self.assertEqual(consent.history(db, other, 1, 10)["total"], 0)
        self.assertEqual(dispatch.dispatch_once(self.session, other), "idle")

    def test_concurrent_discovery(self):
        # Wait for the second caller to observe the lease while the first is outside its transaction.
        from threading import Event
        entered, release = Event(), Event()
        def remote(*args):
            entered.set()
            self.assertTrue(release.wait(TIMEOUT))
            return [self.source, self.source]
        self.discover.side_effect = remote
        with ThreadPoolExecutor(1) as pool:
            first = pool.submit(pipeline.poll_once, self.session, self.owner)
            try:
                self.assertTrue(entered.wait(TIMEOUT))
                self.assertEqual(pipeline.poll_once(self.session, self.owner), "idle")
            finally:
                release.set()
            self.assertEqual(first.result(TIMEOUT), "scanned")
        self.discover.assert_called_once()
        self.assertEqual(self.read().status, "pending")

    def test_concurrent_dispatch(self):
        self.item()
        results = self.race(dispatch.dispatch_once)
        self.assertEqual(results.count("submitted"), 1)
        self.assertEqual(dispatch.dispatch_once(self.session, self.owner), "idle")
        with self.session() as db:
            group = db.scalars(select(Group).filter_by(owner_user_id=self.owner)).one()
            self.assertEqual(group.id, self.read().publishing_group_id)
            self.assertEqual(group.idempotency_key, dispatch.key(self.read()))
            self.assertEqual(db.scalars(select(Dest.platform).filter_by(group_id=group.id)).all(), ["facebook"])

    def test_skip_locked_owner_and_import(self):
        self.item(status="pending", media_asset_id=None)
        with self.session.begin() as db:
            db.scalar(select(Settings).filter_by(owner_user_id=self.owner).with_for_update())
            with self.session.begin() as other:
                self.assertIsNone(other.scalar(worker._due(self.now).where(Settings.owner_user_id == self.owner)))
        with self.session.begin() as db:
            db.scalar(select(Item).filter_by(owner_user_id=self.owner).with_for_update())
            self.assertEqual(pipeline._claim_import(self.session, self.owner), "idle")
        self.assertNotIsInstance(pipeline._claim_import(self.session, self.owner), str)

    def test_expired_import_fences_generation(self):
        self.item(status="pending", media_asset_id=None)
        first = pipeline._claim_import(self.session, self.owner)
        with self.session.begin() as db:
            db.execute(update(Item).where(Item.id == first[0]).values(
                claimed_at=self.now - timedelta(minutes=9), lease_expires_at=self.now - timedelta(minutes=1)))
        second = pipeline._claim_import(self.session, self.owner)
        current = self.read()
        self.assertGreater(second[1][1], first[1][1])
        self.assertFalse(pipeline._current(current, first[1], self.now))
        self.assertTrue(pipeline._current(current, second[1], self.now))

    def test_activation_cutoff_and_dedupe(self):
        self.item()
        self.toggle(False)
        stamp = self.toggle(True).activated_at
        after = stamp + timedelta(microseconds=1)
        with self.session.begin() as db:
            row = db.get(Settings, self.owner)
            for remote, when in (("777", after), ("778", stamp), ("779", stamp - timedelta(seconds=1)), ("780", after)):
                pipeline._remember(db, row, Source(remote, "image", when, "new", "fixture"))
            ids = set(db.scalars(select(Item.instagram_media_id).filter_by(owner_user_id=self.owner)))
            self.assertEqual(ids, {"777", "780"})

    def test_excludes_backend_and_defers_uncertain(self):
        with self.session.begin() as db:
            for state, remote in (("published", "777"), ("reconciliation_required", None)):
                db.add(Post(owner_user_id=self.owner, instagram_account_id=self.account, platform="instagram",
                            status=state, instagram_status=state, instagram_media_id=remote))
        self.discover.return_value.append(Source("778", "image", self.source.published, "sample", "fixture"))
        self.assertEqual(pipeline.poll_once(self.session, self.owner), "scanned")
        with self.session() as db:
            self.assertEqual(dict(db.execute(select(Item.instagram_media_id, Item.reason)
                             .filter_by(owner_user_id=self.owner)).all()),
                             {"777": "backend_published", "778": "reconciliation_pending"})

    def test_atomic_handoff_rollback_restart(self):
        self.item()
        attach = publishing._attach
        def crash(db, *args):
            attach(db, *args)
            db.flush()
            raise RuntimeError("simulated interruption")
        with patch.object(publishing, "_attach", side_effect=crash), self.assertRaisesRegex(RuntimeError, "simulated"):
            dispatch.dispatch_once(self.session, self.owner)
        with self.session() as db:
            for model in (Group, Dest, Post):
                self.assertIsNone(db.scalar(select(model).filter_by(owner_user_id=self.owner)))
        self.assertIsNone(self.read().publishing_group_id)
        self.assertEqual(dispatch.dispatch_once(self.session, self.owner), "submitted")
        with self.session() as db:
            post = db.scalars(select(Post).filter_by(owner_user_id=self.owner)).one()
            self.assertEqual((post.platform, post.facebook_page_id, post.instagram_account_id, post.caption),
                             ("facebook", self.page, None, self.source.caption))

    def test_uncertain_marker_restart(self):
        self.item()
        dispatch.dispatch_once(self.session, self.owner)
        old = scheduler.claim_next(self.session, "old")
        with self.session.begin() as db:
            d = db.get(Dest, old.destination)
            d.claimed_at -= timedelta(hours=1)
            d.lease_expires_at -= timedelta(hours=1)
            db.get(Post, d.post_id).facebook_publish_started_at = self.now
        new = scheduler.claim_next(self.session, "new")
        self.assertGreater(new.generation, old.generation)
        scheduler.execute(self.session, old)
        scheduler.execute(self.session, new)
        with self.session() as db:
            self.assertEqual(consent.history(db, self.owner, 1, 10)["items"][0].status, scheduler.REVIEW)
        self.assertIsNone(scheduler.claim_next(self.session, "again"))

    def assert_blocked(self, disconnect):
        self.item()
        dispatch.dispatch_once(self.session, self.owner)
        claim = scheduler.claim_next(self.session, "before")
        if disconnect:
            with self.session.begin() as db:
                db.execute(update(Account).where(Account.internal_user_id == self.owner).values(is_active=False))
        else:
            self.toggle(False)
        scheduler.execute(self.session, claim)
        with self.session() as db:
            self.assertEqual(db.get(Dest, claim.destination).error_code, "auto_sync_not_authorized")

    def test_disable_before_submission(self):
        self.assert_blocked(False)

    def test_disconnect_before_submission(self):
        self.assert_blocked(True)

    def test_native_sharing_confirmation(self):
        self.toggle(False)
        with self.session() as db, self.assertRaises(HTTPException) as error:
            consent.set_enabled(db, self.owner, True)
        self.assertEqual(error.exception.status_code, 409)
        with self.session.begin() as db:
            self.assertFalse(db.get(Settings, self.owner).enabled)
            with self.assertRaises(IntegrityError), db.begin_nested():
                db.execute(update(Settings).where(Settings.owner_user_id == self.owner).values(
                    enabled=True, activated_at=self.now, next_poll_at=self.now))
        self.assertTrue(self.toggle(True).native_sharing_disabled_confirmed)

    def test_rate_limit_survives_restart(self):
        self.discover.side_effect = SyncError("rate_limited", True, 900)
        self.assertEqual(pipeline.poll_once(self.session, self.owner), "rate_limited")
        self.assertEqual(pipeline.poll_once(self.session, self.owner), "idle")
        self.assertEqual(pipeline.import_once(self.session, self.owner), "rate_limited")
        with self.session.begin() as db:
            row = db.get(Settings, self.owner)
            self.assertGreaterEqual(row.rate_limited_until, self.now + timedelta(seconds=900))
            self.assertIsNone(row.last_polled_at)
            row.next_poll_at = row.rate_limited_until = self.now
        self.discover.side_effect = None
        self.assertEqual(pipeline.poll_once(self.session, self.owner), "scanned")
        self.assertEqual(self.read().status, "pending")

    def test_concurrent_uploads_cannot_exceed_owner_quota(self):
        barrier = Barrier(2, timeout=TIMEOUT)

        def upload(_):
            barrier.wait()
            try:
                with self.session.begin() as db:
                    enforce_media_storage_quota(db, self.owner, 40)
                    db.add(MediaAsset(
                        id=str(uuid4()), owner_user_id=self.owner,
                        storage_key=uuid4().hex + ".jpg", media_type="image",
                        mime_type="image/jpeg", file_size=40, sha256_hex="b" * 64,
                    ))
                return "saved"
            except HTTPException as exc:
                if exc.status_code != 413:
                    raise
                return "quota"

        with patch.dict(os.environ, MEDIA_STORAGE_QUOTA_BYTES="200"):
            with ThreadPoolExecutor(max_workers=2) as pool:
                outcomes = list(pool.map(upload, range(2)))
        self.assertCountEqual(outcomes, ["saved", "quota"])
        from sqlalchemy import func
        with self.session() as db:
            used = db.scalar(select(func.sum(MediaAsset.file_size)).where(
                MediaAsset.owner_user_id == self.owner
            ))
        self.assertEqual(used, 168)
