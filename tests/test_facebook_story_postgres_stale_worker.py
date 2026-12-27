import os
from datetime import datetime, timezone, timedelta
from unittest.mock import patch
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
import publishing_scheduler as scheduler
from disposable_facebook_story_fixture import create_facebook_story_fixture
from models import PublishingDestination

def main():
    os.environ["FACEBOOK_STORY_EXPERIMENTAL_ENABLED"]="1"
    engine=create_engine(os.environ["STORY_PG_URL"],pool_pre_ping=True,connect_args={"connect_timeout":5}); factory=sessionmaker(bind=engine,expire_on_commit=False)
    with factory.begin() as db: f=create_facebook_story_fixture(db); did=f["destination"].id
    c1=scheduler.claim_specific(factory,"worker-1",did); assert c1 and c1.generation==1
    with factory.begin() as db:
        row=db.scalar(select(PublishingDestination).where(PublishingDestination.id==did).with_for_update()); now=datetime.now(timezone.utc); row.claimed_at=now-timedelta(minutes=2);row.lease_expires_at=now-timedelta(minutes=1)
    c2=scheduler.claim_next(factory,"worker-2"); assert c2 and c2.generation==2
    calls=0
    with patch.object(scheduler.facebook_story_publishing,"publish_photo_story",side_effect=lambda *a,**k: None) as pub:
        scheduler.execute(factory,c1); calls=pub.call_count
    with factory() as db:
        row=db.scalar(select(PublishingDestination).where(PublishingDestination.id==did)); assert calls==0 and row.claim_generation==2 and row.lease_owner=="worker-2" and row.story_external_state is None
    print("SCENARIO1_PASS generation=1->2 stale_external_calls=0",flush=True)

    with factory.begin() as db: f2=create_facebook_story_fixture(db); did2=f2["destination"].id
    old=scheduler.claim_specific(factory,"worker-old",did2); assert old and old.generation==1
    with factory() as db: scheduler._persist_facebook_story_intent(db,old)
    with factory.begin() as db:
        row=db.scalar(select(PublishingDestination).where(PublishingDestination.id==did2).with_for_update()); now=datetime.now(timezone.utc); row.claimed_at=now-timedelta(minutes=2);row.lease_expires_at=now-timedelta(minutes=1)
    assert scheduler.claim_next(factory,"recovery-worker") is None
    with factory() as db:
        row=db.scalar(select(PublishingDestination).where(PublishingDestination.id==did2)); assert row.status=="reconciliation_required" and row.story_external_state=="intent_persisted" and row.lease_owner is None; before=(row.claim_generation,row.story_external_state,row.story_provider_post_id,row.story_remote_id)
    calls=0
    with patch.object(scheduler.facebook_story_publishing,"publish_photo_story") as pub:
        scheduler.execute(factory,old); calls=pub.call_count
    with factory() as db:
        row=db.scalar(select(PublishingDestination).where(PublishingDestination.id==did2)); after=(row.claim_generation,row.story_external_state,row.story_provider_post_id,row.story_remote_id); assert calls==0 and after==before
    print(f"SCENARIO2_PASS stale_rejected=true external_calls={calls} durable={after}",flush=True)
    engine.dispose(); print("STALE_WORKER_FENCING_OK passed=2 failed=0 skipped=0",flush=True)
if __name__=="__main__": main()
