"""Secure, opt-in Meta Lead Ads ingestion primitives.

This module does not start a worker. Operators must call process_pending_events from
an explicitly approved job process after migration 038 is applied.
"""
import hashlib, hmac, json, os, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone
from uuid import uuid4
from sqlalchemy import select, func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from models import FacebookPageCredential, Lead, LeadStatusHistory, MetaLeadWebhookEvent
from facebook_credentials import get_facebook_page_access_token

MAX_ATTEMPTS = 5
LEASE_SECONDS = 120

def verify_signature(raw: bytes, header: str | None) -> bool:
    secret = os.getenv("FACEBOOK_APP_SECRET", "").strip()
    if not secret or not header or not header.startswith("sha256="):
        return False
    actual = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return hmac.compare_digest(actual, header[7:])

def _page_owner(db: Session, page_id: str):
    rows = list(db.scalars(select(FacebookPageCredential).where(FacebookPageCredential.page_id == page_id, FacebookPageCredential.is_active.is_(True))))
    if len(rows) != 1:
        raise ValueError("Facebook Page ownership is unknown or ambiguous.")
    return rows[0]

def accept_payload(db: Session, payload: dict) -> int:
    accepted = 0
    for entry in payload.get("entry", []):
        page_id = str(entry.get("id", "")).strip()
        if not page_id: continue
        for change in entry.get("changes", []):
            if change.get("field") != "leadgen": continue
            value = change.get("value") or {}; lead_id = str(value.get("leadgen_id") or value.get("lead_id") or "").strip()
            if not lead_id: continue
            if db.scalar(select(MetaLeadWebhookEvent.id).where(MetaLeadWebhookEvent.page_id == page_id, MetaLeadWebhookEvent.meta_lead_id == lead_id)):
                continue
            event = MetaLeadWebhookEvent(page_id=page_id, meta_lead_id=lead_id, event_payload={"entry":[{"id":page_id,"changes":[{"field":"leadgen","value":value}]}]})
            db.add(event)
            try:
                with db.begin_nested(): db.flush()
                accepted += 1
            except IntegrityError:
                pass
    db.commit(); return accepted

def _graph_lead(lead_id: str, token: str) -> dict:
    version = os.getenv("FACEBOOK_GRAPH_API_VERSION", "v27.0")
    query = urllib.parse.urlencode({"fields":"id,created_time,field_data,ad_id,form_id,campaign_id", "access_token":token})
    req = urllib.request.Request(f"https://graph.facebook.com/{version}/{urllib.parse.quote(lead_id, safe='') }?{query}")
    with urllib.request.urlopen(req, timeout=10) as response:
        if response.status != 200: raise RuntimeError("Meta lead retrieval returned a non-success response.")
        return json.loads(response.read(512 * 1024))

def _fields(data):
    values = {str(x.get("name")): x.get("values", [None])[0] for x in data.get("field_data", []) if x.get("name")}
    name = values.get("full_name") or values.get("name") or values.get("first_name") or "Meta Lead"
    return name[:255], values.get("email"), values.get("phone_number") or values.get("phone")

def process_event(db: Session, event_id: str, worker_id: str = "meta-lead-worker") -> str:
    event = db.scalar(select(MetaLeadWebhookEvent).where(MetaLeadWebhookEvent.id == event_id).with_for_update())
    if not event: return "not_found"
    if event.status == "processed": return "already_processed"
    lease_expires = event.lease_expires_at
    if lease_expires is not None and lease_expires.tzinfo is None:
        lease_expires = lease_expires.replace(tzinfo=timezone.utc)
    if event.status == "processing" and lease_expires and lease_expires > datetime.now(timezone.utc):
        return "processing"
    event.status="processing"; event.attempts += 1; event.lease_owner=worker_id; event.lease_expires_at=datetime.now(timezone.utc)+timedelta(seconds=LEASE_SECONDS); db.flush()
    try:
        cred = _page_owner(db, event.page_id); token = get_facebook_page_access_token(db, cred.internal_user_id, event.page_id)
        if not token: raise ValueError("Facebook Page credential is unavailable.")
        data = _graph_lead(event.meta_lead_id, token); name,email,phone = _fields(data)
        existing = db.scalar(select(Lead).where(Lead.meta_lead_id == event.meta_lead_id))
        if not existing:
            platform = str((event.event_payload.get("entry", [{}])[0].get("changes", [{}])[0].get("value", {}) or {}).get("platform") or "facebook")[:32]
            db.add(Lead(owner_user_id=cred.internal_user_id, name=name, email=email, phone=phone, source="meta_lead_ads", platform=platform, meta_lead_id=event.meta_lead_id, meta_page_id=event.page_id, meta_form_id=str(data.get("form_id")) if data.get("form_id") else None, meta_ad_id=str(data.get("ad_id")) if data.get("ad_id") else None, meta_campaign_id=str(data.get("campaign_id")) if data.get("campaign_id") else None, source_details={"provider":"meta","created_time":data.get("created_time")}))
            db.flush()
            db.add(LeadStatusHistory(lead_id=db.scalar(select(Lead).where(Lead.meta_lead_id == event.meta_lead_id)).id, owner_user_id=cred.internal_user_id, new_status="new"))
        event.status="processed"; event.processed_at=datetime.now(timezone.utc); event.lease_owner=None; event.lease_expires_at=None; event.last_error=None; db.commit(); return "processed"
    except Exception as exc:
        db.rollback()
        event = db.scalar(select(MetaLeadWebhookEvent).where(MetaLeadWebhookEvent.id == event_id))
        if event is None: return "retryable"
        event.attempts += 1
        event.status = "dead_letter" if event.attempts >= MAX_ATTEMPTS else "retryable"
        event.last_error = str(exc)[:512]; event.lease_owner=None; event.lease_expires_at=None; db.commit(); return event.status

def process_pending_events(session_factory, worker_id: str = "meta-lead-worker", limit: int = 25) -> int:
    """Explicit opt-in batch entry point; no startup hook invokes it."""
    if os.getenv("META_LEAD_PROCESSOR_ENABLED", "0").strip().lower() not in {"1", "true", "yes", "on"}:
        return 0
    db = session_factory()
    try:
        now = datetime.now(timezone.utc)
        events = list(db.scalars(select(MetaLeadWebhookEvent).where((MetaLeadWebhookEvent.status.in_(["received", "retryable"])) | ((MetaLeadWebhookEvent.status == "processing") & (MetaLeadWebhookEvent.lease_expires_at < now))).order_by(MetaLeadWebhookEvent.received_at).limit(limit)))
        ids = [str(item.id) for item in events]
    finally:
        db.close()
    processed = 0
    for event_id in ids:
        with session_factory() as item_db:
            if process_event(item_db, event_id, worker_id) == "processed": processed += 1
    return processed
