"""Real PostgreSQL concurrency validation for Meta Lead ingestion.

Requires an explicitly disposable META_LEAD_TEST_DATABASE_URL. No production URL is
accepted by the test; the database name must be meta_lead_validation_20261229.
"""
import os, threading, uuid
from datetime import datetime, timezone
from unittest.mock import patch
import pytest
from sqlalchemy import create_engine, select, delete, func
from sqlalchemy.orm import sessionmaker
from models import User, FacebookPageCredential, Lead, LeadStatusHistory, MetaLeadWebhookEvent
from meta_lead_capture import accept_payload, process_event

URL=os.getenv("META_LEAD_TEST_DATABASE_URL")
pytestmark=pytest.mark.skipif(not URL, reason="isolated PostgreSQL URL required")

def payload(lead,page):
    return {"object":"page","entry":[{"id":page,"changes":[{"field":"leadgen","value":{"leadgen_id":lead,"platform":"instagram"}}]}]}

def test_postgres_concurrent_acceptance_and_processing():
    engine=create_engine(URL, pool_size=5, max_overflow=0, pool_pre_ping=True)
    Session=sessionmaker(bind=engine, expire_on_commit=False)
    suffix=uuid.uuid4().hex[:20]; owner=f"pg-owner-{suffix}"; page=f"pg-page-{suffix}"; lead_id=f"pg-lead-{suffix}"
    seed=Session(); seed.add(User(id=owner)); seed.flush(); seed.add(FacebookPageCredential(id=str(uuid.uuid4()),internal_user_id=owner,page_id=page,encrypted_access_token=b"fixture")); seed.commit(); seed.close()
    barrier=threading.Barrier(2); results=[]; errors=[]
    def accept():
        s=Session()
        try:
            barrier.wait(timeout=10); results.append(accept_payload(s,payload(lead_id,page))); results.append(s.scalar(select(MetaLeadWebhookEvent).where(MetaLeadWebhookEvent.meta_lead_id==lead_id)) is not None)
        except Exception as exc: errors.append(exc)
        finally: s.close()
    threads=[threading.Thread(target=accept),threading.Thread(target=accept)]
    [t.start() for t in threads]; [t.join(15) for t in threads]
    check=Session(); assert not errors; assert check.scalar(select(func.count()).select_from(MetaLeadWebhookEvent).where(MetaLeadWebhookEvent.meta_lead_id==lead_id))==1; check.close()
    event_id=str(Session().scalar(select(MetaLeadWebhookEvent).where(MetaLeadWebhookEvent.meta_lead_id==lead_id)).id)
    graph_started=threading.Event(); graph_release=threading.Event(); processor_results=[]; processor_errors=[]
    def graph(*args,**kwargs):
        graph_started.set(); graph_release.wait(10); return {"id":lead_id,"field_data":[{"name":"full_name","values":["Concurrent Lead"]},{"name":"email","values":[f"{suffix}@example.com"]}]}
    def process():
        s=Session()
        try: processor_results.append(process_event(s,event_id))
        except Exception as exc: processor_errors.append(exc)
        finally: s.close()
    with patch("meta_lead_capture.get_facebook_page_access_token",return_value="token"), patch("meta_lead_capture._graph_lead",side_effect=graph):
        t1=threading.Thread(target=process); t2=threading.Thread(target=process); t1.start(); assert graph_started.wait(10); t2.start(); graph_release.set(); t1.join(15); t2.join(15)
    assert not processor_errors; assert processor_results.count("processed")==1; assert len(processor_results)==2
    final=Session(); assert final.scalar(select(func.count()).select_from(Lead).where(Lead.meta_lead_id==lead_id))==1
    assert final.scalar(select(MetaLeadWebhookEvent).where(MetaLeadWebhookEvent.id==event_id)).status=="processed"
    final.close(); cleanup=Session(); cleanup.execute(delete(LeadStatusHistory).where(LeadStatusHistory.owner_user_id==owner)); cleanup.execute(delete(Lead).where(Lead.owner_user_id==owner)); cleanup.execute(delete(MetaLeadWebhookEvent).where(MetaLeadWebhookEvent.meta_lead_id==lead_id)); cleanup.execute(delete(FacebookPageCredential).where(FacebookPageCredential.internal_user_id==owner)); cleanup.execute(delete(User).where(User.id==owner)); cleanup.commit(); cleanup.close(); engine.dispose()
