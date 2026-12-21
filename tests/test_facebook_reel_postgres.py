"""Opt-in 013 -> 014 validation using the restricted disposable PostgreSQL fixture."""
import io
import os
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs
from uuid import uuid4

from sqlalchemy import CheckConstraint, delete, insert, inspect, select, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.schema import CreateIndex, CreateTable

import facebook_reel_api as api
import facebook_reel_worker as worker
import publishing
import publishing_scheduler as scheduler
from models import (FacebookPageCredential, FacebookReelJob as Job, InstagramAccountCredential, MediaAsset, Post,
                    PublishingDestination as Destination, PublishingGroup as Group, User)
from tests.test_instagram_publishing_postgres import InstagramPostgresFixture, TIMEOUT
from tests.test_publishing_scheduler_postgres import migration_statements


def reel_statements(schema):
    statements = migration_statements(schema)  # also checks the schema allowlist
    path = Path(__file__).resolve().parents[1] / "migrations/postgres/014_add_facebook_reel_jobs.sql"
    actual = [s.strip() for s in path.read_text(encoding="utf-8").split(";")]
    check = next(c for c in Destination.__table__.constraints if c.name == "ck_publishing_target")
    alter = "ALTER TABLE public.publishing_destinations "
    expected = ["BEGIN", alter + "DROP CONSTRAINT ck_publishing_target",
                alter + "ADD CONSTRAINT ck_publishing_target CHECK (" + str(check.sqltext) + ")"]
    table = Job.__table__
    for ddl in [CreateTable(table), *(CreateIndex(i) for i in sorted(table.indexes, key=lambda i: i.name))]:
        expected.append(str(ddl.compile(dialect=postgresql.dialect(),
                            schema_translate_map={None: "public"}, render_schema_translate=True)))
    expected.extend(["COMMIT", ""])
    if [s.split() for s in actual] != [s.split() for s in expected]:
        raise ValueError("Unexpected migration 014 DDL")
    for statement in actual[1:-2]:
        scoped = statement.replace("public.", schema + ".")
        if "public." in scoped or schema + "." not in scoped:
            raise ValueError("Invalid schema remapping")
        statements.append(scoped)
    return statements


@unittest.skipUnless(os.getenv("RUN_REEL_014_TESTS") == "1", "Use -ReelMigration")
class ReelMigrationTests(InstagramPostgresFixture, unittest.TestCase):
    @classmethod
    def create_tables(cls, conn, metadata):
        sql = reel_statements(cls.schema)
        metadata.create_all(conn, tables=[t for t in metadata.sorted_tables
                                         if not t.name.startswith("instagram_auto_sync_")
                                         and t not in (Group.__table__, Destination.__table__, Job.__table__)])
        split = len(migration_statements(cls.schema))
        for statement in sql[:split]:
            conn.exec_driver_sql(statement)
        # Insert through Core before 014 so the old CHECK really is in force.
        owner, asset, group = (str(uuid4()) for _ in range(3))
        now = datetime.now(timezone.utc)
        conn.execute(insert(User).values(id=owner))
        conn.execute(insert(FacebookPageCredential).values(
            internal_user_id=owner, page_id="123", encrypted_access_token=b"fixture"))
        binding = dict(owner_user_id=owner, media_type="video")
        conn.execute(insert(MediaAsset).values(**binding, id=asset, storage_key=uuid4().hex + ".mp4",
                     mime_type="video/mp4", file_size=128, sha256_hex="a"*64))
        binding.update(media_asset_id=asset)
        conn.execute(insert(Group).values(**binding, id=group, caption="existing", request_hash="a"*64,
                     idempotency_key="existing", scheduled_at=now, created_at=now, updated_at=now))
        binding.update(platform="facebook", facebook_page_id="123")
        post = conn.execute(insert(Post).values(**binding, caption="existing", status="scheduled",
                            facebook_status="scheduled").returning(Post.id)).scalar_one()
        conn.execute(insert(Destination).values(**binding, post_id=post, group_id=group,
                     created_at=now, updated_at=now))

        def snapshot():
            return [conn.execute(select(model.__table__)).all() for model in
                    (User, FacebookPageCredential, MediaAsset, Post, Group, Destination)]

        before = snapshot()
        if not all(len(rows) == 1 for rows in before):
            raise RuntimeError("Invalid baseline")
        for statement in sql[split:]:
            conn.exec_driver_sql(statement)
        if snapshot() != before:
            raise RuntimeError("Migration changed baseline records")

    def test_schema_matches_model(self):
        inspector = inspect(self.engine)
        table = Job.__table__
        name = table.name
        columns = inspector.get_columns(name, schema=self.schema)
        self.assertEqual({c["name"]: c["nullable"] for c in columns},
                         {c.name: c.nullable for c in table.columns})
        self.assertEqual(inspector.get_pk_constraint(name, schema=self.schema)["constrained_columns"], ["post_id"])
        self.assertEqual({c["name"] for c in inspector.get_foreign_keys(name, schema=self.schema)},
                         {c.name for c in table.foreign_key_constraints})
        self.assertEqual({c["name"] for c in inspector.get_check_constraints(name, schema=self.schema)},
                         {c.name for c in table.constraints if isinstance(c, CheckConstraint)})
        self.assertEqual({c["name"] for c in inspector.get_unique_constraints(name, schema=self.schema)},
                         {"uq_fb_reel_remote"})
        self.assertEqual({i["name"] for i in inspector.get_indexes(name, schema=self.schema)
                          if not i.get("duplicates_constraint")}, {i.name for i in table.indexes})

    def setUp(self):
        self.db = self.enterContext(self.session())
        self.first = self.seed()
        self.second = self.seed()

    def seed(self):
        owner, asset, page = str(uuid4()), str(uuid4()), str(uuid4().int)
        now = datetime.now(timezone.utc)
        db = self.db
        db.add(User(id=owner))
        db.flush()
        db.add(FacebookPageCredential(internal_user_id=owner, page_id=page, encrypted_access_token=b"fixture"))
        db.add(MediaAsset(id=asset, owner_user_id=owner, storage_key=uuid4().hex + ".mp4",
                          media_type="reel", mime_type="video/mp4", file_size=128, sha256_hex="a"*64))
        db.flush()
        binding = dict(owner_user_id=owner, media_asset_id=asset, media_type="reel")
        group = Group(**binding, caption="fixture", request_hash="f"*64, idempotency_key="test",
                      created_at=now, updated_at=now, scheduled_at=now)
        post = Post(**binding, platform="facebook", facebook_page_id=page, status="scheduled", caption="fixture")
        db.add_all([group, post])
        db.flush()
        binding.update(post_id=post.id, facebook_page_id=page, platform="facebook")
        db.add(Destination(**binding, group_id=group.id, created_at=now, updated_at=now))
        db.flush()
        return binding

    def reject(self, statement, code, *, constraints=()):
        # The runner exposes only fixed labels, SQLSTATEs and known schema names.
        self.rejection = (code, constraints, None, None)
        with self.assertRaises(IntegrityError) as caught, self.db.begin_nested():
            self.db.execute(statement)
        error = caught.exception.orig
        self.rejection = (code, constraints, error.sqlstate, error.diag.constraint_name)
        self.assertEqual(error.sqlstate, code)
        if constraints:
            self.assertIn(error.diag.constraint_name, constraints)
        self.rejection = None

    def test_owner_bindings(self):
        for key in ("post_id", "owner_user_id", "facebook_page_id", "media_asset_id"):
            self.reject(insert(Job).values({**self.first, key: self.second[key]}), "23503")
        self.db.execute(insert(Job).values(self.first))
        self.reject(insert(Job).values(self.first), "23505")

    def test_phase_and_lease_checks(self):
        for fields in (dict(generation=-1), dict(lease_owner="worker"), dict(state="publishing"),
                       dict(uploaded_bytes=-1), dict(remote_reel_id="123"), dict(state="invalid"),
                       dict(upload_attempts=4), dict(credential_binding="short"), dict(content_binding="short"),
                       dict(upload_started_at=datetime.now(timezone.utc)), dict(state="uploading",
                            remote_reel_id="123", upload_url="https://invalid.example/"),
                       dict(published_at=datetime.now(timezone.utc)), dict(attempt_count=-1)):
            self.reject(insert(Job).values({**self.first, **fields}), "23514")

    def test_remote_id_is_separate_and_unique(self):
        self.db.execute(insert(Job).values(**self.first, state="uploading", remote_reel_id="123"))
        self.reject(insert(Job).values(**self.second, state="uploading", remote_reel_id="123"),
                    "23505", constraints=("uq_fb_reel_remote",))
        post_id = self.first["post_id"]
        post = self.db.get(Post, post_id)
        self.assertIsNone(post.facebook_video_id)
        self.assertEqual(post.facebook_page_id, self.first["facebook_page_id"])
        self.assertEqual(self.db.get(Job, post_id).remote_reel_id, "123")
        # PostgreSQL 18 distinguishes parent-side RESTRICT from a missing parent.
        # Either referencing table can reject this change first.
        version = self.db.connection().dialect.server_version_info
        self.reject(update(Post).where(Post.id == post_id).values(facebook_page_id=None),
                    "23001" if version >= (18,) else "23503",
                    constraints=("fk_publishing_facebook_post", "fk_fb_reel_post"))

    def prepare_worker(self, sibling=False):
        self.post_id = self.first["post_id"]
        self.owner = self.first["owner_user_id"]
        self.remote = str(uuid4().int)
        self.url = "https://rupload.facebook.com/video-upload/v27.0/" + self.remote
        self.calls = []
        self.published = self.uncertain = False
        self.during_http = None
        self.enterContext(patch.object(worker, "get_facebook_page_access_token", return_value="fixture"))
        self.enterContext(patch.object(worker, "get_facebook_graph_api_version", return_value="v27.0"))
        snapshot = self.enterContext(patch.object(worker.media, "open_verified_video_snapshot"))
        snapshot.return_value.stream = io.BytesIO(b"x" * 128)
        self.enterContext(patch.object(worker.media, "_probe", return_value={}))
        self.enterContext(patch.object(worker.media, "validate_profile"))
        self.enterContext(patch.object(api, "_request", side_effect=self.http))
        d = self.db.scalars(select(Destination).filter_by(post_id=self.post_id)).one()
        self.group = d.group_id
        now = publishing.database_now(self.db)
        scheduler._queue_reel(self.db, self.db.get(Post, self.post_id), None, now)
        d.status, d.submitted_at, d.attempt_count = "submitted", now, 1
        if sibling:
            account = str(uuid4().int)
            self.db.add(InstagramAccountCredential(internal_user_id=self.owner, instagram_user_id=account,
                                                   encrypted_access_token=b"fixture"))
            self.db.flush()
            binding = dict(owner_user_id=self.owner, media_asset_id=d.media_asset_id, media_type="reel",
                           platform="instagram", instagram_account_id=account)
            ig = Post(**binding, status="published", instagram_status="published", caption="fixture",
                      instagram_media_id="456", published_at=now, instagram_permalink="https://example.com/ig")
            self.db.add(ig)
            self.db.flush()
            self.db.add(Destination(**binding, post_id=ig.id, group_id=d.group_id, status="published",
                                    submitted_at=now, completed_at=now, created_at=now, updated_at=now))
        self.db.commit()
        self.addCleanup(self.remove_job)

    def remove_job(self):
        with self.session.begin() as db:
            db.execute(delete(Job).where(Job.post_id == self.post_id))

    def http(self, host, path, token, body=None, headers=None):
        # Record only operation types. The engine may sanitize exceptions, so
        # prove the callback completed by checking persisted results afterwards.
        if host == "rupload.facebook.com":
            operation = "upload"
        elif body is not None:
            operation = parse_qs(body.decode())["upload_phase"][0]
        else:
            operation = "status" if "fields=id,status" in path else "list"
        self.calls.append(operation)
        if self.during_http:
            self.during_http(operation)
        if operation == "start":
            return {"video_id": self.remote, "upload_url": self.url}
        if operation == "upload":
            return {"success": len(body.read()) == 128}
        if operation == "finish":
            if self.uncertain:
                raise api.ReelError("provider_unavailable", True)
            return {"success": True}
        if operation == "list":
            return {"data": [{"id": self.remote, "permalink_url": "https://www.facebook.com/reel/123/"}]}
        phase = {"status": "completed", "publish_status": "published"} if self.published else {}
        return {"id": self.remote, "status": {"publishing_phase": phase,
                "uploading_phase": {"status": "completed", "bytes_transfered": 128}}}

    def cycle(self, count=1):
        for _ in range(count):
            with self.session.begin() as db:
                job = db.get(Job, self.post_id)
                self.assertIn(job.state, worker.ACTIVE)
                job.due_at = publishing.database_now(db) - timedelta(seconds=1)
            self.assertTrue(worker.run_once(self.session, "fixture"))

    def race(self, operation):
        barrier = threading.Barrier(2, timeout=TIMEOUT)

        def compete(name):
            barrier.wait()
            return operation(name)

        with ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(compete, ("first", "second"), timeout=TIMEOUT))

    def claim(self, name):
        with self.session.begin() as db:
            return worker._claim(db, name)

    def expire(self):
        with self.session.begin() as db:
            db.get(Job, self.post_id).lease_expires_at = publishing.database_now(db) - timedelta(seconds=1)

    def test_concurrent_claims_and_skip_locked(self):
        self.prepare_worker()
        with self.session.begin() as db:
            db.get(Job, self.post_id, with_for_update=True)
            self.assertIsNone(self.claim("blocked"))
        claims = self.race(self.claim)
        self.assertEqual(sum(c is not None for c in claims), 1)
        with self.session() as db:
            self.assertEqual(db.get(Job, self.post_id).generation, 1)

    def test_expired_lease_rejects_stale_result(self):
        self.prepare_worker()
        old = self.claim("same")
        self.expire()
        new = self.claim("same")
        self.assertGreater(new.generation, old.generation)
        with self.session.begin() as db:
            worker._save(db, old, ("999", "https://rupload.facebook.com/video-upload/999"), None)
        with self.session() as db:
            self.assertIsNone(db.get(Job, self.post_id).remote_reel_id)
        with self.session.begin() as db:
            worker._save(db, new, (self.remote, self.url), None)
        with self.session() as db:
            self.assertEqual(db.get(Job, self.post_id).remote_reel_id, self.remote)

    def test_rotation_during_status_prevents_finish(self):
        self.prepare_worker()
        rotated = []

        def rotate(operation):
            if operation == "status":
                with self.session.begin() as db:
                    count = db.execute(update(FacebookPageCredential).where(
                        FacebookPageCredential.internal_user_id == self.owner
                    ).values(encrypted_access_token=b"rotated")).rowcount
                rotated.append(count)

        self.during_http = rotate
        self.cycle(3)
        self.assertEqual(rotated, [1])
        with self.session() as db:
            job = db.get(Job, self.post_id)
            self.assertEqual((job.state, job.error_code), ("failed", "authorization_required"))
            self.assertIsNone(job.publish_started_at)
        self.assertNotIn("finish", self.calls)

    def test_concurrent_finish_and_no_http_locks(self):
        self.prepare_worker()
        checked = []

        def check(operation):
            with self.session.begin() as db:
                job = db.get(Job, self.post_id, with_for_update={"nowait": True})
                post = db.get(Post, self.post_id, with_for_update={"nowait": True})
                if operation == "finish":
                    self.assertIsNotNone(job.publish_started_at)
                    self.assertEqual(job.publish_started_at, post.facebook_publish_started_at)
            checked.append(operation)

        self.during_http = check
        self.cycle(3)
        results = self.race(lambda name: worker.run_once(self.session, name))
        self.assertEqual(sorted(results), [False, True])
        self.published = True
        self.cycle()
        self.assertEqual(checked, ["start", "upload", "status", "finish", "status", "list"])
        self.assertFalse(worker.run_once(self.session, "restart"))
        self.assertEqual(self.calls.count("finish"), 1)
        with self.session() as db:
            self.assertEqual(db.get(Job, self.post_id).state, "published")

    def test_restart_after_final_marker_only_verifies(self):
        self.prepare_worker()
        self.cycle(3)
        self.assertEqual(self.claim("crashed").operation, "finish")
        self.expire()
        self.published = True
        self.cycle()
        self.assertNotIn("finish", self.calls)
        with self.session() as db:
            self.assertEqual(db.get(Job, self.post_id).state, "published")

    def check_job_state(self, db, expected):
        job = db.get(Job, self.post_id)
        now = publishing.database_now(db)
        self.state_diagnostic = (expected, job.state, job.due_at is not None and job.due_at <= now,
                                 job.deadline_at is not None and job.deadline_at <= now,
                                 job.publish_started_at is not None)
        self.assertEqual(job.state, expected)
        return job

    def sync(self, expected):
        with self.session() as db:
            self.check_job_state(db, expected)
        # Enable only the synchronization query, never a process or polling loop.
        with patch.dict(os.environ, PUBLISHING_FACEBOOK_REELS_ENABLED="1"):
            self.assertTrue(scheduler.sync_one(self.session))
        with self.session() as db:
            result = publishing.detail(db, self.owner, self.group)
        self.state_diagnostic = None
        return result

    def test_uncertain_finish_and_reconciliation(self):
        self.prepare_worker()
        self.uncertain = True
        self.cycle(4)
        with self.session.begin() as db:
            job = self.check_job_state(db, "verifying")
            marker = job.publish_started_at
            self.assertIsNotNone(marker)
            self.assertEqual(job.due_at - job.updated_at, timedelta(seconds=15))
            # Simulate a delayed verification poll. Only due jobs reach the deadline check.
            now = publishing.database_now(db)
            job.due_at = now - timedelta(seconds=2)
            job.deadline_at = now - timedelta(seconds=1)
        self.assertIsNone(self.claim("deadline"))
        result = self.sync(worker.REVIEW)
        self.assertEqual(result["status"], worker.REVIEW)
        self.assertFalse(result["destinations"][0]["retry_eligible"])
        self.assertTrue(worker.reconcile(self.session, self.post_id))
        self.published = True
        self.cycle()
        result = self.sync("published")
        self.assertEqual(result["status"], "published")
        self.assertEqual(result["destinations"][0]["remote_id"], self.remote)
        self.assertEqual(self.calls.count("finish"), 1)
        with self.session() as db:
            self.assertEqual(db.get(Job, self.post_id).publish_started_at, marker)

    def test_failed_reel_retry_preserves_instagram(self):
        self.prepare_worker(sibling=True)
        with self.session.begin() as db:
            db.execute(update(FacebookPageCredential).where(
                FacebookPageCredential.internal_user_id == self.owner
            ).values(token_expires_at=publishing.database_now(db) - timedelta(hours=1)))
        self.assertIsNone(self.claim("expired"))
        result = self.sync("failed")
        self.assertEqual(result["status"], "partial_success")
        fb, ig = result["destinations"]
        self.assertEqual(ig["remote_id"], "456")
        self.assertTrue(fb["retry_eligible"])
        with self.session() as db:
            retried = publishing.retry(db, self.owner, self.group, fb["id"])
        self.assertEqual(retried["destinations"][1], ig)
        self.assertEqual(retried["destinations"][0]["status"], "pending")
        self.assertEqual(self.calls, [])
