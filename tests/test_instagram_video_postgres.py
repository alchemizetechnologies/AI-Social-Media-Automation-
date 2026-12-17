"""Run only with tests/run_instagram_publishing_postgres.ps1 -Video."""
import io
import os
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor

from fastapi import UploadFile
from sqlalchemy import select
from starlette.datastructures import Headers

from tests.test_instagram_publishing_postgres import InstagramPostgresFixture, TIMEOUT
from tests.test_instagram_video import VideoFixture
import instagram_video as video
from schma import PostCreate


@unittest.skipUnless(os.getenv("RUN_INSTAGRAM_VIDEO_POSTGRES_TESTS") == "1",
                     "Requires isolated Instagram video runner")
class InstagramVideoPostgresTests(InstagramPostgresFixture, VideoFixture, unittest.TestCase):
    def setUp(self):
        self.setup_video()
        with self.session() as db:
            upload = UploadFile(io.BytesIO(self.raw), filename="clip.mp4",
                                headers=Headers({"content-type": "video/mp4"}))
            asset = self.app.upload_media(upload, "reel", db, self.user)
            self.post_id = self.app.create_post(PostCreate(
                caption="clip", media_type="reel", platform="instagram",
                media_asset_id=asset["media_asset_id"], instagram_account_id="101",
            ), db, self.user)["post_id"]
        self.addCleanup(self.clear_job)

    def clear_job(self):
        with self.session.begin() as db:
            db.query(video.Job).filter_by(post_id=self.post_id).delete()

    def queue(self):
        with self.session.begin() as db:
            video.enqueue(db, self.owner, self.post_id)

    def state(self):
        with self.session() as db:
            return db.get(video.Job, self.post_id).state

    def test_simultaneous_enqueue(self):
        start = threading.Barrier(2, timeout=TIMEOUT)

        def compete():
            start.wait()
            try:
                self.queue()
                return True
            except video.VideoError:
                return False

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(compete) for _ in range(2)]
            self.assertCountEqual([f.result(timeout=TIMEOUT) for f in futures], [True, False])
        self.assertEqual(self.state(), "queued")
        self.graph.assert_not_called()

    def test_workers_skip_locked_job(self):
        self.queue()
        with self.session.begin() as db:
            db.execute(select(video.Job).filter_by(post_id=self.post_id).with_for_update()).one()
            self.assertFalse(video.run_once(self.session))
        self.tick()
        self.assertEqual(self.calls, ["container_creation"])

    def test_no_locks_or_duplicate_worker_at_network_boundaries(self):
        def probe():
            with self.session.begin() as db:
                for model, condition in (
                    (video.Job, video.Job.post_id == self.post_id),
                    (video.Post, video.Post.id == self.post_id),
                    (self.models.InstagramBusinessConnection,
                     self.models.InstagramBusinessConnection.id == self.connection),
                ):
                    db.execute(select(model).where(condition).with_for_update(nowait=True)).one()
            self.assertFalse(video.run_once(self.session))
        self.hooks = dict.fromkeys(("container_creation", "container_status", "publish", "permalink"), probe)
        self.queue()
        self.tick()
        self.due()
        self.tick()
        self.assertEqual(self.calls, ["container_creation", "container_status", "publish", "permalink"])
        self.assertEqual(self.state(), "published")

    def test_rotation_in_other_session_during_poll(self):
        self.queue()
        self.tick()
        self.due()
        self.hooks["container_status"] = self.rotate
        self.tick()
        self.assertEqual(self.state(), "failed")
        self.assertNotIn("publish", self.calls)

    def test_stale_poll_cannot_publish_after_lease_reclaimed(self):
        self.queue()
        self.tick()
        self.due()
        entered, release = threading.Event(), threading.Event()

        def pause():
            entered.set()
            self.assertTrue(release.wait(TIMEOUT))

        self.hooks["container_status"] = pause
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(self.tick)
            try:
                self.assertTrue(entered.wait(TIMEOUT))
                del self.hooks["container_status"]
                self.due()
                self.tick()
            finally:
                release.set()
            first.result(timeout=TIMEOUT)
        self.assertEqual(self.calls.count("publish"), 1)
        self.assertEqual(self.state(), "published")

    def test_crash_after_publish_marker_blocks_second_worker(self):
        self.queue()
        self.tick()
        self.due()

        def crash():
            raise RuntimeError("simulated process loss")

        self.hooks["publish"] = crash
        with self.assertRaisesRegex(RuntimeError, "simulated process loss"):
            self.tick()
        self.due()
        self.tick()
        with self.assertRaises(video.VideoError):
            self.queue()
        self.assertEqual(self.state(), "reconciliation_required")
        self.recover()
        self.assertEqual(self.state(), "published")
        self.assertEqual(self.calls.count("publish"), 1)
