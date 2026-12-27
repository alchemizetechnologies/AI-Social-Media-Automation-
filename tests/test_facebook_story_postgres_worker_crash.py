import json, os, subprocess, sys, tempfile, time
from datetime import datetime, timezone, timedelta
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
import publishing_scheduler as scheduler
from disposable_facebook_story_fixture import create_facebook_story_fixture
from models import PublishingDestination

def main():
    engine=create_engine(os.environ["STORY_PG_URL"],pool_pre_ping=True,connect_args={"connect_timeout":5})
    factory=sessionmaker(bind=engine,expire_on_commit=False)
    with factory.begin() as db: fixture=create_facebook_story_fixture(db); did=fixture["destination"].id
    with tempfile.TemporaryDirectory(prefix="fb-story-crash-") as td:
        log=os.path.join(td,"invocations.jsonl"); marker=os.path.join(td,"published.marker")
        env=os.environ.copy(); env.update({"PYTHONPATH":os.getcwd()+os.pathsep+os.path.join(os.getcwd(),"tests"),"STORY_DESTINATION_ID":did,"STORY_INVOCATION_LOG":log,"STORY_SYNC_MARKER":marker})
        proc=subprocess.Popen([sys.executable,"-u","tests/disposable_facebook_story_crash_worker.py"],env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
        deadline=time.monotonic()+15
        while time.monotonic()<deadline and not os.path.exists(marker): time.sleep(.1)
        if not os.path.exists(marker):
            out,err=proc.communicate(timeout=5); raise RuntimeError(f"marker missing stdout={out[-1000:]} stderr={err[-1000:]}")
        proc.terminate(); proc.wait(timeout=10)
        assert proc.returncode is not None and proc.returncode != 0
        invocations=[json.loads(x) for x in open(log,encoding="utf-8") if x.strip()]
        assert len(invocations)==1
        with factory() as db:
            row=db.scalar(select(PublishingDestination).where(PublishingDestination.id==did))
            before=(row.status,row.story_external_state,row.story_intent_generation,row.lease_owner)
        with factory.begin() as db:
            row=db.scalar(select(PublishingDestination).where(PublishingDestination.id==did).with_for_update())
            expired=datetime.now(timezone.utc)-timedelta(seconds=1); row.claimed_at=expired-timedelta(minutes=1); row.lease_expires_at=expired
        recovered=scheduler.claim_next(factory,"recovery-worker")
        with factory() as db:
            row=db.scalar(select(PublishingDestination).where(PublishingDestination.id==did))
            assert recovered is None and row.status=="reconciliation_required" and row.status!="retry_wait"
            after=(row.status,row.story_external_state,row.story_intent_generation,row.lease_owner)
        print(f"WORKER_TERMINATED=PASS returncode={proc.returncode}",flush=True)
        print(f"INVOCATIONS=1 durable_before={before} durable_after={after} recovery_claim=no",flush=True)
    engine.dispose(); print("WORKER_CRASH_RECOVERY_OK passed=1 failed=0 skipped=0",flush=True)
if __name__=="__main__": main()
