"""Isolated handoff, authorization fences and scheduler integration."""
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import OperationalError

import instagram_auto_sync_worker as worker
import facebook_reel_worker as reels
import facebook_video_worker as videos
import instagram_sync_dispatch as dispatch
import instagram_sync_pipeline as pipeline
import main
import publishing
import publishing_scheduler as scheduler
from models import (FacebookVideoJob, InstagramAutoSyncItem as Item, InstagramAutoSyncSettings as Settings,
                    InstagramAccountCredential, Post, PublishingDestination as Destination,
                    PublishingGroup as Group)
from tests.test_publishing_groups import PublishingFixture

BASE = "/instagram/auto-sync/"
NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


class DispatchTests(PublishingFixture):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, INSTAGRAM_AUTO_SYNC_ENABLED="1"))
        self.enterContext(patch.object(pipeline, "get_instagram_business_connection_token", return_value="fixture"))
        self.enterContext(patch("reel_compatibility.validate_reel_asset"))
        self.enterContext(patch.object(main, "_get_facebook_credentials_for_post", return_value=("alice-page", "fixture")))
        self.enterContext(patch.object(main, "get_facebook_graph_api_version", return_value="v27.0"))
        self.enterContext(patch.object(main, "get_facebook_permalink", return_value="https://example.org/post"))
        self.enterContext(patch.object(dispatch, "_resolve_owner_identity",
                                       return_value=SimpleNamespace(internal_user_id="alice",
                                                                    user_id="external",
                                                                    user_name="Tester")))
        self.fb = self.enterContext(patch.object(main, "publish_page_photo", return_value="alice-page_123"))
        self.ig = self.enterContext(patch.object(main, "publish_container", side_effect=AssertionError))
        self.addCleanup(self.ig.assert_not_called)
        with self.session.begin() as db:
            db.add(Settings(owner_user_id="alice", instagram_account_id="101", facebook_page_id="alice-page",
                            enabled=True, native_sharing_disabled_confirmed=True, activated_at=NOW, next_poll_at=NOW))

    def seed(self, kind="image"):
        with self.session.begin() as db:
            db.add(Item(owner_user_id="alice", instagram_account_id="101", facebook_page_id="alice-page",
                        instagram_media_id={"image":"11", "video":"12", "reel":"13"}[kind],
                        media_asset_id=self.assets["alice", kind], media_type=kind, caption="Test 🌿\n#caption",
                        status="imported", activated_at=NOW, published_at=NOW + timedelta(minutes=1)))

    def submit(self):
        return dispatch.dispatch_once(self.session, "alice")

    def history(self):
        return self.client.get(BASE + "history").json()["items"]

    def test_native_confirmation_and_default_off(self):
        self.client.post(BASE + "disable")
        self.assertEqual(self.client.post(BASE + "enable").status_code, 422)
        self.assertEqual(self.client.post(BASE + "enable", json={"native_sharing_disabled": False}).status_code, 409)
        self.assertEqual(self.client.post(BASE + "enable", json={"native_sharing_disabled": True}).status_code, 200)
        os.environ.pop("INSTAGRAM_AUTO_SYNC_ENABLED")
        self.seed()
        self.assertEqual(worker.run_batch(self.session), 0)
        self.assertEqual(self.submit(), "inactive")

    def test_all_types_facebook_only_replay_and_edit_guard(self):
        for kind in ("image", "video", "reel"):
            self.seed(kind)
            self.assertEqual(self.submit(), "submitted")
        self.assertEqual(self.submit(), "idle")
        with self.session() as db:
            self.assertEqual(db.query(Post).count(), 3)
            self.assertEqual(db.query(Destination).count(), 3)
            for item in db.scalars(select(Item)):
                group = db.get(Group, item.publishing_group_id)
                self.assertEqual(group.idempotency_key, dispatch.key(item))
                dest = db.scalars(select(Destination).filter_by(group_id=group.id)).one()
                post = db.get(Post, dest.post_id)
                self.assertEqual((post.platform, post.instagram_account_id, post.facebook_page_id),
                                 ("facebook", None, "alice-page"))
                self.assertEqual(post.caption, item.caption)
                self.assertEqual(post.media_type, item.media_type)
                self.assertEqual(post.owner_user_id, "alice")
            group_id = group.id
        self.assertEqual(self.client.put("/publishing/" + group_id, json=self.data).status_code, 409)
        self.assertEqual(self.client.post("/publishing/create", json=self.data,
                         headers={"Idempotency-Key": "ig-sync/forged"}).status_code, 422)

    def test_atomic_crash_before_link_and_restart(self):
        self.seed()
        attach = publishing._attach
        def interrupt(db, *args):
            attach(db, *args)
            db.flush()
            raise OperationalError(None, None, Exception())
        with patch.object(publishing, "_attach", side_effect=interrupt), self.assertRaises(OperationalError):
            self.submit()
        with self.session() as db:
            self.assertEqual(db.query(Group).count(), 0)
            self.assertEqual(db.query(Post).count(), 0)
            self.assertEqual(db.scalar(select(Item.status)), "imported")
        self.assertEqual(self.submit(), "submitted")
        self.assertEqual(self.submit(), "idle")

    def test_competing_claims_and_history(self):
        self.seed()
        self.submit()
        first = scheduler.claim_next(self.session, "first")
        self.assertIsNone(scheduler.claim_next(self.session, "other"))
        with self.session.begin() as db:
            d = db.get(Destination, first.destination)
            d.claimed_at -= timedelta(hours=1)
            d.lease_expires_at -= timedelta(hours=1)
        second = scheduler.claim_next(self.session, "other")
        scheduler.execute(self.session, first)
        self.fb.assert_not_called()
        scheduler.execute(self.session, second)
        self.fb.assert_called_once()
        self.assertEqual(self.history()[0]["publishing_status"], "published")
        self.assertEqual(self.history()[0]["publishing_attempts"], 2)

    def test_uncertain_marker_never_replays(self):
        self.seed()
        self.submit()
        with self.session.begin() as db:
            db.scalar(select(Post)).facebook_publish_started_at = NOW
        scheduler.run_batch(self.session, "recovery")
        self.assertEqual(self.history()[0]["status"], "reconciliation_required")
        self.assertEqual(self.submit(), "idle")
        self.fb.assert_not_called()

    def test_photo_consent_rechecked_after_first_commit(self):
        self.seed()
        self.submit()
        with patch.object(dispatch, "authorized", side_effect=[True, False]) as guard:
            scheduler.run_batch(self.session, "changed")
        self.assertEqual(guard.call_count, 2)
        self.fb.assert_not_called()
        self.assertEqual(self.history()[0]["status"], "failed")

    def test_disable_before_scheduler_and_queued_video(self):
        self.seed()
        self.seed("video")
        self.submit()
        self.submit()
        self.client.post(BASE + "disable")
        with self.session() as db:
            self.assertFalse(dispatch.video_authorized(db, db.scalar(select(Post).filter_by(media_type="video"))))
        scheduler.run_batch(self.session, "disabled")
        self.fb.assert_not_called()
        self.assertTrue(all(i["reason"] == "auto_sync_not_authorized" for i in self.history()))

    def test_cross_owner_and_disconnect(self):
        self.seed()
        self.assertEqual(dispatch.dispatch_once(self.session, "bob"), "inactive")
        self.submit()
        with self.session.begin() as db:
            db.execute(update(InstagramAccountCredential).where(
                InstagramAccountCredential.internal_user_id == "alice").values(is_active=False))
        scheduler.run_batch(self.session, "disconnected")
        self.fb.assert_not_called()
        self.assertEqual(self.history()[0]["status"], "failed")

    def test_disable_after_video_and_reel_queue_blocks_engine_markers(self):
        self.enterContext(patch.dict(os.environ, PUBLISHING_FACEBOOK_REELS_ENABLED="1"))
        for kind in ("video", "reel"):
            self.seed(kind)
            self.assertEqual(self.submit(), "submitted")
            scheduler.execute(self.session, scheduler.claim_next(self.session, "queue"))
        self.assertEqual([i["publishing_status"] for i in self.history()], ["submitted", "submitted"])
        self.assertEqual(self.client.post(BASE + "disable").status_code, 200)
        with self.session.begin() as db:
            video = db.scalars(select(FacebookVideoJob)).one()
            with self.assertRaises(videos._PreflightError) as caught:
                videos._validate_preflight(db, video)
            self.assertEqual(caught.exception.code, "auto_sync_not_authorized")
            self.assertIsNone(video.external_request_started_at)
            reel = db.scalars(select(reels.Job)).one()
            with self.assertRaises(reels.ReelError) as caught:
                reels._resources(db, reel, publishing.database_now(db))
            self.assertEqual(caught.exception.code, "authorization_required")
            self.assertIsNone(reel.publish_started_at)

    def test_retry_preflight_with_backoff(self):
        self.seed()
        with patch.object(main, "_prepare_post", side_effect=HTTPException(503)):
            self.assertEqual(self.submit(), "retry_wait")
            self.assertEqual(self.submit(), "idle")
        with self.session.begin() as db:
            db.execute(update(Item).values(dispatch_after=NOW))
        self.assertEqual(self.submit(), "submitted")
        self.assertEqual(len(self.history()), 1)

    def test_stagger_and_bounded_worker(self):
        self.seed()
        self.assertIn("SKIP LOCKED", str(worker._due(NOW).compile(dialect=postgresql.dialect())))
        with (patch.object(worker, "poll_once") as poll, patch.object(worker, "import_once") as consume):
            self.assertEqual(worker.run_batch(self.session, limit=1), 1)
            poll.assert_not_called()
            self.assertEqual(worker.run_batch(self.session), 0)
            with self.session.begin() as db:
                db.execute(update(Settings).values(next_work_at=NOW))
            self.assertEqual(worker.run_batch(self.session, interval=600), 1)
            poll.assert_called_once_with(self.session, "alice", 600)
            consume.assert_called_once()
            self.assertIsNotNone(self.history()[0]["publishing_group_id"])
            self.fb.assert_not_called()
