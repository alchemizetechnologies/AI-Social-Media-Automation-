"""Offline state machine tests. No SQL execution or network connections."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
import io
import json
import os
import threading
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

from sqlalchemy.dialects import postgresql

import facebook_reel_api as api
import facebook_reel_worker as worker
import publishing
import publishing_scheduler as scheduler
from models import FacebookReelJob as Job, FacebookPageCredential, MediaAsset, Post, PublishingGroup


REMOTE = "789"
URL = "https://rupload.facebook.com/video-upload/v27.0/789"
LINK = "https://www.facebook.com/reel/789/"


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.page = api.PageReels("123", "fixture", "v27.0")
        self.https = self.enterContext(patch.object(api.http.client, "HTTPSConnection"))
        self.conn = self.https.return_value

    def reply(self, body, status=200):
        self.conn.getresponse.return_value = NS(status=status, read=lambda _: json.dumps(body).encode())

    def test_start_upload_resume_and_finish(self):
        self.reply({"video_id": REMOTE, "upload_url": URL})
        self.assertEqual(self.page.start(), (REMOTE, URL))
        self.assertEqual(self.conn.request.call_args.args, ("POST", "/v27.0/123/video_reels"))
        self.assertIn(b"upload_phase=start", self.conn.request.call_args.kwargs["body"])
        self.reply({"success": True})
        stream = io.BytesIO(b"sample")
        self.page.upload(REMOTE, URL, stream, 6, 2)
        self.assertEqual(self.https.call_args.args[0], "rupload.facebook.com")
        self.assertEqual(stream.tell(), 2)
        headers = self.conn.request.call_args.kwargs["headers"]
        self.assertEqual((headers["file_size"], headers["offset"], headers["Content-Length"]), ("6", "2", "4"))
        self.page.finish(REMOTE, "hello & goodbye")
        body = self.conn.request.call_args.kwargs["body"]
        self.assertIn(b"upload_phase=finish", body)
        self.assertIn(b"video_state=PUBLISHED", body)
        self.assertNotIn(b"fixture", body)

    def test_untrusted_or_mismatched_upload_url(self):
        for url in (URL + "?token=x", URL + "#x", URL.replace("789", "987"), URL.replace("https", "http"),
                    URL.replace(".com", ".com.evil"), URL.replace(".com", ".com@evil"), URL + "/.."):
            with self.subTest(url=url), self.assertRaises(api.ReelError):
                self.page.upload(REMOTE, url, io.BytesIO(), 1, 0)
        self.https.assert_not_called()

    def test_no_redirect_or_raw_error(self):
        for status in (301, 307, 429, 500):
            self.reply({"error": {"message": "private diagnostic"}}, status)
            with self.assertRaises(api.ReelError) as caught:
                self.page.start()
            self.assertNotIn("private", str(caught.exception))
        self.assertEqual(self.conn.request.call_count, 4)

    def test_relative_permalink_requires_exact_remote(self):
        for path in ("/reel/789", "/reel/789/"):
            self.reply({"data": [{"id": REMOTE, "permalink_url": path}]})
            self.assertEqual(self.page.page_proof(REMOTE), "https://www.facebook.com" + path)
        for path in ("/reel/123/", "//evil.example/reel/789/"):
            self.reply({"data": [{"id": REMOTE, "permalink_url": path}]})
            with self.assertRaises(api.ReelError):
                self.page.page_proof(REMOTE)

    def test_exact_page_match(self):
        match = {"id": REMOTE, "permalink_url": LINK + "?tracking=x"}
        for rows in ([], [match, match], [{"id": "other"}], [dict(match, permalink_url="https://evil.example/")]):
            self.reply({"data": rows})
            with self.assertRaises(api.ReelError):
                self.page.page_proof(REMOTE)
        self.reply({"data": [match]})
        self.assertEqual(self.page.page_proof(REMOTE), LINK)


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.lock = threading.Lock()
        self.factory = NS(begin=self.begin)
        self.job = Job(post_id=1, owner_user_id="alice", facebook_page_id="123", media_asset_id="asset",
                       generation=0, state="queued", attempt_count=0, uploaded_bytes=0, upload_attempts=0,
                       due_at=self.now)
        self.post = Post(id=1, owner_user_id="alice", facebook_page_id="123", media_asset_id="asset",
                         platform="facebook", media_type="reel", status="queued", facebook_status="queued",
                         caption="sample")
        self.asset = MediaAsset(id="asset", storage_key="a"*32 + ".mp4", file_size=100, sha256_hex="f"*64)
        self.group = NS(id="group", caption="sample", cancelled_at=None, completed_at=None)
        self.page = NS(id="page", token_expires_at=None, encrypted_access_token=b"synthetic", encryption_key_version=1)
        self.dest = NS(id="d", owner_user_id="alice", post_id=1, facebook_page_id="123", instagram_account_id=None,
                       platform="facebook", media_type="reel", media_asset_id="asset", status="submitted",
                       submitted_at=self.now, lease_owner=None, attempt_count=1, cancelled_at=None, claimed_at=self.now,
                       created_at=self.now, completed_at=None, next_retry_at=None, error_code=None)
        self.enterContext(patch.object(worker, "database_now", side_effect=lambda db: self.now))
        self.enterContext(patch.object(worker, "_page_limit", return_value=None))
        self.enterContext(patch.object(worker, "get_facebook_graph_api_version", return_value="v27.0"))
        self.token = self.enterContext(patch.object(worker, "get_facebook_page_access_token", return_value="fixture"))
        self.api = Mock(token="fixture")
        self.enterContext(patch.object(worker, "PageReels", return_value=self.api))
        self.actual_upload = worker._upload
        self.upload = self.enterContext(patch.object(worker, "_upload", side_effect=self.outside))
        self.api.start.side_effect = lambda: self.outside() or (REMOTE, URL)
        self.api.status.side_effect = self.status
        self.api.finish.side_effect = self.outside
        self.api.page_proof.side_effect = lambda remote: self.outside() or LINK

    def outside(self, *_):
        self.assertFalse(self.lock.locked())

    def status(self, remote):
        self.outside()
        self.assertEqual(remote, REMOTE)
        if self.job.publish_started_at:
            return {"publishing_phase": {"status": "completed", "publish_status": "published"}}
        return {"uploading_phase": {"status": "completed", "bytes_transfered": 100}}

    @contextmanager
    def begin(self):
        with self.lock:
            yield self

    def expunge(self, asset):
        self.assertIs(asset, self.asset)

    def scalar(self, query):
        model = query.column_descriptions[0]["entity"]
        if model is Job and query._limit_clause is not None:
            self.query = query
            if (self.job.state not in worker.ACTIVE or self.job.due_at > self.now
                    or self.job.lease_expires_at and self.job.lease_expires_at > self.now):
                return None
        return {Job: self.job, Post: self.post, MediaAsset: self.asset, PublishingGroup: self.group,
                FacebookPageCredential: self.page}.get(model)

    def advance(self, steps):
        for _ in range(steps):
            self.now = max(self.job.due_at, self.now)
            worker.run_once(self.factory, "test")

    def sync(self):
        scheduler._sync_reel(Mock(), self.group, self.dest, self.post, self.job, self.now)
        return publishing._destination(self.group, self.dest, self.post, None, None, self.job)

    def test_complete_phases_preserve_iso_publish_time(self):
        self.api.status.side_effect = [
            {"uploading_phase": {"status": "complete", "bytes_transferred": 100}},
            {"publishing_phase": {"status": "complete", "publish_status": "published",
                                  "publish_time": "2026-01-01T05:29:59+05:30"}},
        ]
        self.advance(5)
        self.assertEqual(self.job.state, "published")
        expected = datetime(2025, 12, 31, 23, 59, 59, tzinfo=timezone.utc)
        self.assertEqual(self.job.published_at, expected)
        self.assertEqual(self.post.published_at, expected)
        self.api.finish.assert_called_once_with(REMOTE, "sample")

    def test_complete_and_history(self):
        self.advance(5)
        self.assertFalse(worker.run_once(self.factory, "another"))
        self.api.start.assert_called_once()
        self.api.finish.assert_called_once_with(REMOTE, "sample")
        self.assertIsNone(self.post.facebook_video_id)
        self.assertIsNone(self.post.facebook_post_id)
        detail = self.sync()
        self.assertEqual((detail["remote_id"], detail["status"], detail["permalink"]), (REMOTE, "published", LINK))
        self.assertIsNotNone(detail["published_at"])
        self.assertNotIn("fixture", str(detail))
        self.assertFalse(detail["retry_eligible"])
        self.token.assert_called_with(self, "alice", "123")

    def test_concurrent_claim_and_stale_save(self):
        barrier = threading.Barrier(2, timeout=4)
        def claim(name):
            barrier.wait()
            with self.begin():
                return worker._claim(self, name)
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(claim, ["a", "b"], timeout=6))
        first, = [work for work in results if work]
        self.assertIn("FOR UPDATE SKIP LOCKED", str(self.query.compile(dialect=postgresql.dialect())))
        self.now += worker.LEASE
        new = worker._claim(self, first.worker)
        self.assertGreater(new.generation, first.generation)
        worker._save(self, first, (REMOTE, URL), None)
        self.assertIsNone(self.job.remote_reel_id)

    def test_crash_after_marker_never_finishes_twice(self):
        self.advance(3)
        work = worker._claim(self, "crashed")
        self.assertEqual(work.operation, "finish")
        self.now += worker.LEASE
        self.advance(1)
        self.api.finish.assert_not_called()
        self.assertEqual(self.job.state, "published")

    def test_uncertain_finish_deadline_waits_for_due_poll(self):
        self.api.finish.side_effect = api.ReelError("provider_unavailable", True)
        self.advance(4)
        marker = self.job.publish_started_at
        self.assertIsNotNone(marker)
        self.assertEqual(self.job.due_at, self.now + timedelta(seconds=15))
        self.job.deadline_at = self.now - timedelta(seconds=1)
        self.assertIsNone(worker._claim(self, "early"))
        self.assertEqual(self.job.state, "verifying")
        self.now = self.job.due_at
        self.assertIsNone(worker._claim(self, "deadline"))
        self.assertEqual(self.job.state, worker.REVIEW)
        self.assertIsNone(self.job.due_at)
        self.assertFalse(self.sync()["retry_eligible"])
        self.assertTrue(worker.reconcile(self.factory, 1))
        self.advance(1)
        self.assertEqual(self.sync()["status"], "published")
        self.assertEqual(self.job.publish_started_at, marker)
        self.api.finish.assert_called_once()

    def test_ambiguous_finish_exact_proof_only(self):
        self.api.finish.side_effect = api.ReelError("provider_unavailable", True)
        self.api.page_proof.side_effect = api.ReelError("publication_unverified", True)
        self.advance(6)
        self.assertEqual(self.sync()["status"], worker.REVIEW)
        self.assertFalse(self.sync()["retry_eligible"])
        self.api.page_proof.side_effect = lambda remote: LINK
        self.assertTrue(worker.reconcile(self.factory, 1))
        self.advance(1)
        self.assertEqual(self.sync()["status"], "published")
        self.api.finish.assert_called_once()

    def test_upload_rechecks_after_probe_and_releases_transaction(self):
        self.upload.side_effect = self.actual_upload
        self.api.upload.side_effect = self.outside
        with patch.object(worker.media, "open_verified_video_snapshot") as snapshot, \
             patch.object(worker.media, "_probe", side_effect=self.outside), \
             patch.object(worker.media, "validate_profile"):
            self.advance(2)
            self.api.upload.assert_called_once_with(REMOTE, URL, snapshot.return_value.stream, 100, 0)
            snapshot.return_value.close.assert_called_once()
            self.assertEqual(self.job.state, "uploading")
            self.assertIsNone(self.job.error_code)

    def test_rotation_during_probe_prevents_upload(self):
        self.upload.side_effect = self.actual_upload
        with patch.object(worker.media, "open_verified_video_snapshot"), \
             patch.object(worker.media, "_probe", side_effect=lambda *_: setattr(
                 self.page, "encrypted_access_token", b"changed")), \
             patch.object(worker.media, "validate_profile"):
            self.advance(2)
        self.api.upload.assert_not_called()
        self.assertEqual(self.job.error_code, "authorization_required")

    def test_missing_upload_progress_waits_without_resubmission(self):
        self.advance(1)
        self.upload.side_effect = api.ReelError("provider_unavailable", True)
        self.advance(1)
        started = self.job.upload_started_at
        self.api.status.side_effect = lambda _: {
            "video_status": "uploading", "uploading_phase": {"status": "in_progress"},
            "processing_phase": {"status": "not_started"}, "publishing_phase": {"status": "not_started"},
        }
        self.advance(2)
        self.assertEqual(self.job.state, "uploading")
        self.assertEqual(self.job.due_at, self.now + timedelta(seconds=15))
        self.assertEqual(self.job.upload_started_at, started)
        self.assertEqual(self.job.uploaded_bytes, 0)
        self.api.finish.assert_not_called()
        self.api.status.side_effect = self.status
        self.advance(3)
        self.assertEqual(self.job.state, "published")
        self.api.start.assert_called_once()
        self.upload.assert_called_once()
        self.api.finish.assert_called_once_with(REMOTE, "sample")

    def test_missing_progress_expires_without_finish(self):
        self.advance(2)
        self.api.status.side_effect = lambda _: {
            "video_status": "uploading", "uploading_phase": {"status": "in_progress"}}
        self.advance(1)
        self.now = self.job.deadline_at
        self.advance(1)
        self.assertEqual(self.job.state, "failed")
        self.api.status.assert_called_once()
        self.upload.assert_called_once()
        self.api.finish.assert_not_called()

    def test_invalid_progress_still_fails_closed(self):
        self.advance(2)
        self.api.status.side_effect = lambda _: {
            "video_status": "uploading", "uploading_phase": {"status": "in_progress", "bytes_transferred": 101}}
        self.advance(1)
        self.assertEqual(self.job.error_code, "invalid_offset")
        self.api.finish.assert_not_called()

    def test_disabled_scheduler_reports_exit(self):
        with patch.dict(os.environ, {"PUBLISHING_SCHEDULER_ENABLED": "0"}), patch.object(
                scheduler, "run_batch") as batch, self.assertLogs(scheduler.log, "WARNING") as logs:
            scheduler.run()
        batch.assert_not_called()
        self.assertIn("PUBLISHING_SCHEDULER_ENABLED", logs.output[0])

    def test_resume_from_verified_offset(self):
        self.advance(1)
        self.upload.side_effect = api.ReelError("provider_unavailable", True)
        self.advance(1)
        self.api.status.side_effect = lambda _: {"uploading_phase": {"status": "error", "bytes_transfered": 43}}
        self.advance(1)
        self.assertEqual(worker._claim(self, "resumed").offset, 43)
        self.api.start.assert_called_once()

    def test_rotation_before_finish_and_manual_retry(self):
        self.advance(3)
        self.page.encrypted_access_token = b"rotated"
        self.advance(1)
        self.api.finish.assert_not_called()
        self.assertTrue(self.sync()["retry_eligible"])
        scheduler._queue_reel(self, self.post, self.job, self.now)
        self.advance(2)
        self.api.start.assert_called_once()
        self.api.finish.assert_called_once()

    def test_rotation_after_finish_blocks_write(self):
        self.advance(3)
        self.api.finish.side_effect = lambda *_: setattr(self.page, "encrypted_access_token", b"changed")
        self.advance(1)
        self.assertEqual(self.job.state, worker.REVIEW)
        self.assertFalse(self.sync()["retry_eligible"])

    def test_expired_credentials_and_sibling_preserved(self):
        self.group.media_type = "reel"
        self.group.media_asset_id = "asset"
        self.group.scheduled_at = self.group.created_at = self.now
        sibling = dict(platform="instagram", status="published", remote_id="sibling")
        self.page.token_expires_at = self.now
        self.advance(1)
        result = self.sync()
        self.assertEqual(result["error_code"], "authorization_required")
        history = publishing._response(self.group, [result, sibling])
        self.assertEqual(history["status"], "partial_success")
        self.assertEqual(history["destinations"][1]["remote_id"], "sibling")
        self.api.start.assert_not_called()

    def test_content_cannot_change_across_reauthorization(self):
        self.advance(1)
        self.job.credential_binding = None
        self.asset.sha256_hex = "b"*64
        self.advance(1)
        self.upload.assert_not_called()
        self.assertEqual(self.job.state, worker.REVIEW)

    def test_quota_defers_final_attempt(self):
        self.advance(3)
        due = self.now + timedelta(hours=4)
        with patch.object(worker, "_page_limit", return_value=due):
            self.advance(1)
        self.assertEqual(self.job.due_at, due)
        self.assertIsNone(self.job.publish_started_at)
        self.api.finish.assert_not_called()

    def test_scheduler_routes_reel_and_opt_in(self):
        with patch.dict(os.environ, PUBLISHING_FACEBOOK_REELS_ENABLED="1"):
            self.assertTrue(scheduler._dispatchable())
        db = Mock()
        scheduler._queue_reel(db, self.post, None, self.now)
        job = db.add.call_args.args[0]
        self.assertIsInstance(job, Job)
        self.assertEqual((job.post_id, job.media_asset_id, job.owner_user_id), (1, "asset", "alice"))

    def test_scheduler_sync_query_only_requires_014_after_opt_in(self):
        for enabled in ("0", "1"):
            with patch.dict(os.environ, PUBLISHING_FACEBOOK_REELS_ENABLED=enabled), \
                 patch.object(scheduler, "database_now", return_value=self.now):
                factory, db = Mock(), Mock()
                factory.begin.return_value = nullcontext(db)
                db.execute.return_value.first.return_value = None
                self.assertFalse(scheduler.sync_one(factory))
                query = db.execute.call_args.args[0]
                sql = str(query.compile(dialect=postgresql.dialect()))
                self.assertEqual("facebook_reel_jobs" in sql, enabled == "1")

    def test_wrong_upload_size_does_not_finish(self):
        self.api.status.side_effect = lambda _: {"uploading_phase": {
            "source_file_size": 50, "bytes_transfered": 50, "status": "completed"}}
        self.advance(3)
        self.assertEqual(self.job.state, "failed")
        self.api.finish.assert_not_called()

    def test_bounded_failures(self):
        self.api.start.side_effect = api.ReelError("rate_limited", True)
        self.advance(1)
        self.assertEqual(self.job.due_at, self.now + timedelta(seconds=15))
        self.advance(2)
        self.assertEqual(self.job.state, "failed")
        self.assertEqual(self.api.start.call_count, 3)

    def test_disabled_without_explicit_opt_in(self):
        with patch.dict(os.environ, {}, clear=True), patch("sys.argv", ["worker"]), \
             patch.object(worker, "run_once") as once:
            worker.main()
            once.assert_not_called()
