import unittest
from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database import Base
from facebook_image_reconciliation import ImageReconciliationError, reconcile_image
from models import MediaAsset, Post, PublishingDestination, PublishingGroup, User


class ImageReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(self.engine)
        self.db = sessionmaker(bind=self.engine)()
        owner = "image-owner"
        asset = MediaAsset(id=str(uuid4()), owner_user_id=owner, media_type="image", storage_key="a" * 32 + ".jpg", mime_type="image/jpeg", file_size=10, sha256_hex="b" * 64)
        self.db.add_all([User(id=owner), asset]); self.db.flush()
        self.post = Post(id=501, owner_user_id=owner, platform="facebook", media_type="image", facebook_page_id="1476639612199659", media_asset_id=asset.id, status="reconciliation_required", facebook_status="reconciliation_required", caption="caption")
        group_id = str(uuid4())
        self.group = PublishingGroup(id=group_id, owner_user_id=owner, idempotency_key="ig-sync/test", request_hash="c" * 64, caption="caption", media_asset_id=asset.id, media_type="image", scheduled_at=datetime.now(timezone.utc), created_at=datetime.now(timezone.utc), updated_at=datetime.now(timezone.utc))
        self.destination = PublishingDestination(id=str(uuid4()), group_id=group_id, post_id=501, owner_user_id=owner, media_asset_id=asset.id, media_type="image", platform="facebook", facebook_page_id="1476639612199659", status="reconciliation_required", attempt_count=2, submitted_at=datetime.now(timezone.utc), created_at=datetime.now(timezone.utc), updated_at=datetime.now(timezone.utc))
        self.db.add_all([self.post, self.group, self.destination]); self.db.commit()

    def tearDown(self):
        self.db.close(); self.engine.dispose()

    def evidence(self):
        return {"post_id": "1476639612199659_122117614737558008", "photo_id": "122117614713558008", "facebook_post_id": "1476639612199659_122117614737558008", "page_id": "1476639612199659", "caption": "caption", "published_at": "2026-12-21T07:19:53Z", "is_published": True, "permalink": "https://www.facebook.com/122102273157558008/posts/122117614737558008"}

    def test_success_preserves_attempt_and_is_idempotent(self):
        result = reconcile_image(self.db, owner_id="image-owner", post_id=501, group_id=self.group.id, destination_id=self.destination.id, evidence=self.evidence(), operator_label="operator", operator_confirmed=True)
        self.db.commit()
        self.assertFalse(result["idempotent"]); self.assertEqual(self.db.get(PublishingDestination, self.destination.id).attempt_count, 2)
        repeated = reconcile_image(self.db, owner_id="image-owner", post_id=501, group_id=self.group.id, destination_id=self.destination.id, evidence=self.evidence(), operator_label="operator", operator_confirmed=True)
        self.assertTrue(repeated["idempotent"])

    def test_invalid_evidence_and_cross_user_are_rejected(self):
        bad = self.evidence(); bad["caption"] = "wrong"
        with self.assertRaises(ImageReconciliationError): reconcile_image(self.db, owner_id="image-owner", post_id=501, group_id=self.group.id, destination_id=self.destination.id, evidence=bad, operator_label="operator", operator_confirmed=True)
        with self.assertRaises(ImageReconciliationError): reconcile_image(self.db, owner_id="other", post_id=501, group_id=self.group.id, destination_id=self.destination.id, evidence=self.evidence(), operator_label="operator", operator_confirmed=True)

    def test_conflicting_remote_post_is_rejected(self):
        other = Post(id=502, owner_user_id="image-owner", platform="facebook", media_type="image", facebook_page_id="1476639612199659", media_asset_id=self.post.media_asset_id, status="published", facebook_status="published", facebook_post_id=self.evidence()["facebook_post_id"], caption="other")
        self.db.add(other); self.db.commit()
        with self.assertRaises(ImageReconciliationError): reconcile_image(self.db, owner_id="image-owner", post_id=501, group_id=self.group.id, destination_id=self.destination.id, evidence=self.evidence(), operator_label="operator", operator_confirmed=True)


if __name__ == "__main__": unittest.main()
