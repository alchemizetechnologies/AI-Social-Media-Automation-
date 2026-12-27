"""Focused PostgreSQL tests for Facebook Story retry and terminal failure paths."""
import os
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from fastapi import HTTPException
from sqlalchemy import create_engine, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker

import publishing_scheduler as scheduler
from disposable_facebook_story_fixture import create_facebook_story_fixture
from models import PublishingDestination


def new_fixture(factory):
    with factory.begin() as db:
        return create_facebook_story_fixture(db)


def main():
    os.environ["FACEBOOK_STORY_EXPERIMENTAL_ENABLED"] = "1"
    engine = create_engine(os.environ["STORY_PG_URL"], pool_pre_ping=True,
                           connect_args={"connect_timeout": 5})
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    retry_fixture = new_fixture(factory)
    retry_id = retry_fixture["destination"].id
    with patch.object(scheduler, "validate_story_asset", side_effect=SQLAlchemyError("synthetic transient database failure")):
        claim = scheduler.claim_specific(factory, "retry-worker", retry_id)
        assert claim is not None
        scheduler.execute(factory, claim)
    with factory() as db:
        row = db.scalar(select(PublishingDestination).where(PublishingDestination.id == retry_id))
        assert row.status == "retry_wait" and row.error_code == "provider_unavailable"
        assert row.attempt_count == 1 and row.next_retry_at is not None
        assert row.lease_owner is None and row.lease_expires_at is None
        retry_due = row.next_retry_at
    assert scheduler.claim_next(factory, "too-early-worker") is None
    print(f"RETRYABLE_FAILURE_OK status=retry_wait attempts=1 retry_at={retry_due.isoformat()}", flush=True)

    with factory.begin() as db:
        row = db.scalar(select(PublishingDestination).where(PublishingDestination.id == retry_id).with_for_update())
        due = datetime.now(timezone.utc) - timedelta(seconds=1)
        row.next_retry_at = due
    recovered = scheduler.claim_next(factory, "retry-worker-2")
    assert recovered is not None and recovered.destination == retry_id
    assert recovered.generation == claim.generation + 1
    with patch.object(scheduler, "validate_story_asset", return_value=retry_fixture["asset"]), \
         patch.object(scheduler.engines, "validate_facebook_page_target", return_value=retry_fixture["credential"]), \
         patch.object(scheduler.engines, "get_facebook_page_access_token", return_value="synthetic"), \
         patch.object(scheduler.engines, "get_facebook_graph_api_version", return_value="v27.0"), \
         patch.object(scheduler.facebook_story_publishing, "publish_photo_story", return_value={"story_id": "retry-story-1", "photo_id": "retry-photo-1", "status": "published"}) as publish:
        scheduler.execute(factory, recovered)
        assert publish.call_count == 1
    with factory() as db:
        row = db.scalar(select(PublishingDestination).where(PublishingDestination.id == retry_id))
        assert row.status == "published" and row.story_status == "published"
        assert row.story_remote_id == "retry-story-1" and row.attempt_count == 2
        assert scheduler.claim_specific(factory, "after-success", retry_id) is None
    print(f"SUCCESSFUL_RETRY_OK generation={recovered.generation} successful_publications=1", flush=True)

    terminal_fixture = new_fixture(factory)
    terminal_id = terminal_fixture["destination"].id
    with patch.object(scheduler, "validate_story_asset", side_effect=HTTPException(422, "synthetic invalid media")):
        terminal_claim = scheduler.claim_specific(factory, "terminal-worker", terminal_id)
        assert terminal_claim is not None
        scheduler.execute(factory, terminal_claim)
    with factory() as db:
        row = db.scalar(select(PublishingDestination).where(PublishingDestination.id == terminal_id))
        assert row.status == "failed" and row.story_status == "failed"
        assert row.error_code == "invalid_media" and row.next_retry_at is None
        assert row.lease_owner is None and row.lease_expires_at is None
        assert scheduler.claim_specific(factory, "after-terminal", terminal_id) is None
    print("TERMINAL_FAILURE_OK status=failed error=invalid_media reclaim_blocked=true", flush=True)
    engine.dispose()
    print("FACEBOOK_STORY_RETRY_PG_OK tests=3 failures=0", flush=True)


if __name__ == "__main__":
    main()
