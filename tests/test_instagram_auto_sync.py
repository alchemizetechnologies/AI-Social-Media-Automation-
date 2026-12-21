"""Offline consent and history tests with mocked sessions and in-memory SQLite."""
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex, CreateTable

import instagram_auto_sync as sync
from models import (InstagramAutoSyncSettings as Settings, InstagramAutoSyncItem as Item,
                    InstagramAccountCredential as Account, InstagramBusinessConnection as Business,
                    FacebookPageCredential as Page, PublishingDestination)
from tests.test_publishing_groups import PublishingFixture


BASE = "/instagram/auto-sync/"
NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


class AutoSyncTests(PublishingFixture):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, INSTAGRAM_AUTO_SYNC_ENABLED="1"))
        self.clock = self.enterContext(patch.object(sync, "database_now", return_value=NOW))
        self.pair = {"instagram_account_id": "101", "facebook_page_id": "alice-page"}

    def configure(self, **changes):
        return self.client.put(BASE + "settings", json={**self.pair, **changes})

    def enable(self):
        return self.client.post(BASE + "enable", json={"native_sharing_disabled": True})

    def disable(self):
        return self.client.post(BASE + "disable")

    def insert(self, media_id="123", **changes):
        data = dict(self.pair, instagram_media_id=media_id, owner_user_id="alice", media_type="image",
                    activated_at=NOW, published_at=NOW + timedelta(hours=1))
        with self.session.begin() as db:
            db.add(Item(**{**data, **changes}))

    def test_authentication_and_csrf(self):
        self.assertEqual(self.configure(owner_user_id="bob").status_code, 422)
        self.assertEqual(self.configure(enabled=True).status_code, 422)
        del self.client.headers["X-CSRF-Token"]
        for response in (self.enable(), self.disable(), self.configure()):
            self.assertEqual(response.status_code, 403)
        self.client.cookies.clear()
        for response in (self.client.get(BASE + "settings"), self.client.get(BASE + "history"),
                         self.enable(), self.disable(), self.configure()):
            self.assertEqual(response.status_code, 401)

    def test_disabled_defaults_and_explicit_opt_in(self):
        os.environ.pop("INSTAGRAM_AUTO_SYNC_ENABLED")
        defaults = self.client.get(BASE + "settings").json()
        self.assertFalse(defaults["globally_enabled"])
        self.assertFalse(defaults["enabled"])
        self.assertIsNone(defaults["instagram_account_id"])
        self.assertFalse(self.configure().json()["enabled"])
        self.assertEqual(self.enable().status_code, 409)
        self.assertEqual(self.disable().status_code, 200)
        self.assertEqual(self.configure(sync_photos="false").status_code, 422)
        self.assertEqual(self.configure(sync_photos=False, sync_videos=False, sync_reels=False).status_code, 422)

    def test_activation_preferences_and_idempotency(self):
        self.assertEqual(self.enable().status_code, 409)
        self.assertEqual(self.configure(sync_videos=False, include_caption=False).status_code, 200)
        first = self.enable().json()
        self.assertTrue(first["enabled"])
        self.assertFalse(first["include_caption"])
        self.assertEqual(first["next_poll_at"], first["activated_at"])
        self.clock.return_value = NOW + timedelta(hours=2)
        self.assertEqual(self.enable().json(), first)
        with self.session() as db:
            row = db.get(Settings, "alice")
            after = NOW + timedelta(seconds=1)
            for t in (NOW - timedelta(seconds=1), NOW, None, NOW.replace(tzinfo=None)):
                self.assertFalse(sync.eligible(row, "image", t))
            self.assertTrue(sync.eligible(row, "image", after))
            self.assertTrue(sync.eligible(row, "reel", after))
            self.assertFalse(sync.eligible(row, "video", after))
            self.assertFalse(sync.eligible(row, "story", after))
            os.environ["INSTAGRAM_AUTO_SYNC_ENABLED"] = "0"
            self.assertFalse(sync.eligible(row, "image", after))
        self.assertFalse(self.disable().json()["enabled"])

    def test_ownership_and_history_pagination(self):
        self.assertEqual(self.configure(instagram_account_id="102").status_code, 404)
        self.assertEqual(self.configure(facebook_page_id="bob-page").status_code, 404)
        self.configure()
        self.enable()
        self.insert("A", created_at=NOW)
        self.insert("B", created_at=NOW + timedelta(seconds=1))
        for page, expected in ((1, "B"), (2, "A")):
            response = self.client.get(BASE + f"history?page_size=1&page={page}").json()
            self.assertEqual(response["total"], 2)
            self.assertEqual([x["instagram_media_id"] for x in response["items"]], [expected])
            self.assertNotIn("owner_user_id", response["items"][0])
        self.assertEqual(self.client.get(BASE + "history?page_size=101").status_code, 422)
        self.identity.internal_user_id = "bob"
        self.assertEqual(self.client.get(BASE + "history").json()["total"], 0)
        self.assertIsNone(self.client.get(BASE + "settings").json()["facebook_page_id"])
        self.assertEqual(self.configure().status_code, 404)
        self.assertFalse(self.disable().json()["enabled"])
        self.identity.internal_user_id = "alice"
        self.assertTrue(self.client.get(BASE + "settings").json()["enabled"])

    def test_inactive_and_expired_connections(self):
        self.configure()
        self.enable()
        with self.session.begin() as db:
            db.execute(update(Page).values(token_expires_at=NOW))
        self.assertEqual(self.enable().status_code, 404)
        self.assertEqual(self.configure().status_code, 404)
        self.assertFalse(self.disable().json()["enabled"])
        with self.session.begin() as db:
            db.execute(update(Page).values(token_expires_at=None))
            db.execute(update(Account).values(is_active=False))
        self.assertEqual(self.enable().status_code, 404)
        with self.session.begin() as db:
            db.execute(update(Account).values(is_active=True))
            db.execute(update(Business).values(token_expiry_kind="finite", token_expires_at=NOW))
        self.assertEqual(self.configure().status_code, 404)

    def test_disable_reactivation_retains_dedupe_and_fences_lease(self):
        self.configure()
        self.enable()
        self.insert()
        with self.session.begin() as db:
            row = db.get(Settings, "alice")
            row.lease_owner, row.claimed_at, row.lease_expires_at = "worker", NOW, NOW + timedelta(minutes=5)
            generation = row.claim_generation
            db.add(Page(internal_user_id="alice", page_id="second", encrypted_access_token=b"fixture"))
        self.assertEqual(self.configure(facebook_page_id="second").status_code, 409)
        self.assertIsNone(self.disable().json()["next_poll_at"])
        with self.session() as db:
            row = db.get(Settings, "alice")
            self.assertIsNone(row.lease_owner)
            self.assertGreater(row.claim_generation, generation)
        self.assertEqual(self.configure(facebook_page_id="second").status_code, 200)
        self.configure()
        self.clock.return_value = NOW + timedelta(days=1)
        self.enable()
        with self.session() as db:
            self.assertFalse(sync.eligible(db.get(Settings, "alice"), "image", NOW + timedelta(hours=12)))
        with self.assertRaises(IntegrityError):
            self.insert(activated_at=self.clock.return_value, published_at=NOW + timedelta(days=2))
        self.assertEqual(self.client.get(BASE + "history").json()["total"], 1)

    def test_database_rejects_invalid_ownership_retry_lease_and_binding(self):
        self.configure()
        self.enable()
        for changes in (dict(facebook_page_id="bob-page"), dict(instagram_account_id="102"),
                        dict(published_at=NOW), dict(published_at=NOW - timedelta(seconds=1)),
                        dict(status="claimed", attempt_count=1), dict(lease_owner="stale"),
                        dict(status="retry_wait", attempt_count=1),
                        dict(status="retry_wait", attempt_count=3, next_retry_at=NOW),
                        dict(status="submitted"), dict(status="published", publishing_group_id=str(uuid4()))):
            with self.subTest(changes=changes), self.assertRaises(IntegrityError):
                self.insert(**changes)
        self.insert(status="retry_wait", attempt_count=1, next_retry_at=NOW + timedelta(minutes=1))
        group = self.create(instagram_account_id=None).json()["id"]
        asset = self.assets["alice", "image"]
        self.insert("linked", status="submitted", publishing_group_id=group, media_asset_id=asset)
        with self.assertRaises(IntegrityError):
            self.insert("other", status="submitted", publishing_group_id=group, media_asset_id=asset)

    def test_migration_matches_model_ddl(self):
        sql = (Path(__file__).resolve().parents[1] / "migrations/postgres/015_add_instagram_auto_sync.sql").read_text()
        normalized = " ".join(line for line in sql.splitlines() if not line.startswith("--"))
        objects = [CreateIndex(i) for i in PublishingDestination.__table__.indexes if i.name == "uq_ig_sync_destination"]
        for model in (Settings, Item):
            objects.append(CreateTable(model.__table__))
            objects.extend(CreateIndex(i) for i in sorted(model.__table__.indexes, key=lambda i: i.name))
        expected = ["BEGIN;"]
        for obj in objects:
            expected.append(str(obj.compile(dialect=postgresql.dialect(), schema_translate_map={None: "public"},
                                            render_schema_translate=True)).strip() + ";")
        self.assertEqual(normalized.split(), " ".join(expected + ["COMMIT;"]).split())
