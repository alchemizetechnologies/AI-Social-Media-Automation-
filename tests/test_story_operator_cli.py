import os, subprocess, sys
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from disposable_facebook_story_fixture import create_facebook_story_fixture
from models import PublishingDestination

def main():
    operator=os.environ["STORY_OPERATOR_DATABASE_URL"]; runtime=os.environ["STORY_PG_URL"]
    e=create_engine(operator); S=sessionmaker(bind=e,expire_on_commit=False)
    def fixture(authoritative=True):
        with S.begin() as db:
            f=create_facebook_story_fixture(db); d=f["destination"]; d.status=d.story_status="reconciliation_required"; d.story_provider_post_id="provider-cli"
            d.story_ack_metadata={"identifiers":({"story_id":"authoritative-cli","post_id":"provider-cli"} if authoritative else {"post_id":"provider-cli"})}
            return d.id,f["owner_id"]
    def run(did,owner,url=operator,*flags):
        env=os.environ.copy();env["STORY_OPERATOR_DATABASE_URL"]=url
        return subprocess.run([sys.executable,"scripts/reconcile_facebook_story.py","--destination-id",did,"--owner-user-id",owner,*flags],env=env,capture_output=True,text=True)
    did,owner=fixture()
    with S() as db: before=db.scalar(select(PublishingDestination).where(PublishingDestination.id==did)); snapshot=(before.status,before.story_remote_id,before.story_provider_post_id)
    r=run(did,owner); assert r.returncode==0 and '"eligible":true' in r.stdout; print("DRY_RUN_PASS",flush=True)
    with S() as db: row=db.scalar(select(PublishingDestination).where(PublishingDestination.id==did)); assert (row.status,row.story_remote_id,row.story_provider_post_id)==snapshot
    r=run(did,owner,operator,"--apply","--confirm"); assert r.returncode==0 and '"applied":true' in r.stdout; print("AUTHORIZED_APPLY_PASS",flush=True)
    with S() as db: row=db.scalar(select(PublishingDestination).where(PublishingDestination.id==did)); assert row.status=="published" and row.story_remote_id=="authoritative-cli" and row.story_provider_post_id=="provider-cli"
    did2,owner2=fixture(); r=run(did2,owner2,runtime,"--apply","--confirm"); assert r.returncode!=0; print("UNAUTHORIZED_RUNTIME_PASS",flush=True)
    with S() as db: assert db.scalar(select(PublishingDestination).where(PublishingDestination.id==did2)).status=="reconciliation_required"
    did3,owner3=fixture(False); r=run(did3,owner3,operator,"--apply","--confirm"); assert r.returncode!=0 and '"applied":false' in r.stdout and 'authoritative_story_evidence_required' in r.stdout; print("MISSING_AUTHORITATIVE_EVIDENCE_PASS",flush=True)
    with S() as db: assert db.scalar(select(PublishingDestination).where(PublishingDestination.id==did3)).status=="reconciliation_required"
    r=run(did,owner,operator,"--apply","--confirm"); assert r.returncode==0 and '"already_reconciled":true' in r.stdout; print("REPEATED_APPLY_IDEMPOTENT_PASS",flush=True)
    did4,owner4=fixture(); r=run(did4,owner4,operator,"--apply"); assert r.returncode!=0; print("CONFIRM_REQUIRED_PASS",flush=True)
    did5,owner5=fixture(); r=run(did5,"wrong-owner",operator,"--apply","--confirm"); assert r.returncode!=0; print("MISMATCHED_OWNER_PASS",flush=True)
    with S() as db: row=db.scalar(select(PublishingDestination).where(PublishingDestination.id==did5)); assert row.status=="reconciliation_required" and row.story_remote_id is None
    print("OPERATOR_CLI_PG_OK scenarios=7 failures=0 external_publications=0",flush=True); e.dispose()
if __name__=="__main__": main()
