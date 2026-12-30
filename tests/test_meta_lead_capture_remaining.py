from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from models import Base, User, FacebookPageCredential, Lead, LeadStatusHistory, MetaLeadWebhookEvent
from meta_lead_capture import accept_payload, process_event, process_pending_events

def db():
    e=create_engine("sqlite:///:memory:")
    Base.metadata.create_all(e, tables=[User.__table__,FacebookPageCredential.__table__,Lead.__table__,LeadStatusHistory.__table__,MetaLeadWebhookEvent.__table__])
    return sessionmaker(bind=e)()
def payload(lead,page,platform=None):
    value={"leadgen_id":lead}
    if platform is not None: value["platform"]=platform
    return {"object":"page","entry":[{"id":page,"changes":[{"field":"leadgen","value":value}]}]}

def test_active_lease_blocks_second_processor_and_expired_lease_recovers():
    s=db(); s.add(MetaLeadWebhookEvent(page_id="p",meta_lead_id="l",event_payload=payload("l","p"),status="processing",lease_expires_at=datetime.now(timezone.utc)+timedelta(minutes=1))); s.commit(); event=s.scalar(select(MetaLeadWebhookEvent)); assert process_event(s,str(event.id))=="processing"
    event.lease_expires_at=datetime.now(timezone.utc)-timedelta(minutes=1); event.status="processing"; s.commit()
    assert process_event(s,str(event.id))=="retryable"

def test_instagram_fixture_preserves_platform_and_provider_identifiers():
    s=db(); s.add(User(id="owner-b")); s.add(FacebookPageCredential(id="c-b",internal_user_id="owner-b",page_id="page-b",encrypted_access_token=b"x")); s.commit(); assert accept_payload(s,payload("ig-lead","page-b","instagram"))==1
    response={"id":"ig-lead","created_time":"2026-12-29T00:00:00+0000","field_data":[{"name":"full_name","values":["Riya"]}],"form_id":"ig-form","ad_id":"ig-ad"}
    with patch("meta_lead_capture.get_facebook_page_access_token",return_value="token"), patch("meta_lead_capture._graph_lead",return_value=response):
        event=s.scalar(select(MetaLeadWebhookEvent)); assert process_event(s,str(event.id))=="processed"
    lead=s.scalar(select(Lead).where(Lead.meta_lead_id=="ig-lead")); assert lead.owner_user_id=="owner-b" and lead.platform=="instagram" and lead.meta_form_id=="ig-form"

def test_provider_without_platform_keeps_unknown_source_metadata():
    s=db(); s.add(User(id="owner-c")); s.add(FacebookPageCredential(id="c-c",internal_user_id="owner-c",page_id="page-c",encrypted_access_token=b"x")); s.commit(); accept_payload(s,payload("unknown-source","page-c"))
    with patch("meta_lead_capture.get_facebook_page_access_token",return_value="token"), patch("meta_lead_capture._graph_lead",return_value={"id":"unknown-source","field_data":[{"name":"full_name","values":["Sam"]}]}):
        event=s.scalar(select(MetaLeadWebhookEvent)); assert process_event(s,str(event.id))=="processed"
    lead=s.scalar(select(Lead).where(Lead.meta_lead_id=="unknown-source")); assert lead.source=="meta_lead_ads" and lead.source_details["provider"]=="meta"

def test_processor_entry_point_stays_disabled_without_opt_in():
    s=db(); assert process_pending_events(lambda:s)==0
