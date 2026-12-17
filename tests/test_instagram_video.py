import os
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import instagram_video as video
import instagram_business_credentials as credentials
import main
from authentication import AuthenticatedUser
from database import Base
from instagram_reconciliation import reconcile_post, InstagramReconciliationError
from models import InstagramAccountCredential, InstagramBusinessConnectionPermission, MediaAsset, Post, User


def box(kind, data):
    return (len(data) + 8).to_bytes(4, "big") + kind + data


def mp4(frames=150, fps=30):
    dimensions = (1080).to_bytes(2, "big") + (1920).to_bytes(2, "big")
    sample = box(b"avc1", bytes(24) + dimensions + bytes(50))
    description = box(b"stsd", bytes(4) + b"\x00\x00\x00\x01" + sample)
    timing = box(b"stts", bytes(4) + (1).to_bytes(4, "big") + frames.to_bytes(4, "big") + (1).to_bytes(4, "big"))
    track = box(b"mdhd", bytes(12) + fps.to_bytes(4, "big") + frames.to_bytes(4, "big"))
    track += box(b"hdlr", bytes(8) + b"vide") + box(b"minf", box(b"stbl", description + timing))
    return (box(b"ftyp", b"isom" + bytes(8)) + box(b"moov", box(b"trak", box(b"mdia", track)))
            + box(b"mdat", bytes(128)))


class VideoFixture:
    def setup_video(self):
        self.directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, MEDIA_STORAGE_DIR=self.directory,
                                     PUBLIC_MEDIA_BASE_URL="https://media.example.com"))
        self.enterContext(patch("instagram_credentials._encryption_key", return_value=os.urandom(32)))
        self.enterContext(patch.object(main, "get_instagram_graph_api_version", return_value="v27.0"))
        self.enterContext(patch.object(main, "get_instagram_publish_api_key", return_value="synthetic"))
        self.enterContext(patch.object(video.graph, "get_instagram_graph_api_version", return_value="v27.0"))
        self.graph = self.enterContext(patch.object(video.graph, "_graph_request", side_effect=self.remote))
        self.owner = str(uuid4())
        self.other = str(uuid4())
        self.user = AuthenticatedUser("user", "Tester", self.owner)
        self.headers = {"X-Instagram-Publish-Key": "synthetic"}
        self.hooks = {}
        self.calls = []
        self.remote_status = "FINISHED"
        self.raw = mp4()
        with self.session.begin() as db:
            db.add_all([User(id=self.owner), User(id=self.other)])
            db.flush()
            permissions = ("instagram_basic", "instagram_content_publish")
            self.connection = credentials.store_instagram_business_connection(
                db, self.owner, "201", "301", "synthetic", [credentials.InstagramBusinessAccount("101")],
                permissions, permissions, "never",
            ).id

        def get_db():
            with self.session() as db:
                yield db
        self.enterContext(patch.dict(main.app.dependency_overrides, {
            main.get_db: get_db, main.get_current_user: lambda: self.user,
        }))
        self.client = TestClient(main.app, base_url="https://media.example.com")
        self.addCleanup(self.client.close)

    def prepare(self, kind="reel"):
        upload = self.client.post("/media/upload", data={"media_type": kind},
                                  files={"file": ("test.mp4", self.raw, "video/mp4")})
        self.assertEqual(upload.status_code, 200)
        self.asset = upload.json()["media_asset_id"]
        self.filename = upload.json()["filename"]
        result = self.client.post("/posts/create", json={
            "caption": "clip", "platform": "instagram", "media_type": kind,
            "instagram_account_id": "101", "media_asset_id": self.asset,
        })
        self.assertEqual(result.status_code, 200)
        self.post_id = result.json()["post_id"]
        self.url = f"/posts/{self.post_id}/publish/instagram/video"

    def remote(self, method, path, token, version, *, operation, **kwargs):
        self.assertTrue(token == "synthetic")
        self.calls.append(operation)
        if operation in self.hooks:
            self.hooks[operation]()
        if operation == "container_creation":
            self.assertEqual(path, "/101/media")
            self.form = kwargs["form"]
            return {"id": "container"}
        if operation == "container_status":
            return {"id": "container", "status_code": self.remote_status}
        if operation == "publish":
            self.assertEqual(path, "/101/media_publish")
            return {"id": "media-" + str(self.post_id)}
        media = dict(id="media-" + str(self.post_id), media_type="VIDEO", media_product_type="REELS", owner={"id": "101"},
                     timestamp=video.now().isoformat(), caption="clip", permalink="https://example.com/reel")
        if operation == "reconciliation" and path == "/101/media":
            return {"data": [media]}
        self.assertIn(operation, ("permalink", "reconciliation"))
        return media

    def queue(self):
        response = self.client.post(self.url, headers=self.headers)
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()["state"], "queued")

    def due(self, expired=False):
        with self.session.begin() as db:
            job = db.get(video.Job, self.post_id)
            job.due_at = video.now() - timedelta(seconds=1)
            if expired:
                job.expires_at = job.due_at

    def tick(self):
        self.assertTrue(video.run_once(self.session))

    def status(self):
        result = self.client.get(self.url)
        self.assertEqual(result.status_code, 200)
        return result.json()

    def rotate(self):
        with self.session.begin() as db:
            credentials.replace_instagram_business_connection_token(
                db, self.owner, self.connection, "synthetic", "never", None, 1,
            )

    def recover(self):
        with self.session() as db:
            return reconcile_post(db, self.post_id, self.owner, "v27.0",
                                  confirmed_media_id="media-" + str(self.post_id), operator_confirmed=True)

    def test_database_rejects_foreign_and_substituted_targets(self):
        if not hasattr(self, "post_id"):
            self.prepare()
        self.queue()
        with self.session.begin() as db:
            def target(owner, account):
                asset_id = str(uuid4())
                db.add(InstagramAccountCredential(
                    internal_user_id=owner, instagram_user_id=account, is_active=False,
                ))
                db.add(MediaAsset(
                    id=asset_id, owner_user_id=owner, storage_key=uuid4().hex + ".mp4",
                    media_type="reel", mime_type="video/mp4", file_size=100, sha256_hex="a" * 64,
                ))
                db.flush()
                post = Post(owner_user_id=owner, instagram_account_id=account,
                            media_asset_id=asset_id, platform="instagram", media_type="reel")
                db.add(post)
                db.flush()
                return post.id, asset_id

            foreign_post, foreign_asset = target(self.other, "202")
            _, own_asset = target(self.owner, "303")
            job = update(video.Job).where(video.Job.post_id == self.post_id)
            post = update(Post).where(Post.id == self.post_id)
            for change in (
                {"post_id": foreign_post},
                {"owner_user_id": self.other, "account_id": "202", "asset_id": foreign_asset},
                {"account_id": "202"}, {"asset_id": foreign_asset},
                {"account_id": "303"}, {"asset_id": own_asset},
            ):
                with self.subTest(change=change), self.assertRaises(IntegrityError), db.begin_nested():
                    db.execute(job.values(**change))
            for change in ({"instagram_account_id": "303"}, {"media_asset_id": own_asset},
                           {"platform": "facebook"}):
                with self.subTest(change=change), self.assertRaises(IntegrityError), db.begin_nested():
                    db.execute(post.values(**change))

    def test_database_rejects_invalid_job_state_and_duplicate_capability(self):
        if not hasattr(self, "post_id"):
            self.prepare()
        self.queue()
        with self.session.begin() as db:
            job = db.get(video.Job, self.post_id)
            self.assertEqual(job.generation, 1)
            change = update(video.Job).where(video.Job.post_id == self.post_id)
            for values in (
                {"generation": 0}, {"generation": -1}, {"media_type": "image"},
                {"state": "unknown"}, {"state": "creating"}, {"due_at": None},
                {"state": "publishing"}, {"state": "failed"},
                {"capability_hash": "a" * 64, "expires_at": video.now()},
            ):
                with self.subTest(values=values), self.assertRaises(IntegrityError), db.begin_nested():
                    db.execute(change.values(**values))
            second = Post(owner_user_id=self.owner, instagram_account_id=job.account_id,
                          media_asset_id=job.asset_id, platform="instagram", media_type="reel")
            db.add(second)
            db.flush()
            active = dict(state="creating", capability_hash="a" * 64,
                          expires_at=video.now() + video.TTL, due_at=video.now() + video.LEASE)
            db.execute(change.values(**active))
            with self.assertRaises(IntegrityError), db.begin_nested():
                db.add(video.Job(post_id=second.id, owner_user_id=self.owner, account_id=job.account_id,
                                 asset_id=job.asset_id, media_type="reel", generation=2, binding=job.binding,
                                 created_at=video.now(), updated_at=video.now(), **active))
                db.flush()


class InstagramVideoTests(VideoFixture, unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
        self.addCleanup(engine.dispose)
        @event.listens_for(engine, "connect")
        def enable_foreign_keys(connection, _):
            connection.execute("PRAGMA foreign_keys=ON")

        Base.metadata.create_all(engine)
        self.session = sessionmaker(bind=engine, autoflush=False)
        self.setup_video()

    def test_upload_delivery_range_poll_publish_both_modes(self):
        for kind in ("video", "reel"):
            self.prepare(kind)
            self.queue()
            self.assertEqual(self.client.post(self.url, headers=self.headers).status_code, 409)
            self.tick()
            self.assertEqual(self.form["media_type"], "REELS")
            self.assertEqual(self.form["share_to_feed"], "true" if kind == "video" else "false")
            url = self.form["video_url"]
            self.assertNotIn("cap=", str(self.status()))
            self.assertEqual(self.client.get("/media/" + self.filename).status_code, 404)
            self.assertEqual(self.client.head(url).status_code, 200)
            self.assertEqual(self.client.get(url + "0").status_code, 404)
            response = self.client.get(url, headers={"Range": "bytes=1-6"})
            self.assertEqual(response.status_code, 206)
            self.assertEqual(response.content, self.raw[1:7])
            self.assertFalse(video.run_once(self.session))
            self.due()
            self.tick()
            result = self.status()
            self.assertEqual(result["state"], "published")
            self.assertTrue(result["published_at"])
            self.assertTrue(result["instagram_media_id"])
            self.assertTrue(result["permalink"])
            self.assertEqual(self.client.get(url).status_code, 404)
            self.assertEqual(self.client.post(self.url, headers=self.headers).status_code, 409)
        self.assertEqual(self.calls.count("publish"), 2)

    def test_isolation_and_key(self):
        self.prepare()
        self.assertEqual(self.client.post(self.url, headers={"X-Instagram-Publish-Key": "wrong"}).status_code, 401)
        self.queue()
        self.user = AuthenticatedUser("other", "Other", self.other)
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.assertEqual(self.client.post(self.url, headers=self.headers).status_code, 404)
        self.graph.assert_not_called()

    def test_no_external_url_or_missing_target(self):
        self.prepare()
        for data in ({"media_url": "https://example.com/clip.mp4", "instagram_account_id": "101"},
                     {"media_asset_id": self.asset}):
            post = self.client.post("/posts/create", json=dict(
                caption="clip", platform="instagram", media_type="reel", **data
            )).json()
            result = self.client.post(f"/posts/{post['post_id']}/publish/instagram/video", headers=self.headers)
            self.assertEqual(result.status_code, 409)
        self.graph.assert_not_called()

    def test_tamper_and_invalid_track(self):
        self.prepare()
        self.queue()
        Path(self.directory, self.filename).write_bytes(self.raw[:-1] + b"x")
        self.tick()
        self.assertEqual(self.status()["state"], "failed")
        self.raw = self.raw.replace(b"avc1", b"junk")
        self.prepare()
        self.queue()
        self.tick()
        self.assertEqual(self.status()["error_code"], "unsupported_mp4_video_track")
        self.graph.assert_not_called()

    def test_duration_and_frame_rate_rejection_before_meta(self):
        for data, error in ((mp4(30), "invalid_video_duration"),
                            (mp4(300, 75), "unsupported_video_frame_rate")):
            self.raw = data
            self.prepare()
            self.queue()
            self.tick()
            self.assertEqual(self.status()["error_code"], error)
        self.graph.assert_not_called()

    def test_timeout_before_publish_allows_fresh_retry(self):
        self.prepare()
        self.queue()
        self.tick()
        original = self.form["video_url"]
        self.remote_status = "IN_PROGRESS"
        self.due()
        self.tick()
        self.assertEqual(self.status()["state"], "processing")
        self.due(expired=True)
        self.assertEqual(self.client.get(original).status_code, 404)
        self.tick()
        self.assertTrue(self.status()["retry_allowed"])
        self.queue()
        self.tick()
        self.assertNotEqual(original, self.form["video_url"])
        self.assertNotIn("publish", self.calls)

    def test_rotation_during_poll(self):
        self.prepare()
        self.queue()
        self.tick()
        self.hooks["container_status"] = self.rotate
        self.due()
        self.tick()
        self.assertEqual(self.status()["error_code"], "instagram_binding_changed")
        self.assertNotIn("publish", self.calls)

    def test_disconnect_invalidates_delivery(self):
        self.prepare()
        self.queue()
        self.tick()
        with self.session.begin() as db:
            credentials.disconnect_instagram_business_account(db, self.owner, "101")
        self.assertEqual(self.client.get(self.form["video_url"]).status_code, 404)
        self.due()
        self.tick()
        self.assertEqual(self.status()["state"], "failed")
        self.assertNotIn("publish", self.calls)

    def test_permission_revoked_during_poll(self):
        def revoke():
            with self.session.begin() as db:
                db.query(InstagramBusinessConnectionPermission).filter_by(
                    business_connection_id=self.connection, permission="instagram_content_publish"
                ).delete()
        self.prepare()
        self.queue()
        self.tick()
        self.hooks["container_status"] = revoke
        self.due()
        self.tick()
        self.assertNotIn("publish", self.calls)
        self.assertEqual(self.status()["state"], "failed")
        self.assertEqual(self.client.post(self.url, headers=self.headers).status_code, 409)

    def test_uncertain_result_sanitized_and_reconciled_once(self):
        def timeout():
            raise video.graph.InstagramTransportError("publish")
        self.prepare()
        self.queue()
        self.tick()
        self.hooks["publish"] = timeout
        self.due()
        self.tick()
        self.assertEqual(self.status()["state"], "reconciliation_required")
        self.assertEqual(self.client.post(self.url, headers=self.headers).status_code, 409)
        with self.session() as db, self.assertRaises(InstagramReconciliationError):
            reconcile_post(db, self.post_id, self.owner, "v27.0")
        self.recover()
        self.assertEqual(self.status()["state"], "published")
        self.assertEqual(self.calls.count("publish"), 1)

    def test_expired_publish_lease_requires_operator_and_never_retries(self):
        def crash():
            raise RuntimeError("simulated worker crash")
        self.prepare()
        self.queue()
        self.tick()
        self.due()
        self.hooks["publish"] = crash
        with self.assertRaisesRegex(RuntimeError, "worker crash"):
            self.tick()
        self.assertEqual(self.status()["state"], "publishing")
        with self.assertRaises(InstagramReconciliationError):
            self.recover()
        self.due()
        self.tick()
        self.assertFalse(self.status()["retry_allowed"])
        self.recover()
        self.assertEqual(self.status()["state"], "published")
        self.assertEqual(self.calls.count("publish"), 1)

    def test_stale_worker_cannot_publish(self):
        self.prepare()
        self.queue()
        self.tick()
        self.due()
        def supersede():
            del self.hooks["container_status"]
            self.due()
            self.tick()
        self.hooks["container_status"] = supersede
        self.tick()
        self.assertEqual(self.calls.count("publish"), 1)
        self.assertEqual(self.status()["state"], "published")

    def test_already_published_container_requires_matching_reel(self):
        self.prepare()
        self.queue()
        self.tick()
        self.due()
        self.remote_status = "PUBLISHED"
        self.tick()
        self.assertEqual(self.status()["state"], "reconciliation_required")
        with patch("instagram_reconciliation.get_account_media", return_value=[{
            "id": "media-" + str(self.post_id), "media_type": "VIDEO", "media_product_type": "STORY"
        }]), self.assertRaises(InstagramReconciliationError):
            self.recover()
        self.recover()
        self.assertEqual(self.status()["state"], "published")
        self.assertNotIn("publish", self.calls)

    def test_permalink_only_recovery(self):
        def fail():
            raise video.graph.InstagramPublishingError("untrusted remote response")
        self.prepare()
        self.queue()
        self.tick()
        self.hooks["permalink"] = fail
        self.due()
        self.tick()
        self.assertEqual(self.status()["error_code"], "permalink_recovery_required")
        self.assertTrue(self.status()["instagram_media_id"])
        self.recover()
        self.assertTrue(self.status()["permalink"])
        self.assertEqual(self.calls.count("publish"), 1)
