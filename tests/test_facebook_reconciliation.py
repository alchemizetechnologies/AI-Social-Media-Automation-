import unittest
from datetime import datetime, timezone

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from database import Base
from facebook_reconciliation import (
    FacebookReconciliationError,
    authorize_failed_facebook_retry,
)
from models import FacebookRetryRecoveryRecord, Post


class FacebookReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.session = sessionmaker(bind=self.engine)()

    def tearDown(self):
        self.session.close()
        self.engine.dispose()

    def create_post(self, **overrides):
        values = {
            "user_id": "facebook-user",
            "owner_user_id": "00000000-0000-4000-8000-000000000020",
            "user_name": "Test User",
            "caption": "Confirmed failed Facebook attempt",
            "image_url": "https://cdn.example.com/image.jpg",
            "media_type": "image",
            "platform": "instagram",
            "status": "published",
            "instagram_status": "published",
            "instagram_media_id": "instagram-media-20",
            "facebook_status": "failed",
            "facebook_post_id": None,
            "facebook_publish_started_at": datetime(
                2026,
                11,
                29,
                20,
                0,
                tzinfo=timezone.utc,
            ),
        }
        values.update(overrides)
        post = Post(**values)
        self.session.add(post)
        self.session.commit()
        return post

    def test_confirmed_failed_attempt_is_recovered_without_changing_instagram(self):
        post = self.create_post()
        prior_attempt = post.facebook_publish_started_at

        authorize_failed_facebook_retry(
            self.session,
            post.id,
            operator_name="operator",
            operator_confirmed=True,
        )

        self.session.refresh(post)
        self.assertEqual(post.status, "published")
        self.assertEqual(post.instagram_status, "published")
        self.assertEqual(post.instagram_media_id, "instagram-media-20")
        self.assertEqual(post.facebook_status, "failed")
        self.assertIsNone(post.facebook_post_id)
        self.assertIsNone(post.facebook_publish_started_at)

        recovery = self.session.query(FacebookRetryRecoveryRecord).one()
        self.assertEqual(recovery.post_id, post.id)
        self.assertEqual(recovery.operator_name, "operator")

        def normalize_utc(value):
            if value.tzinfo is None:
                return value.replace(tzinfo=timezone.utc)
            return value.astimezone(timezone.utc)

        self.assertEqual(
            normalize_utc(recovery.prior_facebook_publish_started_at),
            normalize_utc(prior_attempt),
        )

    def test_recovery_requires_confirmation_and_exact_failed_state(self):
        for overrides in (
            {"facebook_status": "reconciliation_required"},
            {"facebook_post_id": "already-published-page-post"},
            {"facebook_publish_started_at": None},
            {"media_type": "video"},
        ):
            with self.subTest(overrides=overrides):
                post = self.create_post(**overrides)
                with self.assertRaises(FacebookReconciliationError):
                    authorize_failed_facebook_retry(
                        self.session,
                        post.id,
                        operator_name="operator",
                        operator_confirmed=True,
                    )

        post = self.create_post()
        with self.assertRaises(FacebookReconciliationError):
            authorize_failed_facebook_retry(
                self.session,
                post.id,
                operator_name="operator",
                operator_confirmed=False,
            )

    def test_recovery_is_one_time_and_audits_only_successful_reset(self):
        post = self.create_post()
        authorize_failed_facebook_retry(
            self.session,
            post.id,
            operator_name="operator",
            operator_confirmed=True,
        )

        with self.assertRaises(FacebookReconciliationError):
            authorize_failed_facebook_retry(
                self.session,
                post.id,
                operator_name="operator",
                operator_confirmed=True,
            )

        self.assertEqual(
            self.session.query(FacebookRetryRecoveryRecord).count(),
            1,
        )


if __name__ == "__main__":
    unittest.main()
