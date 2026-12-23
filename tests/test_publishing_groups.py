import os
import re
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from sqlalchemy.schema import CreateIndex, CreateTable

import authentication
import main
from rate_limiting import limiter
from publishing import database_now
from database import Base
from models import (
    FacebookPageCredential, InstagramAccountCredential, InstagramBusinessConnection,
    MediaAsset, Post, PublishingDestination as Destination, PublishingGroup as Group,
)


class PublishingFixture(unittest.TestCase):
    def setUp(self):
        limiter.reset()
        self.enterContext(patch.dict(os.environ, RATE_LIMIT_PUBLISHING_MAX="1000"))
        from models import User

        engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
        self.addCleanup(engine.dispose)

        @event.listens_for(engine, "connect")
        def foreign_keys(conn, _):
            conn.execute("PRAGMA foreign_keys=ON")

        Base.metadata.create_all(engine)
        self.session = sessionmaker(bind=engine, autoflush=False)
        self.assets = {}
        with self.session.begin() as db:
            for owner, account in (("alice", "101"), ("bob", "102")):
                db.add(User(id=owner))
                db.flush()
                conn = InstagramBusinessConnection(
                    internal_user_id=owner, client_business_id=account, config_id="1",
                    token_expiry_kind="never", encrypted_system_user_token=b"fixture",
                )
                db.add(conn)
                db.flush()
                db.add(InstagramAccountCredential(
                    internal_user_id=owner, instagram_user_id=account, business_connection_id=conn.id,
                ))
                db.add(FacebookPageCredential(internal_user_id=owner, page_id=owner + "-page",
                                              encrypted_access_token=b"fixture"))
                for kind, suffix, mime in (("image", ".jpg", "image/jpeg"), ("video", ".mp4", "video/mp4"),
                                           ("reel", ".mp4", "video/mp4"), ("image", ".png", "image/png")):
                    key = str(uuid4())
                    self.assets[owner, kind if suffix != ".png" else "png"] = key
                    db.add(MediaAsset(id=key, owner_user_id=owner, storage_key=uuid4().hex + suffix,
                                      media_type=kind, mime_type=mime, file_size=64, sha256_hex="a"*64))

        def get_db():
            with self.session() as db:
                yield db

        self.enterContext(patch.dict(os.environ, PUBLIC_MEDIA_BASE_URL="https://media.example.com"))
        self.enterContext(patch.dict(main.app.dependency_overrides, {main.get_db: get_db}))
        self.identity = SimpleNamespace(internal_user_id="alice", user_id="external",
                                        user_name="Tester", session_id="session", csrf_token="csrf")
        self.enterContext(patch.object(authentication, "decode_backend_session", return_value=self.identity))
        self.enterContext(patch.object(authentication, "_is_backend_session_active", return_value=True))
        for name in ("facebook", "instagram"):
            self.enterContext(patch.object(main, f"get_{name}_publish_api_key", return_value="key"))
            graph = self.enterContext(patch(f"{name}_publishing._graph_request", side_effect=AssertionError))
            self.addCleanup(graph.assert_not_called)
        self.enterContext(patch.object(main, "get_instagram_graph_api_version", return_value="v27.0"))
        self.client = TestClient(main.app, base_url="https://testserver")
        self.addCleanup(self.client.close)
        self.client.cookies.set(authentication.BACKEND_SESSION_COOKIE, "session")
        self.client.cookies.set(authentication.BACKEND_CSRF_COOKIE, "csrf")
        self.client.headers["X-CSRF-Token"] = "csrf"
        self.data = dict(caption="sample", media_type="image", media_asset_id=self.assets["alice", "image"],
                         facebook_page_id="alice-page", instagram_account_id="101")

    def create(self, key="request", **changes):
        return self.client.post("/publishing/create", json={**self.data, **changes},
                                headers={"Idempotency-Key": key})


class PublishingTests(PublishingFixture):
    def test_single_and_dual_now(self):
        for i, (fields, expected) in enumerate((
            ({"facebook_page_id": None}, ["instagram"]),
            ({"instagram_account_id": None}, ["facebook"]),
            ({}, ["facebook", "instagram"]),
        )):
            # Compare against SQLite's clock at its own precision.
            with self.session() as db:
                before = database_now(db)
            result = self.create(str(i), **fields)
            self.assertEqual(result.status_code, 200)
            group = result.json()
            self.assertLessEqual(before, datetime.fromisoformat(group["scheduled_at"]))
            with self.session() as db:
                self.assertLessEqual(datetime.fromisoformat(group["scheduled_at"]), database_now(db))
            self.assertEqual([d["platform"] for d in group["destinations"]], expected)
            for item in group["destinations"]:
                self.assertEqual(item["status"], "pending")
                self.assertEqual(item["attempt_count"], 0)
                child = self.client.get(f"/posts/{item['post_id']}").json()
                self.assertEqual(child["media_asset_id"], self.data["media_asset_id"])
                self.assertEqual(child["platform"], item["platform"])
                self.assertIsNone(child["facebook_page_id" if child["platform"] == "instagram"
                                        else "instagram_account_id"])
        history = self.client.get("/publishing/history?page=1&page_size=1").json()
        self.assertEqual(history["total"], 3)
        self.assertEqual(len(history["items"][0]["destinations"]), 2)

    def test_media_compatibility(self):
        self.assertEqual(self.create(media_type="video", media_asset_id=self.assets["alice", "video"]).status_code, 200)
        reel = dict(media_type="reel", media_asset_id=self.assets["alice", "reel"])
        self.assertEqual(self.create("reel", **reel).status_code, 422)
        self.assertEqual(self.create("reel", facebook_page_id=None, **reel).status_code, 200)
        self.assertEqual(self.create("wrong", media_asset_id=self.assets["alice", "png"]).status_code, 422)
        self.assertEqual(self.create("wrong", media_type="video").status_code, 422)

    def test_auth_csrf_and_client_identity(self):
        self.assertEqual(self.create(owner_user_id="bob").status_code, 422)
        self.assertEqual(self.create(facebook_page_id=None, instagram_account_id=None).status_code, 422)
        self.assertEqual(self.client.post("/publishing/create", json=self.data).status_code, 422)
        del self.client.headers["X-CSRF-Token"]
        self.assertEqual(self.create().status_code, 403)
        self.client.cookies.clear()
        self.assertEqual(self.client.get("/publishing/history").status_code, 401)

    def test_owner_scope_and_idempotency(self):
        first = self.create().json()
        url = "/publishing/" + first["id"]
        self.assertEqual(first, self.create().json())
        self.assertEqual(self.create(caption="changed").status_code, 409)
        with self.session() as db:
            self.assertEqual(db.query(Post).count(), 2)
        self.identity.internal_user_id = "bob"
        self.assertEqual(self.client.get("/publishing/history").json()["total"], 0)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.put(url, json=self.data).status_code, 404)
        self.assertEqual(self.client.patch(url+"/reschedule", json={"scheduled_at": None}).status_code, 404)
        self.assertEqual(self.client.post(url+"/cancel").status_code, 404)
        other = self.create(media_asset_id=self.assets["bob", "image"],
                            facebook_page_id="bob-page", instagram_account_id="102")
        self.assertEqual(other.status_code, 200)
        self.assertNotEqual(other.json()["id"], first["id"])

    def test_foreign_resources_and_atomic_rollback(self):
        for fields in (dict(media_asset_id=self.assets["bob", "image"]),
                       dict(facebook_page_id="bob-page"), dict(instagram_account_id="102")):
            self.assertEqual(self.create(**fields).status_code, 404)
        def fail(*args):
            raise SQLAlchemyError("synthetic")
        event.listen(Destination, "before_insert", fail)
        try:
            self.assertEqual(self.create().status_code, 503)
        finally:
            event.remove(Destination, "before_insert", fail)
        with self.session() as db:
            for model in (Group, Destination, Post):
                self.assertEqual(db.query(model).count(), 0)
        self.assertEqual(self.create().status_code, 200)

    def test_schedule_edit_reschedule_and_cancel(self):
        when = (datetime.now(timezone(timedelta(hours=5, minutes=30))) + timedelta(days=2))
        first = self.create(scheduled_at=when.isoformat()).json()
        self.assertEqual(datetime.fromisoformat(first["scheduled_at"]).utcoffset(), timedelta(0))
        self.assertEqual(datetime.fromisoformat(first["scheduled_at"]), when)
        self.assertEqual(self.create(scheduled_at=when.astimezone(timezone.utc).isoformat()).json(), first)
        url = "/publishing/" + first["id"]
        edited = self.client.put(url, json={**self.data, "caption": "new", "media_type": "video",
                                            "media_asset_id": self.assets["alice", "video"],
                                            "facebook_page_id": None}).json()
        self.assertEqual(edited["scheduled_at"], first["scheduled_at"])
        self.assertEqual(len(edited["destinations"]), 1)
        child = edited["destinations"][0]["post_id"]
        self.assertEqual(child, first["destinations"][1]["post_id"])
        self.assertEqual(self.client.get(f"/posts/{child}").json()["caption"], "new")
        updated = self.client.patch(url+"/reschedule", json={"scheduled_at": None}).json()
        with self.session() as db:
            self.assertLessEqual(datetime.fromisoformat(updated["scheduled_at"]), database_now(db))
        cancelled = self.client.post(url+"/cancel").json()
        self.assertTrue(cancelled["cancelled_at"])
        self.assertEqual(cancelled["destinations"][0]["status"], "cancelled")
        self.assertEqual(self.client.get(f"/posts/{child}").json()["status"], "cancelled")
        self.assertEqual(self.client.put(url, json=self.data).status_code, 409)

    def test_invalid_timestamps(self):
        for stamp in ("2001-01-01T00:00:00Z", "2099-01-01T00:00:00", "2099-01-01", 4102444800):
            self.assertEqual(self.create(scheduled_at=stamp).status_code, 422)

    def test_claim_or_submission_blocks_entire_group(self):
        now = datetime.now(timezone.utc)
        for i, fields in enumerate((
            dict(status="claimed", lease_owner="runner", lease_expires_at=now+timedelta(minutes=2),
                 claim_generation=1, claimed_at=now),
            dict(status="submitted", submitted_at=now),
            dict(claim_generation=2),
        )):
            group = self.create(str(i)).json()
            url = "/publishing/" + group["id"]
            with self.session.begin() as db:
                db.execute(update(Destination).where(Destination.id == group["destinations"][0]["id"]).values(**fields))
            self.assertEqual(self.client.put(url, json=self.data).status_code, 409)
            self.assertEqual(self.client.patch(url+"/reschedule", json={"scheduled_at": None}).status_code, 409)
            self.assertEqual(self.client.post(url+"/cancel").status_code, 409)
            detail = self.client.get(url).json()
            self.assertEqual(detail["destinations"][1]["status"], "pending")
            self.assertNotIn("lease_owner", str(detail))

    def test_manual_actions_blocked_and_legacy_unchanged(self):
        headers = {"X-Facebook-Publish-Key": "key", "X-Instagram-Publish-Key": "key"}
        for kind in ("image", "video"):
            result = self.create(kind, media_type=kind, media_asset_id=self.assets["alice", kind]).json()
            for d in result["destinations"]:
                path = f"/posts/{d['post_id']}"
                suffix = "/video" if kind == "video" else ""
                self.assertEqual(self.client.post(path+"/publish/"+d["platform"]+suffix, headers=headers).status_code, 409)
                self.assertEqual(self.client.post(path+"/retry/facebook", headers=headers).status_code, 409)
                self.assertEqual(self.client.put(path+"/facebook-target", json={"facebook_page_id": "alice-page"}).status_code, 409)
                with self.session() as db:
                    self.assertEqual(main._cross_post_to_facebook(db, db.get(Post, d["post_id"]))["status"], "not_attempted")
        legacy = self.client.post("/posts/create", json={**self.data, "platform": "instagram",
                                                         "facebook_page_id": None}).json()
        self.assertEqual(legacy["status"], "pending")
        self.assertEqual(self.client.put(f"/posts/{legacy['post_id']}/facebook-target",
                                         json={"facebook_page_id": "alice-page"}).status_code, 200)

    def test_database_ownership_duplicate_and_lease_constraints(self):
        group = self.create().json()
        self.create("second")
        with self.session.begin() as db:
            first = db.get(Destination, group["destinations"][0]["id"])
            second = db.scalar(select(Destination).where(Destination.group_id != first.group_id,
                                                         Destination.platform == "facebook"))
            for values in (dict(owner_user_id="bob"), dict(group_id=first.group_id),
                           dict(post_id=first.post_id), dict(facebook_page_id="bob-page"),
                           dict(status="claimed"), dict(attempt_count=-1)):
                with self.subTest(values=values), self.assertRaises(IntegrityError), db.begin_nested():
                    db.execute(update(Destination).where(Destination.id == second.id).values(**values))
            with self.assertRaises(IntegrityError), db.begin_nested():
                db.execute(update(Group).where(Group.id == first.group_id).values(
                    media_asset_id=self.assets["bob", "image"]))

    def test_failed_edit_restores_original_children(self):
        group = self.create().json()
        url = "/publishing/" + group["id"]

        def fail(*args):
            raise SQLAlchemyError("synthetic")

        event.listen(Destination, "before_insert", fail)
        try:
            replacement = {**self.data, "caption": "changed", "facebook_page_id": None}
            self.assertEqual(self.client.put(url, json=replacement).status_code, 503)
        finally:
            event.remove(Destination, "before_insert", fail)
        self.assertEqual(self.client.get(url).json(), group)
        with self.session() as db:
            self.assertEqual({p.id: p.caption for p in db.query(Post)},
                             {d["post_id"]: "sample" for d in group["destinations"]})

    def test_child_submission_marker_freezes_pending_group(self):
        group = self.create().json()
        url = "/publishing/" + group["id"]
        target = next(d for d in group["destinations"] if d["platform"] == "instagram")
        with self.session.begin() as db:
            db.execute(update(Post).where(Post.id == target["post_id"]).values(
                instagram_publish_started_at=datetime.now(timezone.utc)))
        self.assertEqual(self.client.put(url, json=self.data).status_code, 409)
        self.assertEqual(self.client.patch(url+"/reschedule", json={"scheduled_at": None}).status_code, 409)
        self.assertEqual(self.client.post(url+"/cancel").status_code, 409)
        self.assertEqual(self.client.get(url).json(), group)

    def test_migration_matches_postgres_models(self):
        def normalize(sql):
            return re.sub(r"\s+", "", sql).lower()
        sql = Path(__file__).resolve().parents[1] / "migrations/postgres/013_add_unified_publishing.sql"
        expected = ["BEGIN;"]
        for table in (Group.__table__, Destination.__table__):
            # The auto-sync binding index is introduced by migration 015.
            indexes = sorted((i for i in table.indexes if i.name != "uq_ig_sync_destination"), key=lambda i: i.name)
            for ddl in [CreateTable(table), *(CreateIndex(i) for i in indexes)]:
                rendered = str(ddl.compile(dialect=postgresql.dialect(), schema_translate_map={None: "public"},
                                           render_schema_translate=True))
                # uq_publishing_id_owner was introduced by migration 018; it
                # must not be required when validating historical migration 013.
                rendered = re.sub(r"CONSTRAINT uq_publishing_id_owner UNIQUE \(id, owner_user_id\),?", "", rendered)
                expected.append(rendered + ";")
        # Restore the Facebook branch of the target check as it was before migration 014.
        baseline = "".join(expected).replace("IN ('image','video','reel')", "IN ('image','video')", 1)
        self.assertEqual(normalize(sql.read_text(encoding="utf-8")), normalize(baseline+"COMMIT;"))
