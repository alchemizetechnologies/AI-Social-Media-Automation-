"""Opt-in, read-only Facebook Story reconciliation worker."""
import json, logging, os, threading, random
from datetime import datetime, timedelta, timezone
from sqlalchemy import select
from database import SessionLocal
from models import PublishingDestination as Destination
from facebook_credentials import get_facebook_page_access_token
from facebook_publishing import _graph_request
from story_lifecycle import reconcile_facebook_story_evidence

log = logging.getLogger(__name__)
LEASE = timedelta(minutes=5)
MAX_ATTEMPTS = 8
DEADLINE = timedelta(hours=24)

def _allowlist():
    raw = os.getenv("FACEBOOK_STORY_RECONCILIATION_DESTINATIONS", "").strip()
    return {x.strip() for x in raw.split(",") if x.strip()}

def _ids(d):
    if d.story_container_id and d.story_provider_post_id: return d.story_container_id, d.story_provider_post_id
    try:
        ids = {}
        for item in json.loads(d.story_error_detail or "{}").get("response_metadata", []):
            if isinstance(item, dict): ids.update(item.get("identifiers") or {})
        return ids.get("video_id"), ids.get("post_id")
    except (TypeError, ValueError): return None, None

def reconcile_one(destination_id):
    with SessionLocal.begin() as db:
        d = db.scalar(select(Destination).where(Destination.id == destination_id).with_for_update(skip_locked=True))
        if not d or destination_id not in _allowlist() or d.platform != "facebook" or d.content_intent != "story" or d.story_status != "reconciliation_required": return False
        now = datetime.now(timezone.utc)
        if d.reconciliation_attempt_count >= MAX_ATTEMPTS or (d.reconciliation_deadline_at and d.reconciliation_deadline_at <= now): return False
        if d.reconciliation_next_check_at and d.reconciliation_next_check_at > now: return False
        if d.lease_owner and d.lease_expires_at and d.lease_expires_at > now: return False
        d.status = "claimed"; d.claimed_at = now; d.lease_owner = "facebook-story-reconciliation"; d.lease_expires_at = now + LEASE; d.claim_generation += 1; d.reconciliation_lease_generation += 1; d.reconciliation_attempt_count += 1
        d.reconciliation_deadline_at = d.reconciliation_deadline_at or now + DEADLINE
        owner, page = d.owner_user_id, d.facebook_page_id; video, post = _ids(d)
    if not video or not post: return False
    with SessionLocal() as db: token = get_facebook_page_access_token(db, owner, page)
    if not token: return False
    version = os.getenv("FACEBOOK_GRAPH_API_VERSION", "v27.0")
    status = _graph_request("GET", "/" + video, token, version, params={"fields":"id,status"}, operation="story_reconcile_status")
    rows = _graph_request("GET", "/" + page + "/stories", token, version, params={"fields":"post_id,status,media_id,url,created_time"}, operation="story_reconcile_read").get("data", [])
    hits = [x for x in rows if isinstance(x, dict) and x.get("post_id") == post and x.get("media_id") == video and x.get("status") == "published"]
    if len(hits) != 1 or status.get("status", {}).get("video_status") != "ready" or status.get("status", {}).get("processing_phase", {}).get("status") != "complete":
        with SessionLocal.begin() as db:
            d=db.get(Destination,destination_id); d.status="reconciliation_required"; d.claimed_at=None; d.lease_owner=None; d.lease_expires_at=None; base=float(os.getenv("FACEBOOK_STORY_RECONCILIATION_BACKOFF_BASE_SECONDS", "30")); d.reconciliation_next_check_at=datetime.now(timezone.utc)+timedelta(seconds=min(3600,base*(2**max(0,d.reconciliation_attempt_count-1)))+random.uniform(0,15))
        return False
    with SessionLocal.begin() as db:
        d=db.get(Destination,destination_id); d.status="reconciliation_required"; d.claimed_at=None; d.lease_owner=None; d.lease_expires_at=None
    with SessionLocal.begin() as db: return bool(reconcile_facebook_story_evidence(db, destination_id, owner, hits[0]))

def run(stop):
    interval = max(0.01, float(os.getenv("FACEBOOK_STORY_RECONCILIATION_INTERVAL_SECONDS", "15")))
    while not stop.is_set():
        if os.getenv("FACEBOOK_STORY_RECONCILIATION_ENABLED", "0").lower() in {"1", "true", "yes"}:
            allow=_allowlist()
            if not allow: stop.wait(interval); continue
            with SessionLocal() as db: ids = list(db.scalars(select(Destination.id).where(Destination.id.in_(allow), Destination.platform == "facebook", Destination.content_intent == "story", Destination.story_status == "reconciliation_required").limit(10)))
            for item in ids:
                try: reconcile_one(item)
                except Exception: log.exception("Facebook Story reconciliation failed safely")
        stop.wait(interval)

def start():
    stop = threading.Event(); thread = threading.Thread(target=run, args=(stop,), name="facebook-story-reconciliation", daemon=True); thread.start(); return stop, thread
