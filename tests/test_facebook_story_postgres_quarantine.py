"""Focused PostgreSQL tests for uncertain Facebook Story outcomes and isolation."""
import os
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

import facebook_story_publishing
import publishing_scheduler as scheduler
from disposable_facebook_story_fixture import create_facebook_story_fixture
from models import PublishingDestination, PublishingGroup


def main():
    os.environ["FACEBOOK_STORY_EXPERIMENTAL_ENABLED"] = "1"
    engine = create_engine(os.environ["STORY_PG_URL"], pool_pre_ping=True,
                           connect_args={"connect_timeout": 5})
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    uncertain_fixture = None
    with factory.begin() as db:
        uncertain_fixture = create_facebook_story_fixture(db)
    uncertain_id = uncertain_fixture["destination"].id
    with patch.object(scheduler, "validate_story_asset", return_value=uncertain_fixture["asset"]), \
         patch.object(scheduler.engines, "validate_facebook_page_target", return_value=uncertain_fixture["credential"]), \
         patch.object(scheduler.engines, "get_facebook_page_access_token", return_value="synthetic"), \
         patch.object(scheduler.engines, "get_facebook_graph_api_version", return_value="v27.0"), \
         patch.object(scheduler.facebook_story_publishing, "publish_photo_story", side_effect=facebook_story_publishing.FacebookStoryUncertainOutcome("synthetic uncertain outcome")) as publish:
        claim = scheduler.claim_specific(factory, "uncertain-worker", uncertain_id)
        assert claim is not None
        scheduler.execute(factory, claim)
        assert publish.call_count == 1
    with factory() as db:
        row = db.scalar(select(PublishingDestination).where(PublishingDestination.id == uncertain_id))
        assert row.status == "reconciliation_required"
        assert row.story_status == "reconciliation_required"
        assert row.error_code == "publish_outcome_unknown"
        assert row.story_remote_id is None
        assert row.next_retry_at is None
        assert row.lease_owner is None and row.lease_expires_at is None
    print("UNCERTAIN_QUARANTINE_PERSISTED_OK", flush=True)

    with factory.begin() as db:
        row = db.scalar(select(PublishingDestination).where(PublishingDestination.id == uncertain_id).with_for_update())
        group = db.scalar(select(PublishingGroup).where(PublishingGroup.id == row.group_id))
        group.scheduled_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        row.story_error_detail = "preserved uncertainty evidence"
    assert scheduler.claim_next(factory, "quarantine-worker") is None
    assert scheduler.claim_specific(factory, "bypass-worker", uncertain_id) is None
    with factory() as db:
        row = db.scalar(select(PublishingDestination).where(PublishingDestination.id == uncertain_id))
        assert row.story_status == "reconciliation_required"
        assert row.story_error_detail == "preserved uncertainty evidence"
    print("QUARANTINE_RECLAIM_BLOCKED_OK", flush=True)

    first = uncertain_fixture
    with factory.begin() as db:
        second = create_facebook_story_fixture(db)
    second_id = second["destination"].id
    with patch.object(scheduler, "validate_story_asset", return_value=first["asset"]), \
         patch.object(scheduler.engines, "validate_facebook_page_target", return_value=first["credential"]), \
         patch.object(scheduler.engines, "get_facebook_page_access_token", return_value="synthetic"), \
         patch.object(scheduler.engines, "get_facebook_graph_api_version", return_value="v27.0"), \
         patch.object(scheduler.facebook_story_publishing, "publish_photo_story", return_value={"story_id": "isolated-story-2", "photo_id": "isolated-photo-2", "status": "published"}) as publish:
        claim = scheduler.claim_specific(factory, "isolated-worker", second_id)
        assert claim is not None
        scheduler.execute(factory, claim)
        assert publish.call_count == 1
    with factory() as db:
        quarantined = db.scalar(select(PublishingDestination).where(PublishingDestination.id == uncertain_id))
        published = db.scalar(select(PublishingDestination).where(PublishingDestination.id == second_id))
        assert quarantined.story_status == "reconciliation_required"
        assert quarantined.story_remote_id is None
        assert published.status == "published" and published.story_remote_id == "isolated-story-2"
        assert published.owner_user_id != quarantined.owner_user_id
    print("CROSS_USER_DESTINATION_ISOLATION_OK", flush=True)
    engine.dispose()
    print("FACEBOOK_STORY_QUARANTINE_PG_OK tests=3 failures=0", flush=True)


if __name__ == "__main__":
    main()
