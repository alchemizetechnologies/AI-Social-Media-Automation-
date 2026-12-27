import json, os, subprocess, sys, tempfile, time
from datetime import datetime, timezone, timedelta
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import sessionmaker
import publishing_scheduler as scheduler
from disposable_facebook_story_fixture import create_facebook_story_fixture
from models import PublishingDestination

def main():
    url=os.environ["STORY_PG_URL"]; container=os.environ["DISPOSABLE_PG_CONTAINER"]
    if not container or container.startswith("backend-"): raise RuntimeError("refusing non-disposable container")
    engine=create_engine(url,pool_pre_ping=True,connect_args={"connect_timeout":3}); factory=sessionmaker(bind=engine,expire_on_commit=False)
    with factory.begin() as db: did=create_facebook_story_fixture(db,page_id="123456789012345")["destination"].id
    with tempfile.TemporaryDirectory(prefix="fb-story-outage-") as td:
        ready=os.path.join(td,"publication_response_ready"); release=os.path.join(td,"release_publication_response"); log=os.path.join(td,"events.jsonl")
        env=os.environ.copy(); env.update({"PYTHONPATH":os.getcwd()+os.pathsep+os.path.join(os.getcwd(),"tests"),"STORY_DESTINATION_ID":str(did),"STORY_PUBLICATION_RESPONSE_READY":ready,"STORY_RELEASE_PUBLICATION_RESPONSE":release,"STORY_INVOCATION_LOG":log})
        proc=subprocess.Popen([sys.executable,"-u","tests/disposable_facebook_story_crash_worker.py"],env=env,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True)
        try:
            deadline=time.monotonic()+30
            while time.monotonic()<deadline and not os.path.exists(ready): time.sleep(.1)
            if not os.path.exists(ready): raise RuntimeError("publication_response_ready not created: "+(proc.communicate(timeout=3)[0])[-2000:])
            with factory() as db:
                row=db.scalar(select(PublishingDestination).where(PublishingDestination.id==did)); before=(row.status,row.story_external_state,row.story_intent_generation,row.story_container_id)
                assert row.story_external_state=="story_publish_started", before
            subprocess.run(["docker","stop",container],check=True,capture_output=True,text=True)
            try:
                with engine.connect() as c: c.execute(text("SELECT 1"))
                raise AssertionError("database remained available")
            except AssertionError: raise
            except Exception as exc: print("DATABASE_UNAVAILABLE="+type(exc).__name__,flush=True)
            open(release,"w",encoding="utf-8").write("release\n")
            output=proc.communicate(timeout=30)[0]
            events=[json.loads(x) for x in open(log,encoding="utf-8") if x.strip()]; kinds=[e["event"] for e in events]
            assert kinds.count("photo_upload")==1 and kinds.count("story_publish")==1, kinds
            assert ("commit_failure" in kinds or "acknowledgement_failure" in kinds) and "quarantine_failure" in kinds, (kinds,output[-2000:])
        finally:
            if proc.poll() is None:
                open(release,"w",encoding="utf-8").write("release\n"); proc.wait(timeout=10)
            subprocess.run(["docker","start",container],check=True,capture_output=True,text=True)
        for _ in range(40):
            try:
                with engine.connect() as c: c.execute(text("SELECT 1")); break
            except Exception: time.sleep(.5)
        with factory.begin() as db:
            row=db.scalar(select(PublishingDestination).where(PublishingDestination.id==did).with_for_update()); now=datetime.now(timezone.utc); row.claimed_at=now-timedelta(minutes=2); row.lease_expires_at=now-timedelta(minutes=1)
        assert scheduler.claim_next(factory,"outage-recovery") is None
        with factory() as db:
                row=db.scalar(select(PublishingDestination).where(PublishingDestination.id==did)); final=(row.status,row.story_external_state,row.story_remote_id,row.story_container_id,row.next_retry_at,row.lease_owner)
        print("OUTAGE_CONFIRMED=PASS before="+repr(before)+" final="+repr(final)+" events="+repr(kinds)+" external_photo=1 external_story=1",flush=True)
    engine.dispose(); print("DB_OUTAGE_RECOVERY_OK passed=1 failed=0 skipped=0",flush=True)

if __name__=="__main__": main()
