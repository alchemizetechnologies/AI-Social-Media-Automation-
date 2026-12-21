import os
import unittest
from datetime import datetime, timedelta, timezone
from threading import Event
from unittest.mock import patch

from sqlalchemy import select
from sqlalchemy.dialects import postgresql

import main
import publishing_scheduler as scheduler
from tests import test_publishing_groups as fixtures
from models import FacebookVideoJob, InstagramVideoJob, Post, PublishingDestination as Destination


class SchedulerTests(unittest.TestCase):
    create = fixtures.PublishingTests.create

    def setUp(self):
        fixtures.PublishingTests.setUp(self)
        self.db = None

        def credentials(db, post):
            self.db = db
            return post.facebook_page_id, "fixture"

        def instagram(db, owner, account):
            self.db = db
            return "fixture", account

        def remote(result):
            def call(*args):
                self.assertFalse(self.db.in_transaction())
                return result
            return call

        self.fb = self.enterContext(patch.object(main, "_get_facebook_credentials_for_post", side_effect=credentials))
        self.enterContext(patch.object(main, "_get_instagram_credentials_for_owner", side_effect=instagram))
        self.enterContext(patch.object(main, "instagram_publishing_binding", return_value=("fixture",)))
        self.enterContext(patch.object(main, "get_facebook_graph_api_version", return_value="v27.0"))
        for method, value in (
            ("publish_page_photo", "page_1"), ("get_facebook_permalink", "https://example.com/f"),
            ("create_image_container", "12"), ("wait_for_container", None),
            ("publish_container", "13"), ("get_media_permalink", "https://example.com/i"),
        ):
            setattr(self, method, self.enterContext(patch.object(main, method, side_effect=remote(value))))

    def detail(self, group):
        return self.client.get("/publishing/" + group["id"]).json()

    def expire(self, claim):
        with self.session.begin() as db:
            d = db.get(Destination, claim.destination)
            d.claimed_at -= timedelta(hours=1)
            d.lease_expires_at -= timedelta(hours=1)

    def test_dual_photo_services_once_without_open_transactions(self):
        group = self.create().json()
        self.assertEqual(scheduler.run_batch(self.session, "a"), 2)
        self.assertEqual(scheduler.run_batch(self.session, "b"), 0)
        self.publish_page_photo.assert_called_once()
        self.publish_container.assert_called_once()
        result = self.detail(group)
        self.assertTrue(result["completed_at"])
        self.assertEqual(result["status"], "published")
        self.assertEqual([d["remote_id"] for d in result["destinations"]], ["page_1", "13"])
        self.assertEqual([d["permalink"] for d in result["destinations"]],
                         ["https://example.com/f", "https://example.com/i"])
        for d in result["destinations"]:
            self.assertTrue(d["published_at"])
            self.assertFalse(d["retry_eligible"])
            self.assertEqual(d["status"], "published")
            self.assertEqual(d["attempt_count"], 1)
            self.assertTrue(d["submitted_at"])

    def test_future_and_cancelled_excluded(self):
        group = self.create().json()
        self.client.post("/publishing/" + group["id"] + "/cancel")
        future = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        self.assertEqual(self.create("later", scheduled_at=future).status_code, 200)
        self.assertEqual(scheduler.run_batch(self.session, "a"), 0)

    def test_generation_and_expired_claim(self):
        group = self.create(instagram_account_id=None).json()
        first = scheduler.claim_next(self.session, "a")
        self.assertIsNone(scheduler.claim_next(self.session, "b"))
        self.assertEqual(self.client.post("/publishing/" + group["id"] + "/cancel").status_code, 409)
        self.expire(first)
        second = scheduler.claim_next(self.session, "a")
        self.assertGreater(second.generation, first.generation)
        scheduler.execute(self.session, first)
        self.publish_page_photo.assert_not_called()
        scheduler.execute(self.session, second)
        self.publish_page_photo.assert_called_once()

    def test_durable_marker_prevents_retry_after_restart(self):
        group = self.create(instagram_account_id=None).json()
        claim = scheduler.claim_next(self.session, "a")
        with self.session.begin() as db:
            p = db.get(Post, group["destinations"][0]["post_id"])
            p.facebook_publish_started_at = datetime.now(timezone.utc)
        self.expire(claim)
        scheduler.run_batch(self.session, "b")
        self.publish_page_photo.assert_not_called()
        self.assertEqual(self.detail(group)["destinations"][0]["status"], scheduler.REVIEW)

    def test_lost_generation_during_polling(self):
        group = self.create(facebook_page_id=None).json()
        claim = scheduler.claim_next(self.session, "a")

        def take_over(*args):
            self.assertFalse(self.db.in_transaction())
            self.expire(claim)
            self.next_claim = scheduler.claim_next(self.session, "b")

        self.wait_for_container.side_effect = take_over
        scheduler.execute(self.session, claim)
        self.publish_container.assert_not_called()
        self.assertEqual(self.detail(group)["destinations"][0]["status"], "claimed")
        self.wait_for_container.side_effect = None
        with patch.object(main, "verify_saved_container_owner") as verify:
            scheduler.execute(self.session, self.next_claim)
            verify.assert_called_once()
        self.publish_container.assert_called_once()

    def test_safe_retry_bounded_and_independent(self):
        group = self.create().json()
        self.create_image_container.side_effect = main.InstagramTransportError("create")
        for i in range(3):
            scheduler.run_batch(self.session, "a")
            fb, ig = self.detail(group)["destinations"]
            self.assertEqual(fb["status"], "published")
            self.assertEqual(ig["attempt_count"], i + 1)
            if i < 2:
                self.assertEqual(ig["status"], "retry_wait")
                delay = datetime.fromisoformat(ig["next_retry_at"]) - datetime.fromisoformat(ig["updated_at"])
                self.assertEqual(delay.total_seconds(), 30 * 2 ** i)
                self.assertIsNone(scheduler.claim_next(self.session, "a"))
                with self.session.begin() as db:
                    db.get(Destination, ig["id"]).next_retry_at -= timedelta(hours=1)
        self.assertEqual(ig["status"], "failed")
        self.assertFalse(ig["retry_eligible"])
        self.assertEqual(self.retry(group, ig).status_code, 409)
        self.publish_page_photo.assert_called_once()
        self.publish_container.assert_not_called()

    def test_unknown_publish_and_operator_recovery(self):
        group = self.create(facebook_page_id=None).json()
        self.publish_container.side_effect = main.InstagramTransportError("publish")
        scheduler.run_batch(self.session, "a")
        d = self.detail(group)["destinations"][0]
        self.assertEqual(d["status"], scheduler.REVIEW)
        self.assertEqual(self.retry(group, d).status_code, 409)
        with self.session.begin() as db:
            p = db.get(Post, d["post_id"])
            p.status = p.instagram_status = "published"
            p.instagram_media_id = "99"
            p.published_at = datetime.now(timezone.utc)
        scheduler.run_batch(self.session, "a")
        self.assertEqual(self.detail(group)["destinations"][0]["status"], "published")
        self.publish_container.assert_called_once()

    def test_credentials_failure_does_not_block_sibling(self):
        group = self.create().json()
        self.fb.side_effect = main.FacebookConfigurationError("private diagnostic")
        scheduler.run_batch(self.session, "a")
        result = self.detail(group)
        self.assertNotIn("private diagnostic", str(result))
        self.assertEqual([d["status"] for d in result["destinations"]], ["failed", "published"])
        self.publish_page_photo.assert_not_called()

    def retry(self, group, destination):
        return self.client.post("/publishing/" + group["id"] + "/retry",
                                json={"destination_id": destination["id"]})

    def test_retry_is_explicit_and_preserves_published_sibling(self):
        group = self.create().json()
        with patch.object(main, "_get_facebook_credentials_for_post",
                          side_effect=main.FacebookConfigurationError("private")):
            scheduler.run_batch(self.session, "one")
        result = self.detail(group)
        self.assertEqual(result["status"], "partial_success")
        fb, ig = result["destinations"]
        self.assertTrue(fb["retry_eligible"])
        self.assertEqual(self.retry(group, ig).status_code, 409)
        self.assertEqual(self.retry(self.create("other", scheduled_at=(
            datetime.now(timezone.utc) + timedelta(days=1)).isoformat()).json(), fb).status_code, 404)
        queued = self.retry(group, fb).json()
        self.assertIsNone(queued["completed_at"])
        self.assertEqual(queued["destinations"][1], ig)
        self.assertEqual(self.retry(group, fb).status_code, 409)
        self.assertEqual(self.client.post("/publishing/" + group["id"] + "/cancel").status_code, 409)
        scheduler.run_batch(self.session, "two")
        self.assertEqual(self.detail(group)["status"], "published")
        self.assertEqual(self.detail(group)["destinations"][0]["attempt_count"], 2)
        self.publish_page_photo.assert_called_once()
        self.publish_container.assert_called_once()

    def test_retry_owner_csrf_session_and_attempt_limit(self):
        group = self.create(instagram_account_id=None).json()
        self.fb.side_effect = main.FacebookConfigurationError("private")
        scheduler.run_batch(self.session, "one")
        fb = self.detail(group)["destinations"][0]
        self.identity.internal_user_id = "bob"
        self.assertEqual(self.retry(group, fb).status_code, 404)
        self.identity.internal_user_id = "alice"
        for _ in range(2):
            self.assertEqual(self.retry(group, fb).status_code, 200)
            scheduler.run_batch(self.session, "two")
        self.assertEqual(self.retry(group, fb).status_code, 409)
        del self.client.headers["X-CSRF-Token"]
        self.assertEqual(self.retry(group, fb).status_code, 403)
        self.client.cookies.clear()
        self.assertEqual(self.retry(group, fb).status_code, 401)
        self.publish_page_photo.assert_not_called()

    def test_rotation_before_submission_requires_new_authorization(self):
        group = self.create(facebook_page_id=None).json()
        with patch.object(main, "instagram_publishing_binding", side_effect=[("old",), ("new",)]):
            scheduler.run_batch(self.session, "one")
        self.publish_container.assert_not_called()
        ig = self.detail(group)["destinations"][0]
        self.assertEqual(ig["error_code"], "authorization_required")
        self.assertEqual(self.retry(group, ig).status_code, 200)
        with patch.object(main, "verify_saved_container_owner") as check:
            scheduler.run_batch(self.session, "two")
            check.assert_called_once()
        self.publish_container.assert_called_once()
        self.create_image_container.assert_called_once()

    def test_video_transient_failure_reuses_job_with_new_generation(self):
        group = self.create(media_type="video", media_asset_id=self.assets["alice", "video"],
                            facebook_page_id=None).json()
        with patch.object(scheduler.instagram_video, "get_instagram_publishing_token", return_value="fixture"), \
             patch.object(scheduler.instagram_video, "instagram_publishing_binding",
                          return_value=("101", datetime.now(timezone.utc), "connection", 1)):
            scheduler.run_batch(self.session, "one")
            with self.session.begin() as db:
                job = db.scalars(select(InstagramVideoJob)).one()
                generation = job.generation
                scheduler.instagram_video._transition(job, db.get(Post, job.post_id),
                                                       "failed", "creation_unavailable")
            self.assertTrue(scheduler.sync_one(self.session))
            self.assertEqual(self.detail(group)["status"], "retry_wait")
            with self.session.begin() as db:
                db.scalars(select(Destination)).one().next_retry_at -= timedelta(hours=1)
            scheduler.run_batch(self.session, "two")
            with self.session() as db:
                job = db.scalars(select(InstagramVideoJob)).one()
                self.assertGreater(job.generation, generation)
                self.assertEqual(job.state, "queued")

    def test_facebook_video_targeted_authorization_only(self):
        group = self.create(media_type="video", media_asset_id=self.assets["alice", "video"],
                            instagram_account_id=None).json()
        scheduler.run_batch(self.session, "one")
        self.assertFalse(scheduler.process_facebook_video(self.session, "one"))
        with patch.dict(os.environ, FACEBOOK_VIDEO_WORKER_ENABLED="1", PUBLISHING_FACEBOOK_VIDEO_ENABLED="1",
                        META_VIDEO_SUBMISSION_ENABLED="1", META_VIDEO_POLLING_ENABLED="1"), \
             patch.object(scheduler.facebook_worker, "run_authorized_job_once") as run:
            self.assertTrue(scheduler.process_facebook_video(self.session, "one"))
            auth = run.call_args.args[1]
            self.assertEqual(auth.post_id, group["destinations"][0]["post_id"])
            self.assertEqual((auth.owner_user_id, auth.facebook_page_id), ("alice", "alice-page"))
            self.assertTrue(auth.allow_meta_submission)
            self.assertTrue(auth.consume())
            self.assertFalse(auth.consume())

    def test_video_submission_then_worker_results(self):
        group = self.create(media_type="video", media_asset_id=self.assets["alice", "video"]).json()
        with patch.object(scheduler.instagram_video, "get_instagram_publishing_token", return_value="fixture"), \
             patch.object(scheduler.instagram_video, "instagram_publishing_binding",
                          return_value=("101", datetime.now(timezone.utc), "connection", 1)):
            self.assertEqual(scheduler.run_batch(self.session, "a"), 2)
        self.assertEqual([d["status"] for d in self.detail(group)["destinations"]], ["submitted"] * 2)
        with self.session.begin() as db:
            fb = db.scalars(select(FacebookVideoJob)).one()
            fb.state = "failed"
            ig = db.scalars(select(InstagramVideoJob)).one()
            ig.state, ig.due_at, ig.container_id = "published", None, "42"
            p = db.get(Post, ig.post_id)
            p.status = p.instagram_status = "published"
            p.instagram_media_id = "43"
            p.published_at = datetime.now(timezone.utc)
        self.assertEqual(scheduler.run_batch(self.session, "a"), 0)
        result = self.detail(group)
        self.assertTrue(result["completed_at"])
        self.assertEqual([d["status"] for d in result["destinations"]], ["failed", "published"])

    def test_reel_handoff_is_instagram_only(self):
        group = self.create(media_type="reel", media_asset_id=self.assets["alice", "reel"],
                            facebook_page_id=None).json()
        with patch.object(scheduler.instagram_video, "get_instagram_publishing_token", return_value="fixture"), \
             patch.object(scheduler.instagram_video, "instagram_publishing_binding",
                          return_value=("101", datetime.now(timezone.utc), "connection", 1)):
            self.assertEqual(scheduler.run_batch(self.session, "a"), 1)
        self.assertEqual(self.detail(group)["destinations"][0]["status"], "submitted")
        with self.session() as db:
            self.assertIsNone(db.scalar(select(FacebookVideoJob)))
            self.assertEqual(db.scalars(select(InstagramVideoJob)).one().media_type, "reel")

    def test_permalink_failure_does_not_resubmit(self):
        group = self.create(instagram_account_id=None).json()
        self.get_facebook_permalink.side_effect = main.FacebookTransportError("permalink")
        scheduler.run_batch(self.session, "a")
        self.assertEqual(self.detail(group)["destinations"][0]["status"], "published")
        self.assertEqual(scheduler.run_batch(self.session, "a"), 0)
        self.publish_page_photo.assert_called_once()

    def test_opt_in_batch_and_shutdown(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(scheduler, "run_batch") as run:
            scheduler.run()
            run.assert_not_called()
        self.create()
        stop = Event()
        stop.set()
        self.assertEqual(scheduler.run_batch(self.session, "a", stop=stop), 0)
        self.assertEqual(scheduler.run_batch(self.session, "a", limit=1), 1)
        query = scheduler._candidate(datetime.now(timezone.utc), Destination.status == "pending")
        sql = str(query.compile(dialect=postgresql.dialect()))
        self.assertIn("FOR UPDATE OF publishing_groups, publishing_destinations SKIP LOCKED", sql)
