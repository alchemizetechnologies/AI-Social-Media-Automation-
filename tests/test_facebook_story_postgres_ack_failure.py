"""Characterize Facebook Story acknowledgement persistence failure on PostgreSQL."""
import os
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import sessionmaker

import publishing_scheduler as scheduler
from disposable_facebook_story_fixture import create_facebook_story_fixture
from models import PublishingDestination


def main():
    os.environ["FACEBOOK_STORY_EXPERIMENTAL_ENABLED"] = "1"
    engine = create_engine(os.environ["STORY_PG_URL"], pool_pre_ping=True,
                           connect_args={"connect_timeout": 5})
    fault_engine = create_engine(os.environ["STORY_FAULT_DDL_URL"], connect_args={"connect_timeout": 5})
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory.begin() as db:
        fixture = create_facebook_story_fixture(db)
        did = fixture["destination"].id
    with sessionmaker(bind=fault_engine, expire_on_commit=False).begin() as db:
        db.execute(text("""
            CREATE OR REPLACE FUNCTION reject_story_ack() RETURNS trigger
            LANGUAGE plpgsql AS $$ BEGIN
                IF NEW.story_remote_id IS DISTINCT FROM OLD.story_remote_id
                   AND NEW.story_remote_id IS NOT NULL THEN
                    RAISE EXCEPTION 'synthetic acknowledgement persistence failure';
                END IF;
                RETURN NEW;
            END $$;
        """))
        db.execute(text("""
            CREATE TRIGGER reject_story_ack_trigger
            BEFORE UPDATE ON publishing_destinations
            FOR EACH ROW EXECUTE FUNCTION reject_story_ack()
        """))
    print("FIXTURE_AND_FAILURE_TRIGGER_COMMITTED", flush=True)

    publisher_calls = 0
    def successful_publish(*args, **kwargs):
        nonlocal publisher_calls
        publisher_calls += 1
        return {"story_id": "externally-confirmed-story-1", "photo_id": "externally-confirmed-photo-1", "status": "published"}

    with patch.object(scheduler, "validate_story_asset", return_value=fixture["asset"]), \
         patch.object(scheduler.engines, "validate_facebook_page_target", return_value=fixture["credential"]), \
         patch.object(scheduler.engines, "get_facebook_page_access_token", return_value="synthetic"), \
         patch.object(scheduler.engines, "get_facebook_graph_api_version", return_value="v27.0"), \
         patch.object(scheduler.facebook_story_publishing, "publish_photo_story", side_effect=successful_publish):
        claim = scheduler.claim_specific(factory, "ack-failure-worker", did)
        assert claim is not None
        scheduler.execute(factory, claim)
    assert publisher_calls == 1
    print("EXTERNAL_PUBLICATION_CONFIRMED_ONCE_BEFORE_FAILURE", flush=True)

    with factory() as db:
        row = db.scalar(select(PublishingDestination).where(PublishingDestination.id == did))
        print(f"POST_FAILURE_STATE status={row.status} story_status={row.story_status} remote={row.story_remote_id} container={row.story_container_id} error={row.error_code} attempts={row.attempt_count} retry_at={row.next_retry_at} lease={row.lease_owner} generation={row.claim_generation}", flush=True)
        failure_state = (row.status, row.story_status, row.story_remote_id, row.story_container_id, row.error_code, row.attempt_count, row.next_retry_at, row.lease_owner, row.claim_generation)

    with sessionmaker(bind=fault_engine, expire_on_commit=False).begin() as db:
        db.execute(text("DROP TRIGGER reject_story_ack_trigger ON publishing_destinations"))
        db.execute(text("DROP FUNCTION reject_story_ack()"))
    print("FAILURE_TRIGGER_REMOVED_DATABASE_OPERATIONAL", flush=True)

    with factory.begin() as db:
        row = db.scalar(select(PublishingDestination).where(PublishingDestination.id == did).with_for_update())
        if row.status == "retry_wait":
            row.next_retry_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        elif row.status == "claimed":
            row.claimed_at = datetime.now(timezone.utc) - timedelta(seconds=2)
            row.lease_expires_at = row.claimed_at + timedelta(seconds=1)
    recovered = scheduler.claim_next(factory, "recovery-worker")
    print(f"RECOVERY_CLAIM={'yes' if recovered else 'no'}", flush=True)
    if recovered:
        with patch.object(scheduler, "validate_story_asset", return_value=fixture["asset"]), \
             patch.object(scheduler.engines, "validate_facebook_page_target", return_value=fixture["credential"]), \
             patch.object(scheduler.engines, "get_facebook_page_access_token", return_value="synthetic"), \
             patch.object(scheduler.engines, "get_facebook_graph_api_version", return_value="v27.0"), \
             patch.object(scheduler.facebook_story_publishing, "publish_photo_story", side_effect=successful_publish):
            scheduler.execute(factory, recovered)
    with factory() as db:
        row = db.scalar(select(PublishingDestination).where(PublishingDestination.id == did))
        print(f"RECOVERY_STATE status={row.status} story_status={row.story_status} remote={row.story_remote_id} container={row.story_container_id} error={row.error_code} attempts={row.attempt_count} generation={row.claim_generation}", flush=True)
        recovery_state = (row.status, row.story_status, row.story_remote_id, row.story_container_id, row.error_code, row.attempt_count, row.claim_generation)
    print(f"TOTAL_EXTERNAL_PUBLISH_INVOCATIONS={publisher_calls}", flush=True)
    print(f"POST_FAILURE_STATE_TUPLE={failure_state}", flush=True)
    print(f"RECOVERY_STATE_TUPLE={recovery_state}", flush=True)
    engine.dispose()


if __name__ == "__main__":
    main()
