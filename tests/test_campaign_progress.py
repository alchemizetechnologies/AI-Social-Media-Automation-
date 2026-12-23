import unittest
from datetime import datetime, timezone
from uuid import uuid4
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database import Base
from models import Campaign, CampaignPost, Post, PublishingDestination, PublishingGroup, User
from campaign_schemas import CampaignCreate
import campaigns


class CampaignProgressTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://", poolclass=StaticPool)
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)
        with self.Session.begin() as db:
            db.add(User(id="alice"))

    def tearDown(self):
        self.engine.dispose()

    def make(self, statuses):
        with self.Session.begin() as db:
            c = Campaign(owner_user_id="alice", name="C", start_date=datetime(2027,1,1,tzinfo=timezone.utc),
                         end_date=datetime(2027,2,1,tzinfo=timezone.utc)); db.add(c); db.flush()
            base = (db.query(Post.id).order_by(Post.id.desc()).first() or (0,))[0]
            for offset, platform_statuses in enumerate(statuses, 1):
                index = base + offset
                post = Post(id=index, owner_user_id="alice", media_type="image", platform="facebook")
                db.add(post)
                group = PublishingGroup(id=str(uuid4()), owner_user_id="alice", idempotency_key=str(index),
                    request_hash="b"*64, caption="x", media_asset_id=str(uuid4()), media_type="image",
                    scheduled_at=datetime(2027,1,2,tzinfo=timezone.utc), created_at=datetime.now(timezone.utc),
                    updated_at=datetime.now(timezone.utc)); db.add(group); db.flush()
                db.add(CampaignPost(campaign_id=c.id, owner_user_id="alice", post_id=index,
                                    publishing_group_id=group.id))
                for platform, status in platform_statuses:
                    db.add(PublishingDestination(id=str(uuid4()), group_id=group.id, post_id=index,
                        owner_user_id="alice", media_asset_id=group.media_asset_id, media_type="image",
                        platform=platform, facebook_page_id="p" if platform == "facebook" else None,
                        instagram_account_id="i" if platform == "instagram" else None, status=status,
                        created_at=datetime.now(timezone.utc), updated_at=datetime.now(timezone.utc),
                        completed_at=datetime.now(timezone.utc) if status in ("published", "failed") else None,
                        cancelled_at=datetime.now(timezone.utc) if status == "cancelled" else None,
                        lease_owner="test-worker" if status == "claimed" else None,
                        claimed_at=datetime.now(timezone.utc) if status == "claimed" else None,
                        lease_expires_at=datetime(2027, 1, 3, tzinfo=timezone.utc) if status == "claimed" else None,
                        claim_generation=1 if status == "claimed" else 0,
                        next_retry_at=datetime(2027, 1, 2, tzinfo=timezone.utc) if status == "retry_wait" else None))
            db.flush()
            return c.id

    def progress(self, campaign_id):
        with self.Session() as db:
            return campaigns.serialize(db, db.get(Campaign, campaign_id))

    def test_platforms_partial_success_and_no_double_count(self):
        cid = self.make([[('facebook','published')], [('instagram','pending')],
                         [('facebook','failed')], [('facebook','cancelled')]])
        value = self.progress(cid)
        self.assertEqual(value["total_posts"], 4)
        self.assertEqual(value["published_posts"], 1)
        self.assertEqual(value["scheduled_posts"], 1)
        self.assertEqual(value["failed_posts"], 1)

    def test_empty_campaign_progress(self):
        cid = self.make([])
        value = self.progress(cid)
        self.assertEqual((value["total_posts"], value["progress_percent"]), (0, 0.0))

    def test_deletion_rejects_active_states_and_allows_cancelled(self):
        for status in ("pending", "claimed", "submitted", "retry_wait"):
            cid = self.make([[('facebook', status)]])
            with self.Session() as db, self.assertRaises(Exception):
                campaigns.soft_delete(db, "alice", cid)
        cid = self.make([[('facebook', 'cancelled')]])
        with self.Session() as db:
            campaigns.soft_delete(db, "alice", cid)
            self.assertIsNotNone(db.get(Campaign, cid).deleted_at)

    def test_campaign_cancellation_preserves_failed_and_cancels_pending(self):
        cid = self.make([[('facebook', 'pending')], [('facebook', 'failed')]])
        with self.Session() as db:
            result = campaigns.cancel_campaign(db, "alice", cid)
            self.assertEqual(result["cancelled"], 1)
            self.assertEqual(result["blocked"], 0)
            statuses = [x[0] for x in db.query(PublishingDestination.status).all()]
            self.assertIn("cancelled", statuses); self.assertIn("failed", statuses)

    def test_campaign_cancellation_blocks_claimed_and_is_repeat_safe(self):
        cid = self.make([[('facebook', 'claimed')], [('facebook', 'pending')]])
        with self.Session() as db:
            first = campaigns.cancel_campaign(db, "alice", cid)
            second = campaigns.cancel_campaign(db, "alice", cid)
            self.assertGreaterEqual(first["blocked"], 1)
            self.assertGreaterEqual(second["blocked"], 1)

    def test_failed_retry_does_not_retry_published_destination(self):
        cid = self.make([[('facebook', 'published')], [('facebook', 'failed')]])
        with self.Session() as db:
            result = campaigns.retry_failed(db, "alice", cid)
            self.assertEqual(result["skipped"], 1)
