"""Basic real-PostgreSQL Facebook Story lifecycle; Meta transport is mocked."""
import os
from datetime import datetime, timezone
from unittest.mock import patch
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
import publishing_scheduler as scheduler
from disposable_facebook_story_fixture import create_facebook_story_fixture
from models import Post, PublishingDestination, PublishingGroup


def main():
    engine = create_engine(os.environ["STORY_PG_URL"], connect_args={"connect_timeout": 5})
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory.begin() as db:
        f = create_facebook_story_fixture(db)
        did, owner = f["destination"].id, f["owner_id"]
    print("FIXTURE_PENDING_OK", flush=True)
    with patch.dict(os.environ, {"FACEBOOK_STORY_EXPERIMENTAL_ENABLED": "1", "PUBLIC_MEDIA_BASE_URL": "https://media.example.com"}), \
         patch.object(scheduler, "validate_story_asset", return_value=f["asset"]), \
         patch.object(scheduler.engines, "validate_facebook_page_target", return_value=f["credential"]), \
         patch.object(scheduler.engines, "get_facebook_page_access_token", return_value="synthetic"), \
         patch.object(scheduler.engines, "get_facebook_graph_api_version", return_value="v27.0"), \
         patch.object(scheduler.facebook_story_publishing, "publish_photo_story", return_value={"story_id": "story-authoritative-1", "photo_id": "photo-1", "status": "published"}) as publish:
        claim = scheduler.claim_specific(factory, "basic-facebook-story-worker", did)
        assert claim and claim.generation == 1
        print("CLAIM_LEASE_OK", flush=True)
        scheduler.execute(factory, claim)
        assert publish.call_count == 1
        print("MOCK_META_CALL_COUNT=1", flush=True)
    with factory() as db:
        d = db.scalar(select(PublishingDestination).where(PublishingDestination.id == did))
        g = db.scalar(select(PublishingGroup).where(PublishingGroup.id == d.group_id))
        post = db.scalar(select(Post).where(Post.id == d.post_id, Post.owner_user_id == owner))
        assert d.status == "published" and d.story_status == "published"
        assert d.story_remote_id == "story-authoritative-1" and d.story_container_id == "photo-1"
        assert post.status == "published" and post.facebook_status == "published"
        assert g.completed_at is not None and d.completed_at is not None
        print("INDEPENDENT_PERSISTENCE_OK", flush=True)
        assert scheduler.claim_specific(factory, "second-worker", did) is None
        print("RECLAIM_BLOCKED_OK", flush=True)
    engine.dispose()
    print("FACEBOOK_STORY_BASIC_PG_OK", flush=True)


if __name__ == "__main__":
    main()
