import os
import traceback, re
from datetime import datetime, timezone
from unittest.mock import patch
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy import event
import facebook_story_publishing as adapter
import publishing_scheduler as scheduler
from disposable_facebook_story_fixture import create_facebook_story_fixture
from models import PublishingDestination

def main():
    os.environ["FACEBOOK_STORY_EXPERIMENTAL_ENABLED"]="1"
    observer=create_engine(os.environ["STORY_PG_URL"],pool_pre_ping=True,connect_args={"connect_timeout":5}); factory=sessionmaker(bind=observer,expire_on_commit=False)
    with factory.begin() as db:
        fixture=create_facebook_story_fixture(db, page_id="123456789012345"); did=fixture["destination"].id
    observations=[]; uploads=0; publishes=0
    def after_commit(session):
        with factory() as independent:
            row=independent.scalar(select(PublishingDestination).where(PublishingDestination.id==did))
            if row is None: return
            state=(row.story_external_state,row.story_intent_generation,row.story_container_id,row.story_provider_post_id,row.story_remote_id,row.story_acknowledged_at is not None,row.story_ack_metadata)
            if row.story_external_state in {"photo_uploaded","provider_acknowledged"}:
                observations.append((row.story_external_state,state)); print(f"OBSERVED_COMMIT stage={row.story_external_state} state={state}",flush=True)
    # execute() receives this test factory, not database.SessionLocal.
    event.listen(factory.class_, "after_commit", after_commit)
    def observe(expected, container=None):
        with factory() as db:
            row=db.scalar(select(PublishingDestination).where(PublishingDestination.id==did))
            state=(row.story_external_state,row.story_intent_generation,row.story_container_id,row.story_provider_post_id,row.story_remote_id,row.story_acknowledged_at is not None)
        assert state[0]==expected
        if container is not None: assert state[2]==container
        observations.append((expected,state))
        print(f"OBSERVED stage={expected} state={state}", flush=True)
    def request(method, endpoint, token, version, form=None, operation=None, response_metadata=None, **kwargs):
        nonlocal uploads,publishes
        if operation=="story_photo_upload":
            print("HTTP_MOCK photo_upload", flush=True)
            observe("photo_upload_started"); uploads+=1
            if response_metadata: response_metadata({"http_status":200,"fields":["id"],"identifiers":{"photo_id":"photo-stage-1"},"success":True})
            return {"id":"photo-stage-1"}
        observe("story_publish_started", "photo-stage-1"); publishes+=1
        print("HTTP_MOCK story_publish", flush=True)
        if response_metadata: response_metadata({"http_status":200,"fields":["id","post_id"],"identifiers":{"story_id":"story-stage-1","post_id":"provider-stage-1"},"success":True})
        return {"success":True,"id":"story-stage-1","post_id":"provider-stage-1"}
    original=adapter.publish_photo_story
    def wrapped(*args,**kwargs):
        try:
            return original(*args,request=request,**kwargs)
        except Exception as exc:
            safe=re.sub(r"(?i)(bearer\s+)\S+",r"\1[REDACTED]",traceback.format_exc())
            print(f"ADAPTER_EXCEPTION class={type(exc).__name__} message={str(exc)[:300]}\n{safe}",flush=True)
            raise
    with patch.object(scheduler,"validate_story_asset",return_value=fixture["asset"]),patch.object(scheduler.engines,"validate_facebook_page_target",return_value=fixture["credential"]),patch.object(scheduler.engines,"get_facebook_page_access_token",return_value="synthetic"),patch.object(scheduler.engines,"get_facebook_graph_api_version",return_value="v27.0"),patch.object(scheduler.facebook_story_publishing,"publish_photo_story",side_effect=wrapped):
        claim=scheduler.claim_specific(factory,"stage-worker",did); assert claim
        scheduler.execute(factory,claim)
    with factory() as db:
        row=db.scalar(select(PublishingDestination).where(PublishingDestination.id==did)); assert row.status=="published" and row.story_external_state=="confirmed" and row.story_remote_id=="story-stage-1" and row.story_provider_post_id is None and row.story_container_id=="photo-stage-1"
    assert uploads==1 and publishes==1
    assert any(x[0]=="photo_uploaded" and x[1][2]=="photo-stage-1" for x in observations)
    assert any(x[0]=="provider_acknowledged" and x[1][6] and x[1][4] is None for x in observations)
    print("BOUNDARIES="+repr(observations),flush=True)
    print("FINAL_STATE=published confirmed story_remote_id=story-stage-1 provider_post_id=null container_id=photo-stage-1",flush=True)
    print("STAGE_DURABILITY_PG_OK passed=1 failed=0 skipped=0 uploads=1 story_publications=1",flush=True)
    observer.dispose()
if __name__=="__main__": main()
