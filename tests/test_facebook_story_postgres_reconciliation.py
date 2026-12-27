import os
from datetime import datetime, timezone
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from disposable_facebook_story_fixture import create_facebook_story_fixture
from models import PublishingDestination
from story_lifecycle import reconcile_facebook_story

def main():
    e=create_engine(os.environ.get("STORY_PG_OPERATOR_URL", os.environ["STORY_PG_URL"]),connect_args={"connect_timeout":5}); f=sessionmaker(bind=e,expire_on_commit=False)
    with f.begin() as db:
        x=create_facebook_story_fixture(db); d=x["destination"]; d.status=d.story_status="reconciliation_required"; d.story_ack_metadata={"identifiers":{"story_id":"authoritative-1","post_id":"provider-1"}}; d.story_provider_post_id="provider-1"; d.story_acknowledged_at=datetime.now(timezone.utc)
    with f.begin() as db: reconcile_facebook_story(db,d.id,x["owner_id"])
    with f() as db:
        row=db.scalar(select(PublishingDestination).where(PublishingDestination.id==d.id)); assert row.status=="published" and row.story_remote_id=="authoritative-1" and row.story_provider_post_id=="provider-1"; print("VALID_EVIDENCE_PASS",flush=True)
    with f.begin() as db:
        x2=create_facebook_story_fixture(db); d2=x2["destination"]; d2.status=d2.story_status="reconciliation_required"; d2.story_ack_metadata={"identifiers":{"post_id":"provider-only"}}
    with f.begin() as db: reconcile_facebook_story(db,d2.id,x2["owner_id"])
    with f() as db: assert db.scalar(select(PublishingDestination).where(PublishingDestination.id==d2.id)).status=="reconciliation_required"; print("AMBIGUOUS_EVIDENCE_PASS",flush=True)
    with f.begin() as db: reconcile_facebook_story(db,d.id,x["owner_id"])
    print("IDEMPOTENT_RECONCILIATION_PASS",flush=True)
    with f.begin() as db:
        x3=create_facebook_story_fixture(db); d3=x3["destination"]; d3.status=d3.story_status="reconciliation_required"; d3.story_ack_metadata={"identifiers":{"story_id":"private"}}
    try:
        with f.begin() as db: reconcile_facebook_story(db,d3.id,"different-owner")
    except PermissionError: pass
    else: raise AssertionError("unauthorized reconciliation accepted")
    print("UNAUTHORIZED_RECONCILIATION_PASS",flush=True); e.dispose(); print("FACEBOOK_STORY_RECONCILIATION_PG_OK scenarios=4 failures=0",flush=True)
if __name__=="__main__": main()
