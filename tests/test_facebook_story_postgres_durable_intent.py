"""Focused PostgreSQL checks for the durable Facebook Story intent boundary."""
import os
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from sqlalchemy import create_engine, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker

import publishing_scheduler as scheduler
from disposable_facebook_story_fixture import create_facebook_story_fixture
from models import PublishingDestination


def main():
    os.environ["FACEBOOK_STORY_EXPERIMENTAL_ENABLED"] = "1"
    engine = create_engine(os.environ["STORY_PG_URL"], pool_pre_ping=True,
                           connect_args={"connect_timeout": 5})
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    fixture = None
    with factory.begin() as db:
        fixture = create_facebook_story_fixture(db)
    did = fixture["destination"].id
    common = [
        patch.object(scheduler, "validate_story_asset", return_value=fixture["asset"]),
        patch.object(scheduler.engines, "validate_facebook_page_target", return_value=fixture["credential"]),
        patch.object(scheduler.engines, "get_facebook_page_access_token", return_value="synthetic"),
        patch.object(scheduler.engines, "get_facebook_graph_api_version", return_value="v27.0"),
    ]
    with common[0], common[1], common[2], common[3], \
         patch.object(scheduler.facebook_story_publishing, "publish_photo_story", return_value={"story_id": "durable-story", "photo_id": "durable-photo"}) as publish:
        claim = scheduler.claim_specific(factory, "durable-worker", did)
        assert claim is not None
        scheduler.execute(factory, claim)
        assert publish.call_count == 1
    with factory() as db:
        row = db.scalar(select(PublishingDestination).where(PublishingDestination.id == did))
        assert row.story_external_state == "confirmed"
        assert row.story_intent_generation == claim.generation
        assert row.story_intent_at is not None
        print("INTENT_BEFORE_PUBLISH_AND_CONFIRMATION=PASS", flush=True)

    with factory.begin() as db:
        failed = create_facebook_story_fixture(db)
    with patch.object(scheduler, "validate_story_asset", return_value=failed["asset"]), \
         patch.object(scheduler.engines, "validate_facebook_page_target", return_value=failed["credential"]), \
         patch.object(scheduler.engines, "get_facebook_page_access_token", return_value="synthetic"), \
         patch.object(scheduler.engines, "get_facebook_graph_api_version", return_value="v27.0"), \
         patch.object(scheduler, "_persist_facebook_story_intent", side_effect=SQLAlchemyError("intent commit failure")), \
         patch.object(scheduler.facebook_story_publishing, "publish_photo_story") as publish:
        claim = scheduler.claim_specific(factory, "intent-failure-worker", failed["destination"].id)
        scheduler.execute(factory, claim)
        assert publish.call_count == 0
    with factory() as db:
        row = db.scalar(select(PublishingDestination).where(PublishingDestination.id == failed["destination"].id))
        assert row.story_external_state is None and row.status == "retry_wait"
        print("INTENT_FAILURE_ZERO_EXTERNAL_CALLS=PASS", flush=True)

    with factory.begin() as db:
        interrupted = create_facebook_story_fixture(db)
    with common[0], common[1], common[2], common[3], \
         patch.object(scheduler.facebook_story_publishing, "publish_photo_story") as publish:
        claim = scheduler.claim_specific(factory, "interrupted-worker", interrupted["destination"].id)
        with factory() as db:
            scheduler._persist_facebook_story_intent(db, claim)
        with factory.begin() as db:
            row = db.scalar(select(PublishingDestination).where(PublishingDestination.id == claim.destination).with_for_update())
            expired = datetime.now(timezone.utc) - timedelta(seconds=1)
            row.claimed_at = expired - timedelta(minutes=1)
            row.lease_expires_at = expired
        assert scheduler.claim_next(factory, "recovery-worker") is None
        assert publish.call_count == 0
    with factory() as db:
        row = db.scalar(select(PublishingDestination).where(PublishingDestination.id == claim.destination))
        assert row.status == "reconciliation_required"
        print("EXPIRED_INTENT_QUARANTINED=PASS", flush=True)

    engine.dispose()
    print("FACEBOOK_STORY_DURABLE_INTENT_PG_OK scenarios=3 failures=0", flush=True)


if __name__ == "__main__":
    main()
