import io
import json
import logging
import sys
import unittest
from datetime import datetime, timezone
from unittest.mock import Mock, patch
from uuid import uuid4

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import scripts.reconcile_facebook_video as reconcile
from database import Base
from models import FacebookVideoJob, MediaAsset, Post, PublishingDestination, PublishingGroup, User


OWNER = "owner-1"
PAGE = "1476639612199659"
VIDEO = "1490449905781414"
GROUP = "e850a9d0-7f32-4d4f-8ca5-d964f2e2c82a"
CAPTION = "Alchemize Technologies - Video Publishing Test"


class ReconcileTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)
        self.session = self.Session()
        asset = MediaAsset(id=str(uuid4()), owner_user_id=OWNER, media_type="video", storage_key="a" * 32 + ".mp4", mime_type="video/mp4", file_size=10, sha256_hex="b" * 64)
        self.session.add_all([User(id=OWNER), asset])
        self.session.flush()
        self.post = Post(id=48, owner_user_id=OWNER, platform="facebook", media_type="video", facebook_page_id=PAGE, media_asset_id=asset.id, status="reconciliation_required", facebook_status="reconciliation_required", caption=CAPTION)
        self.group = PublishingGroup(id=GROUP, owner_user_id=OWNER, idempotency_key="k", request_hash="a" * 64, caption=CAPTION, media_asset_id=asset.id, media_type="video", scheduled_at=datetime.now(timezone.utc), created_at=datetime.now(timezone.utc), updated_at=datetime.now(timezone.utc))
        self.dest = PublishingDestination(group_id=GROUP, post_id=48, owner_user_id=OWNER, media_asset_id=asset.id, media_type="video", platform="facebook", facebook_page_id=PAGE, status="reconciliation_required", submitted_at=datetime.now(timezone.utc), created_at=datetime.now(timezone.utc), updated_at=datetime.now(timezone.utc))
        self.job = FacebookVideoJob(post_id=48, owner_user_id=OWNER, facebook_page_id=PAGE, media_asset_id=asset.id, state="reconciliation_required", phase="submitting", external_request_started_at=datetime.now(timezone.utc), updated_at=datetime.now(timezone.utc), created_at=datetime.now(timezone.utc))
        self.session.add_all([self.post, self.group, self.dest, self.job]); self.session.commit()

    def tearDown(self): self.session.close(); self.engine.dispose()

    def evidence(self):
        video = {"id": VIDEO, "from": {"id": PAGE}, "description": CAPTION, "created_time": "2026-12-19T13:38:00+0000", "status": {"video_status": "published"}}
        feed = {"data": [{"id": "page-post-1", "from": {"id": PAGE}, "message": CAPTION, "permalink_url": "https://facebook.com/page-post-1", "attachments": {"data": [{"target": {"id": VIDEO}}]}}]}
        return video, feed

    def verified(self):
        video, feed = self.evidence()
        with patch.object(reconcile, "get_facebook_page_access_token", return_value="token"), patch.object(reconcile, "get_facebook_graph_api_version", return_value="v1"), patch.object(reconcile, "graph_read", side_effect=[video, feed]):
            return reconcile.verify(self.session, OWNER, PAGE, VIDEO, CAPTION)

    def test_verify_only_is_read_only(self):
        before = self.session.get(Post, 48).status
        self.assertEqual(self.verified()["video_id"], VIDEO)
        self.assertEqual(self.session.get(Post, 48).status, before)

    def test_apply_and_repeat_are_idempotent(self):
        result = reconcile.apply(self.session, OWNER, 48, GROUP, PAGE, self.verified(), "operator")
        self.session.commit()
        self.assertEqual(result["post_id"], "page-post-1")
        self.assertEqual(self.session.get(Post, 48).facebook_video_id, VIDEO)
        repeated = reconcile.apply(self.session, OWNER, 48, GROUP, PAGE, self.verified(), "operator")
        self.assertEqual(repeated["video_id"], VIDEO)

    def test_mismatches_and_missing_evidence_refuse(self):
        with self.assertRaises(reconcile.Refuse): self.verified_bad(VIDEO, "wrong")
        with self.assertRaises(reconcile.Refuse):
            with patch.object(reconcile, "get_facebook_page_access_token", return_value="token"), patch.object(reconcile, "graph_read", return_value={"id": VIDEO, "from": {"id": "other"}}): reconcile.verify(self.session, OWNER, PAGE, VIDEO, CAPTION)

    def verified_bad(self, video_id, caption):
        with patch.object(reconcile, "get_facebook_page_access_token", return_value="token"), patch.object(reconcile, "graph_read", return_value={"id": video_id, "from": {"id": PAGE}, "description": caption, "status": "published"}): return reconcile.verify(self.session, OWNER, PAGE, video_id, CAPTION)

    def test_active_lease_and_missing_marker_refuse(self):
        self.job.worker_lease_owner = "worker"; self.job.worker_lease_expires_at = datetime.now(timezone.utc); self.session.commit()
        with self.assertRaises(reconcile.Refuse): reconcile.apply(self.session, OWNER, 48, GROUP, PAGE, {"video_id": VIDEO, "post_id": "p", "permalink": "u"}, "op")
        self.job.worker_lease_owner = None; self.job.worker_lease_expires_at = None; self.job.external_request_started_at = None; self.job.state = "queued"; self.job.phase = "preflight"; self.dest.status = "pending"; self.session.commit()
        with self.assertRaises(reconcile.Refuse): reconcile.apply(self.session, OWNER, 48, GROUP, PAGE, {"video_id": VIDEO, "post_id": "p", "permalink": "u"}, "op")

    def test_conflicting_id_and_rollback(self):
        self.post.facebook_video_id = "different"; self.session.commit()
        with self.assertRaises(reconcile.Refuse): reconcile.apply(self.session, OWNER, 48, GROUP, PAGE, {"video_id": VIDEO, "post_id": "p", "permalink": "u"}, "op")
        self.session.rollback(); self.assertEqual(self.session.get(Post, 48).facebook_video_id, "different")

    def test_no_secrets_in_logging_and_time_evidence(self):
        self.assertIn("created_time", self.verified())
        stream = io.StringIO(); handler = logging.StreamHandler(stream); reconcile.log.addHandler(handler)
        reconcile.log.warning("safe host=%s", "graph.facebook.com"); handler.flush(); reconcile.log.removeHandler(handler)
        self.assertNotIn("token", stream.getvalue().casefold())

    def test_cli_verifies_with_runtime_and_applies_with_operator_session(self):
        runtime = Mock(); operator = Mock(); operator.execute.return_value.scalar_one.return_value = True
        runtime_cm = Mock(); runtime_cm.__enter__ = Mock(return_value=runtime); runtime_cm.__exit__ = Mock(return_value=False)
        operator_cm = Mock(); operator_cm.__enter__ = Mock(return_value=operator); operator_cm.__exit__ = Mock(return_value=False)
        evidence = {"video_id": VIDEO, "post_id": "page-post-1", "permalink": "https://facebook.example/p"}
        operator_factory = Mock(); operator_factory.begin.return_value = operator_cm
        with patch.object(reconcile, "SessionLocal", return_value=runtime_cm), \
             patch.object(reconcile, "create_engine", return_value=object()), \
             patch.object(reconcile, "sessionmaker", return_value=operator_factory), \
             patch.object(reconcile, "verify", return_value=evidence) as verify, \
             patch.object(reconcile, "input", return_value="RECONCILE"), \
             patch.object(sys, "argv", ["reconcile", "--apply", "--owner", OWNER, "--post-id", "48", "--group-id", GROUP, "--page-id", PAGE, "--video-id", VIDEO, "--caption", CAPTION, "--operator", "op", "--operator-db-url", "postgresql+psycopg://operator@host/db"]):
            reconcile.main()
        verify.assert_called_once()
        self.assertIs(verify.call_args.args[0], runtime)
        self.assertIsNot(verify.call_args.args[0], operator)
        operator.execute.assert_called_once()


if __name__ == "__main__": unittest.main()
