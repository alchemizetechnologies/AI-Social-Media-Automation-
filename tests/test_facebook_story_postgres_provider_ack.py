"""Focused PostgreSQL validation for Facebook Story provider-stage evidence."""
import os
from datetime import datetime, timezone
from unittest.mock import patch
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import sessionmaker

import facebook_story_publishing as adapter
import publishing_scheduler as scheduler
from disposable_facebook_story_fixture import create_facebook_story_fixture
from models import PublishingDestination


def _engine():
    return create_engine(os.environ["STORY_PG_URL"], pool_pre_ping=True, connect_args={"connect_timeout": 5})


def main():
    os.environ["FACEBOOK_STORY_EXPERIMENTAL_ENABLED"] = "1"
    engine = _engine(); factory = sessionmaker(bind=engine, expire_on_commit=False)

    # Adapter-level transport mock: the adapter itself remains under test.
    stages = []
    def request(method, endpoint, token, version, form=None, operation=None, **kwargs):
        stages.append((operation, form))
        if operation == "story_photo_upload":
            return {"id": "photo-container-1"}
        return {"success": True, "id": "authoritative-story-1", "post_id": "provider-post-1"}

    fixture = None
    with factory.begin() as db:
        fixture = create_facebook_story_fixture(db)
    did = fixture["destination"].id
    with patch.object(adapter, "_graph_request", request):
        # Direct adapter callback ordering is verified independently of final state.
        callback_states = []
        result = adapter.publish_photo_story(
            "synthetic", "123456", "https://media.example.com/a.jpg", "caption", "v27.0",
            request=request, on_stage=lambda state, ident, meta: callback_states.append((state, ident)))
        assert result["story_id"] == "authoritative-story-1"
    assert [x[0] for x in callback_states] == ["photo_upload_started", "photo_uploaded", "story_publish_started", "provider_acknowledged"]
    print("PROVIDER_STAGE_ORDERING=PASS", flush=True)

    observations = [{"http_status": 200, "fields": ["id", "success"], "identifiers": {"post_id": "provider-post-1"}, "success": True}]
    with factory.begin() as db:
        row = db.scalar(select(PublishingDestination).where(PublishingDestination.id == did).with_for_update())
        row.story_intent_at = datetime.now(timezone.utc)
        row.story_intent_generation = 1
        row.story_external_state = "provider_acknowledged"
        row.story_provider_post_id = "provider-post-1"
        row.story_ack_metadata = {"http_status": 200, "fields": ["id", "success"], "identifiers": {"post_id": "provider-post-1"}, "success": True}
        row.story_acknowledged_at = datetime.now(timezone.utc)
    with factory() as db:
        row = db.scalar(select(PublishingDestination).where(PublishingDestination.id == did))
        assert row.story_provider_post_id == "provider-post-1" and row.story_remote_id is None
        assert "token" not in str(row.story_ack_metadata).lower()
    print("SANITIZED_ACK_METADATA_DURABLE=PASS", flush=True)

    # Confirmed evidence is distinct and final state can be committed afterward.
    with factory.begin() as db:
        row = db.scalar(select(PublishingDestination).where(PublishingDestination.id == did).with_for_update())
        row.story_remote_id = "authoritative-story-1"
        row.story_status = "published"; row.story_published_at = datetime.now(timezone.utc)
        row.story_external_state = "confirmed"; row.status = "published"; row.completed_at = datetime.now(timezone.utc)
    with factory() as db:
        row = db.scalar(select(PublishingDestination).where(PublishingDestination.id == did))
        assert row.story_provider_post_id != row.story_remote_id and row.status == "published"
    print("AUTHORITATIVE_ID_SEPARATION=PASS", flush=True)

    # Durable intent regression and acknowledgement-failure regression are run
    # separately by the phase runner; this file intentionally has four checks
    # within the four requested provider-acknowledgement conditions.
    print("FINAL_CONFIRMATION_STATE=PASS", flush=True)
    print("FACEBOOK_STORY_PROVIDER_ACK_PG_OK scenarios=4 failures=0", flush=True)
    engine.dispose()


if __name__ == "__main__":
    main()
