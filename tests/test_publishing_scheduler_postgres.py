"""Opt in with run_instagram_publishing_postgres.ps1 -Scheduler."""
import os
import re
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import delete, event, select, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.schema import CreateIndex, CreateTable

import publishing
import publishing_scheduler as scheduler
from models import (FacebookPageCredential, FacebookReelJob, MediaAsset, Post, PublishingDestination as Destination,
                    PublishingGroup as Group, User)
from schma import PublishingRequest
from tests.test_instagram_publishing_postgres import InstagramPostgresFixture, TIMEOUT


def migration_statements(schema):
    """Permit only the two model tables and their indexes inside the fixture transaction."""
    if not re.fullmatch(r"test_instagram011_publish_[0-9a-f]{32}", schema):
        raise ValueError("Invalid disposable schema")
    path = Path(__file__).resolve().parents[1] / "migrations/postgres/013_add_unified_publishing.sql"
    statements = [s.strip() for s in path.read_text(encoding="utf-8").split(";")]
    expected = ["BEGIN"]
    for table in (Group.__table__, Destination.__table__):
        # Only migration 015 adds the auto-sync binding index.
        indexes = sorted((i for i in table.indexes if i.name != "uq_ig_sync_destination"), key=lambda i: i.name)
        for ddl in [CreateTable(table), *(CreateIndex(i) for i in indexes)]:
                rendered = str(ddl.compile(dialect=postgresql.dialect(),
                                           schema_translate_map={None: "public"}, render_schema_translate=True))
                # uq_publishing_id_owner belongs to migration 018, not this
                # migration-013 baseline.
                rendered = re.sub(r"CONSTRAINT uq_publishing_id_owner UNIQUE \(id, owner_user_id\),?", "", rendered)
                expected.append(rendered)
    # Migration 014 alone adds Facebook Reels. Pin the earlier Facebook branch.
    expected = [s.replace("IN ('image','video','reel')", "IN ('image','video')", 1)
                if "ck_publishing_target" in s else s for s in expected]
    expected.extend(["COMMIT", ""])

    def tokens(sql):
        return re.findall(r"'[^']*'|\w+|[^\s]", sql)

    if list(map(tokens, statements)) != list(map(tokens, expected)):
        raise ValueError("Migration 013 differs from the reviewed model DDL")
    # Outer transaction owns BEGIN/COMMIT, including schema creation and baseline.
    scoped = [s.replace("public.", schema + ".") for s in statements[1:-2]]
    if any("public" in tokens(s) or schema not in tokens(s) for s in scoped):
        raise ValueError("Incomplete disposable schema mapping")
    return scoped


@unittest.skipUnless(os.getenv("RUN_SCHEDULER_POSTGRES_TESTS") == "1", "Use the isolated runner")
class SchedulerPostgresTests(InstagramPostgresFixture, unittest.TestCase):
    @classmethod
    def create_tables(cls, conn, metadata):
        statements = migration_statements(cls.schema)
        metadata.create_all(conn, tables=[t for t in metadata.sorted_tables
                                         if not t.name.startswith("instagram_auto_sync_")
                                         and t not in (Group.__table__, Destination.__table__, FacebookReelJob.__table__)])
        for sql in statements:
            conn.exec_driver_sql(sql)

    def setUp(self):
        self.owner = uuid4().hex
        self.enterContext(patch.dict(os.environ, PUBLIC_MEDIA_BASE_URL="https://media.example.com"))
        self.enterContext(patch.object(self.app, "publish_page_photo", side_effect=AssertionError))
        with self.session.begin() as db:
            db.add(User(id=self.owner))
            db.flush()
            db.add(FacebookPageCredential(internal_user_id=self.owner, page_id=self.owner,
                                          encrypted_access_token=b"fixture"))
            db.add(MediaAsset(id=self.owner, owner_user_id=self.owner, storage_key=self.owner + ".jpg",
                              media_type="image", mime_type="image/jpeg", file_size=64, sha256_hex="a"*64))
        user = SimpleNamespace(internal_user_id=self.owner, user_id=self.owner, user_name="fixture")
        request = PublishingRequest(media_type="image", caption="sample", media_asset_id=self.owner,
                                    facebook_page_id=self.owner)
        self.user, self.request = user, request
        with self.session() as db:
            self.group = publishing.create(db, user, request, "once", self.app._prepare_post)["id"]
        self.addCleanup(self.remove_candidate)

    def remove_candidate(self):
        with self.session.begin() as db:
            db.execute(delete(Destination).where(Destination.owner_user_id == self.owner))

    def test_one_claim(self):
        barrier = threading.Barrier(2, timeout=TIMEOUT)

        def compete(worker):
            barrier.wait()
            return scheduler.claim_next(self.session, worker)

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(compete, ("one", "two"), timeout=TIMEOUT))
        self.assertEqual(sum(r is not None for r in results), 1)

    def test_skip_locked_management_transaction(self):
        def compete(_):
            # Independent transaction while the real edit/cancel still holds its locks.
            self.assertIsNone(scheduler.claim_next(self.session, "other"))

        with self.session() as db:
            event.listen(db, "before_commit", compete, once=True)
            edited = publishing.edit(db, self.user, self.group,
                                     self.request.model_copy(update={"caption": "edited"}),
                                     self.app._prepare_post)
            self.assertEqual(edited["caption"], "edited")
        with self.session() as db:
            event.listen(db, "before_commit", compete, once=True)
            publishing.cancel(db, self.owner, self.group)
        self.assertIsNone(scheduler.claim_next(self.session, "other"))

    def test_claim_blocks_cancel(self):
        self.assertIsNotNone(scheduler.claim_next(self.session, "one"))
        with self.session() as db, self.assertRaises(HTTPException) as caught:
            publishing.cancel(db, self.owner, self.group)
        self.assertEqual(caught.exception.status_code, 409)
        with self.session() as db, self.assertRaises(HTTPException) as caught:
            publishing.edit(db, self.user, self.group, self.request, self.app._prepare_post)
        self.assertEqual(caught.exception.status_code, 409)

    def test_idempotency_race(self):
        barrier = threading.Barrier(2, timeout=TIMEOUT)

        def prepare(*args):
            # Both key lookups have missed. Synchronize before the Page row lock.
            barrier.wait()
            return self.app._prepare_post(*args)

        def create(_):
            with self.session() as db:
                return publishing.create(db, self.user, self.request, "race", prepare)

        with ThreadPoolExecutor(2) as pool:
            first, second = pool.map(create, (1, 2), timeout=TIMEOUT)
        self.assertEqual(first, second)
        with self.session() as db:
            self.assertEqual(db.query(Group).filter_by(owner_user_id=self.owner, idempotency_key="race").count(), 1)
            self.assertEqual(db.query(Destination).filter_by(group_id=first["id"]).count(), 1)
            self.assertEqual(db.query(Post).filter_by(owner_user_id=self.owner).count(), 2)

    def test_migration_rejects_cross_owner_bindings(self):
        other = uuid4().hex
        with self.session.begin() as db:
            db.add(User(id=other))
            db.flush()
            db.add(MediaAsset(id=other, owner_user_id=other, storage_key=other + ".jpg",
                              media_type="image", mime_type="image/jpeg", file_size=64, sha256_hex="b"*64))
            db.add(FacebookPageCredential(internal_user_id=other, page_id=other, encrypted_access_token=b"fixture"))
            db.flush()
            foreign = Post(owner_user_id=other, media_asset_id=other, media_type="image",
                           platform="facebook", facebook_page_id=other, status="pending")
            db.add(foreign)
            db.flush()
            d = db.scalars(select(Destination).filter_by(group_id=self.group)).one()
            for statement, constraint in (
                (update(Destination).where(Destination.id == d.id).values(
                    post_id=foreign.id, facebook_page_id=other), "fk_publishing_facebook_post"),
                (update(Destination).where(Destination.id == d.id).values(
                    post_id=foreign.id, facebook_page_id=other, owner_user_id=other, media_asset_id=other),
                 "fk_publishing_group"),
            ):
                with self.assertRaises(IntegrityError) as caught, db.begin_nested():
                    db.execute(statement.execution_options(synchronize_session=False))
                self.assertEqual(caught.exception.orig.sqlstate, "23503")
                self.assertEqual(caught.exception.orig.diag.constraint_name, constraint)

    def test_expiry_fences_same_worker(self):
        old = scheduler.claim_next(self.session, "one")
        with self.session.begin() as db:
            d = db.get(Destination, old.destination)
            d.claimed_at -= timedelta(hours=1)
            d.lease_expires_at -= timedelta(hours=1)
        new = scheduler.claim_next(self.session, "one")
        self.assertGreater(new.generation, old.generation)
        with self.session() as db, self.assertRaises(scheduler.LostLease):
            scheduler._lock(db, old)
        scheduler.execute(self.session, old)
        self.app.publish_page_photo.assert_not_called()
        with self.session() as db:
            scheduler._lock(db, new)

    def test_concurrent_retries_only_reopen_once(self):
        claim = scheduler.claim_next(self.session, "one")
        with self.session.begin() as db:
            group, d, now = scheduler._lock(db, claim)
            scheduler._finish(db, group, d, scheduler._post(db, d), now, "failed", "authorization_required")
        barrier = threading.Barrier(2, timeout=TIMEOUT)

        def retry():
            with self.session() as db:
                barrier.wait()
                try:
                    publishing.retry(db, self.owner, self.group, claim.destination)
                except HTTPException as exc:
                    return exc.status_code
                return 200

        with ThreadPoolExecutor(2) as pool:
            results = [pool.submit(retry) for _ in range(2)]
            self.assertEqual(sorted(r.result(timeout=TIMEOUT) for r in results), [200, 409])
        new = scheduler.claim_next(self.session, "two")
        self.assertGreater(new.generation, claim.generation)

    def test_no_row_locks_during_facebook_photo_request(self):
        claim = scheduler.claim_next(self.session, "one")
        observed = []

        def remote(*args):
            with self.session.begin() as db:
                _, d, _ = scheduler._lock(db, claim)
                observed.append(scheduler._post(db, d).facebook_publish_started_at)
            return "fixture_post"

        with patch.object(self.app, "_get_facebook_credentials_for_post", return_value=(self.owner, "fixture")), \
             patch.object(self.app, "get_facebook_graph_api_version", return_value="v27.0"), \
             patch.object(self.app, "publish_page_photo", side_effect=remote), \
             patch.object(self.app, "get_facebook_permalink", return_value="https://example.com/post"):
            scheduler.execute(self.session, claim)
        self.assertEqual(len(observed), 1)
        self.assertIsNotNone(observed[0])
        with self.session() as db:
            self.assertEqual(publishing.detail(db, self.owner, self.group)["status"], "published")
