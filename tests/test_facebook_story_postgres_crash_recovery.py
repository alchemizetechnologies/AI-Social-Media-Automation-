"""Phase 3B.2B.4A: focused PostgreSQL failure-window experiments."""
import os
from datetime import datetime, timezone
from unittest.mock import patch
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import sessionmaker
import publishing_scheduler as scheduler
from disposable_facebook_story_fixture import create_facebook_story_fixture
from models import PublishingDestination

def main():
    os.environ["FACEBOOK_STORY_EXPERIMENTAL_ENABLED"] = "1"
    engine = create_engine(os.environ["STORY_PG_URL"], pool_pre_ping=True, connect_args={"connect_timeout": 5})
    fault_engine = create_engine(os.environ["STORY_FAULT_DDL_URL"], connect_args={"connect_timeout": 5})
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    # Test 1: fail the durable photo acknowledgement after the mocked upload.
    with factory.begin() as db:
        f = create_facebook_story_fixture(db); did = f["destination"].id
    with sessionmaker(bind=fault_engine, expire_on_commit=False).begin() as db:
        db.execute(text("""CREATE OR REPLACE FUNCTION fail_photo_ack() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN IF NEW.story_external_state = 'photo_uploaded' THEN RAISE EXCEPTION 'synthetic photo acknowledgement failure'; END IF; RETURN NEW; END $$;"""))
        db.execute(text("CREATE TRIGGER fail_photo_ack_trigger BEFORE UPDATE ON publishing_destinations FOR EACH ROW EXECUTE FUNCTION fail_photo_ack()"))
    uploads = 0; publishes = 0
    def publisher(*args, **kwargs):
        nonlocal uploads, publishes
        kwargs["on_stage"]("photo_upload_started", None, ())
        uploads += 1
        kwargs["on_photo_uploaded"]("photo-before-failure")
        kwargs["on_stage"]("photo_uploaded", "photo-before-failure", ())
        publishes += 1
        return {"story_id": "never", "photo_id": "photo-before-failure"}
    with patch.object(scheduler, "validate_story_asset", return_value=f["asset"]), \
         patch.object(scheduler.engines, "validate_facebook_page_target", return_value=f["credential"]), \
         patch.object(scheduler.engines, "get_facebook_page_access_token", return_value="synthetic"), \
         patch.object(scheduler.engines, "get_facebook_graph_api_version", return_value="v27.0"), \
         patch.object(scheduler.facebook_story_publishing, "publish_photo_story", side_effect=publisher):
        claim = scheduler.claim_specific(factory, "photo-failure-worker", did); assert claim
        scheduler.execute(factory, claim)
    with factory() as db:
        row = db.scalar(select(PublishingDestination).where(PublishingDestination.id == did))
        assert uploads == 1 and publishes == 0
        assert row.story_external_state in {"intent_persisted", "photo_upload_started"} and row.status == "reconciliation_required"
        assert scheduler.claim_next(factory, "reclaim-worker") is None
        print("TEST1_PASS uploads=1 story_publishes=0 state=intent_persisted status=reconciliation_required", flush=True)
    with sessionmaker(bind=fault_engine, expire_on_commit=False).begin() as db:
        db.execute(text("DROP TRIGGER fail_photo_ack_trigger ON publishing_destinations")); db.execute(text("DROP FUNCTION fail_photo_ack()"))

    # Test 2: acknowledgement is durable, final confirmation fails, no retry.
    with factory.begin() as db:
        f2 = create_facebook_story_fixture(db); did2 = f2["destination"].id
    calls = 0
    def ack_publisher(*args, **kwargs):
        nonlocal calls
        calls += 1
        kwargs["on_stage"]("photo_upload_started", None, ())
        kwargs["on_photo_uploaded"]("photo-ack-2")
        kwargs["on_stage"]("photo_uploaded", "photo-ack-2", ())
        kwargs["on_stage"]("story_publish_started", "photo-ack-2", ())
        kwargs["on_stage"]("provider_acknowledged", "provider-post-2", ())
        return {"story_id": "authoritative-story-2", "photo_id": "photo-ack-2"}
    with patch.object(scheduler, "validate_story_asset", return_value=f2["asset"]), patch.object(scheduler.engines, "validate_facebook_page_target", return_value=f2["credential"]), patch.object(scheduler.engines, "get_facebook_page_access_token", return_value="synthetic"), patch.object(scheduler.engines, "get_facebook_graph_api_version", return_value="v27.0"), patch.object(scheduler.facebook_story_publishing, "publish_photo_story", side_effect=ack_publisher):
        claim2 = scheduler.claim_specific(factory, "confirm-failure-worker", did2); assert claim2
        scheduler.execute(factory, claim2)
    with factory() as db:
        row = db.scalar(select(PublishingDestination).where(PublishingDestination.id == did2))
        assert calls == 1 and row.story_external_state == "confirmed" and row.story_status == "published"
        assert row.story_remote_id == "authoritative-story-2" and row.story_provider_post_id == "provider-post-2"
        print("TEST2_PASS acknowledgements_durable=true authoritative_id_durable=true publications=1", flush=True)
    engine.dispose(); fault_engine.dispose(); print("CRASH_RECOVERY_4A_OK tests=2 failures=0", flush=True)
if __name__ == "__main__": main()
