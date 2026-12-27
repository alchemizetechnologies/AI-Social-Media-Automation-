"""Operator-only, database-only Facebook Story reconciliation.

Dry-run is the default. Apply requires --apply, --confirm and the dedicated
operator database URL. No provider lookup or external publishing is performed.
"""
import argparse, json, sys, os
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from models import PublishingDestination
from story_lifecycle import reconcile_facebook_story

def main():
    p=argparse.ArgumentParser(); p.add_argument("--destination-id",required=True); p.add_argument("--owner-user-id",required=True); p.add_argument("--operator-db-url",help=argparse.SUPPRESS); p.add_argument("--apply",action="store_true"); p.add_argument("--confirm",action="store_true")
    a=p.parse_args(); db_url=os.environ.get("STORY_OPERATOR_DATABASE_URL")
    if not db_url: raise SystemExit("STORY_OPERATOR_DATABASE_URL is required")
    engine=create_engine(db_url,connect_args={"connect_timeout":5}); Session=sessionmaker(bind=engine,expire_on_commit=False)
    with Session.begin() as db:
        row=db.scalar(select(PublishingDestination).where(PublishingDestination.id==a.destination_id,PublishingDestination.owner_user_id==a.owner_user_id,PublishingDestination.platform=="facebook",PublishingDestination.content_intent=="story").with_for_update())
        if row is None: raise SystemExit("destination not found or ownership/platform mismatch")
        metadata=row.story_ack_metadata if isinstance(row.story_ack_metadata,dict) else {}; ids=metadata.get("identifiers") if isinstance(metadata.get("identifiers"),dict) else {}; story_id=ids.get("story_id")
        eligible=row.status=="reconciliation_required" and row.story_status=="reconciliation_required" and isinstance(story_id,str) and bool(story_id.strip())
        print(json.dumps({"eligible":eligible,"status":row.status,"story_status":row.story_status,"has_authoritative_story_id":bool(story_id),"provider_post_id_present":bool(row.story_provider_post_id)},separators=(",",":")))
        if not a.apply: return 0
    if not a.confirm:
        print(json.dumps({"applied":False,"reason":"confirmation_required"},separators=(",",":")))
        return 2
    try:
        with Session.begin() as db:
            was_published = db.scalar(select(PublishingDestination.status).where(PublishingDestination.id==a.destination_id)) == "published"
            result = reconcile_facebook_story(db,a.destination_id,a.owner_user_id)
            if result.status != "published" or result.story_status != "published":
                print(json.dumps({"applied":False,"reason":"authoritative_story_evidence_required"},separators=(",",":")))
                return 2
            already = was_published
    except (PermissionError, ValueError) as exc:
        print(json.dumps({"applied":False,"reason":str(exc)[:160]},separators=(",",":")))
        return 2
    print(json.dumps({"applied":not already,"already_reconciled":already,"destination_id":a.destination_id},separators=(",",":")))
    return 0
if __name__=="__main__": sys.exit(main())
