"""Focused PostgreSQL tests for Facebook Story lease protection/recovery."""
import os
from datetime import datetime, timedelta, timezone
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from unittest.mock import patch

import publishing_scheduler as scheduler
from disposable_facebook_story_fixture import create_facebook_story_fixture
from models import PublishingDestination


def main():
    os.environ["FACEBOOK_STORY_EXPERIMENTAL_ENABLED"] = "1"
    engine = create_engine(os.environ["STORY_PG_URL"], pool_pre_ping=True,
                           connect_args={"connect_timeout": 5})
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    with factory.begin() as db:
        fixture = create_facebook_story_fixture(db)
        did = fixture["destination"].id
    print("FIXTURE_COMMITTED", flush=True)

    active = scheduler.claim_specific(factory, "active-worker", did)
    assert active is not None
    blocked = scheduler.claim_next(factory, "other-worker")
    assert blocked is None
    with factory() as db:
        row = db.scalar(select(PublishingDestination).where(PublishingDestination.id == did))
        assert row.status == "claimed" and row.lease_owner == "active-worker"
        assert row.lease_expires_at > datetime.now(timezone.utc)
    print(f"ACTIVE_LEASE_PROTECTED_OK generation={active.generation}", flush=True)

    with factory.begin() as db:
        row = db.scalar(select(PublishingDestination).where(PublishingDestination.id == did).with_for_update())
        claimed = datetime.now(timezone.utc) - timedelta(seconds=2)
        row.claimed_at = claimed
        row.lease_expires_at = claimed + timedelta(seconds=1)
    recovered = scheduler.claim_next(factory, "recovery-worker")
    assert recovered is not None and recovered.destination == did
    assert recovered.generation == active.generation + 1
    print(f"INTERRUPTED_WORKER_RECOVERED_OK generation={recovered.generation}", flush=True)

    with patch.dict(os.environ, {"PUBLIC_MEDIA_BASE_URL": "https://media.example.com"}), \
         patch.object(scheduler, "validate_story_asset", return_value=fixture["asset"]), \
         patch.object(scheduler.engines, "validate_facebook_page_target", return_value=fixture["credential"]), \
         patch.object(scheduler.engines, "get_facebook_page_access_token", return_value="synthetic"), \
         patch.object(scheduler.engines, "get_facebook_graph_api_version", return_value="v27.0"), \
         patch.object(scheduler.facebook_story_publishing, "publish_photo_story", return_value={"story_id": "recovered-story-1", "photo_id": "recovered-photo-1", "status": "published"}) as publish:
        scheduler.execute(factory, recovered)
        assert publish.call_count == 1
    print("RECOVERED_MOCK_PUBLISH_COUNT=1", flush=True)

    with factory() as db:
        row = db.scalar(select(PublishingDestination).where(PublishingDestination.id == did))
        assert row.status == "published"
        assert row.story_status == "published"
        assert row.story_remote_id == "recovered-story-1"
        assert row.story_container_id == "recovered-photo-1"
        assert row.lease_owner is None and row.lease_expires_at is None
        assert scheduler.claim_specific(factory, "post-publish-worker", did) is None
    print("RECOVERED_PERSISTENCE_AND_RECLAIM_BLOCK_OK", flush=True)
    engine.dispose()
    print("FACEBOOK_STORY_LEASE_RECOVERY_PG_OK tests=3 failures=0", flush=True)


if __name__ == "__main__":
    main()
