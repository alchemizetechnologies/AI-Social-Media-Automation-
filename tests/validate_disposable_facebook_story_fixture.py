"""Validate the Facebook Story fixture against real PostgreSQL and claim logic."""
import os
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
import publishing_scheduler as scheduler
from disposable_facebook_story_fixture import create_facebook_story_fixture
from models import PublishingDestination

engine = create_engine(os.environ["STORY_PG_URL"], connect_args={"connect_timeout": 5})
SessionFactory = sessionmaker(bind=engine, expire_on_commit=False)
with Session(engine) as db:
    fixture = create_facebook_story_fixture(db)
    db.commit()
    did = fixture["destination"].id
print("FIXTURE_COMMITTED", flush=True)
with Session(engine) as db:
    row = db.scalar(select(PublishingDestination).where(PublishingDestination.id == did))
    assert row and row.platform == "facebook" and row.content_intent == "story"
    assert row.status == "pending" and row.story_media_kind == "image"
print("INDEPENDENT_READ_OK", flush=True)
os.environ["FACEBOOK_STORY_EXPERIMENTAL_ENABLED"] = "1"
claim = scheduler.claim_specific(SessionFactory, "fixture-validation-worker", did)
assert claim is not None
print(f"SCHEDULER_CLAIM_OK generation={claim.generation}", flush=True)
with Session(engine) as db:
    row = db.scalar(select(PublishingDestination).where(PublishingDestination.id == did))
    assert row.status == "claimed" and row.claim_generation == claim.generation
print("CLAIM_STATE_OK", flush=True)
