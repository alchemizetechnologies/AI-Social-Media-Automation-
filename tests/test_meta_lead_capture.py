import hashlib, hmac, json, os
from unittest.mock import patch
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from models import Base, User, FacebookPageCredential, Lead, LeadStatusHistory, MetaLeadWebhookEvent
from meta_lead_capture import accept_payload, process_event, process_pending_events
from meta_lead_capture import verify_signature, _fields

def test_valid_and_invalid_signature(monkeypatch):
    monkeypatch.setenv("FACEBOOK_APP_SECRET", "secret")
    body=b'{"object":"page"}'
    sig="sha256="+hmac.new(b"secret",body,hashlib.sha256).hexdigest()
    assert verify_signature(body,sig)
    assert not verify_signature(body,"sha256=bad")

def test_meta_fields_and_missing_metadata_are_not_fabricated():
    name,email,phone=_fields({"field_data":[{"name":"full_name","values":["Ada"]},{"name":"email","values":["ada@example.com"]}]})
    assert (name,email,phone)==("Ada","ada@example.com",None)

def _db():
    e=create_engine("sqlite:///:memory:")
    Base.metadata.create_all(e, tables=[User.__table__,FacebookPageCredential.__table__,Lead.__table__,LeadStatusHistory.__table__,MetaLeadWebhookEvent.__table__])
    return sessionmaker(bind=e)()

def _payload(lead_id="lead-1", page="page-1", platform="facebook"):
    return {"object":"page","entry":[{"id":page,"changes":[{"field":"leadgen","value":{"leadgen_id":lead_id,"platform":platform}}]}]}

def test_event_acceptance_and_duplicate_delivery():
    db=_db(); assert accept_payload(db,_payload())==1; assert accept_payload(db,_payload())==0
    assert db.query(MetaLeadWebhookEvent).count()==1

def test_end_to_end_mocked_retrieval_and_metadata():
    db=_db(); db.add(User(id="owner")); db.add(FacebookPageCredential(id="c",internal_user_id="owner",page_id="page-1",encrypted_access_token=b"x")); db.commit(); accept_payload(db,_payload("lead-2"))
    with patch("meta_lead_capture.get_facebook_page_access_token",return_value="token"), patch("meta_lead_capture._graph_lead",return_value={"id":"lead-2","field_data":[{"name":"full_name","values":["Ada"]},{"name":"email","values":["ada@example.com"]}],"form_id":"form","ad_id":"ad","campaign_id":"campaign"}):
        event=str(db.scalar(select(MetaLeadWebhookEvent)).id); assert process_event(db,event)=="processed"
    lead=db.scalar(select(Lead).where(Lead.meta_lead_id=="lead-2")); assert lead.owner_user_id=="owner" and lead.meta_form_id=="form"

def test_same_email_is_not_provider_id_deduplication():
    db=_db(); db.add(User(id="owner")); db.add(FacebookPageCredential(id="c",internal_user_id="owner",page_id="page-1",encrypted_access_token=b"x")); db.commit(); accept_payload(db,_payload("lead-3")); accept_payload(db,_payload("lead-4"))
    response={"field_data":[{"name":"full_name","values":["A"]},{"name":"email","values":["same@example.com"]}]}
    with patch("meta_lead_capture.get_facebook_page_access_token",return_value="token"), patch("meta_lead_capture._graph_lead",return_value=response):
        events=list(db.scalars(select(MetaLeadWebhookEvent))); assert process_event(db,str(events[0].id))=="processed"; assert process_event(db,str(events[1].id))=="retryable"

def test_unknown_page_and_transient_failure_are_bounded():
    db=_db(); accept_payload(db,_payload("lead-5","unknown")); event=str(db.scalar(select(MetaLeadWebhookEvent)).id); assert process_event(db,event)=="retryable"
    for _ in range(4): assert process_event(db,event) in {"retryable","dead_letter"}
    assert db.scalar(select(MetaLeadWebhookEvent)).status=="dead_letter"

def test_processor_disabled_by_default():
    db=_db(); assert process_pending_events(lambda: db)==0
