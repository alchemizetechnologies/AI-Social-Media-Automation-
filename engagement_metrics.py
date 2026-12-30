"""Owner-scoped, opt-in Meta engagement metric synchronization."""
import os, urllib.parse, urllib.request, json
from datetime import datetime, timezone, timedelta
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from models import EngagementMetricSnapshot, PublishingDestination, Post
from facebook_credentials import get_facebook_page_access_token

METRICS={"facebook":{"image":{"reactions","comments","shares","reach","impressions"},"feed":{"reactions","comments","shares","reach","impressions"},"video":{"views","reactions","comments","shares","reach","impressions"},"reel":{"views","reactions","comments","shares","reach","impressions"},"story":{"views","reach","impressions"}},"instagram":{"image":{"likes","comments","shares","reach","impressions"},"video":{"views","likes","comments","shares","reach","impressions"},"reel":{"views","likes","comments","shares","reach","impressions"},"story":{"views","reach","impressions"}}}

def normalize_provider_metrics(platform, payload):
    """Normalize only provider-returned fields; omitted fields remain absent."""
    payload=payload or {}; out={}
    if platform=="facebook":
        reactions=payload.get("reactions") or {}; comments=payload.get("comments") or {}; shares=payload.get("shares")
        if isinstance(reactions,dict) and reactions.get("summary",{}).get("total_count") is not None: out["reactions"]=reactions["summary"]["total_count"]
        if isinstance(comments,dict) and comments.get("summary",{}).get("total_count") is not None: out["comments"]=comments["summary"]["total_count"]
        if shares is not None: out["shares"]=shares.get("count") if isinstance(shares,dict) else shares
        if payload.get("post_media_view") is not None: out["views"]=payload["post_media_view"]
        if payload.get("reach") is not None: out["reach"]=payload["reach"]
        if payload.get("impressions") is not None: out["impressions"]=payload["impressions"]
        if payload.get("page_post_engagements") is not None: out["engagements"]=payload["page_post_engagements"]
    else:
        for source,target in (("like_count","likes"),("comments_count","comments"),("shares","shares"),("reach","reach"),("impressions","impressions"),("views","views"),("plays","views")):
            if payload.get(source) is not None: out[target]=payload[source]
    return out

MAX_METRIC_ATTEMPTS=5
def classify_provider_error(exc):
    status=getattr(exc,"status_code",None) or getattr(exc,"code",None)
    text=str(exc).lower()
    if status in {401,403} or any(x in text for x in ("permission","forbidden","invalid token","revoked","expired")): return {"status":"permission_required" if status != 401 and "permission" in text else "expired_credential","retryable":False,"backoff":None}
    if status==429 or "rate limit" in text or "too many" in text: return {"status":"stale","retryable":True,"backoff":60}
    if isinstance(status,int) and status >= 500 or any(x in text for x in ("timeout","temporarily","connection")): return {"status":"stale","retryable":True,"backoff":5}
    return {"status":"failed","retryable":False,"backoff":None}

def bounded_backoff(attempt, retry_after=None):
    if retry_after is not None:
        try:return min(3600, max(1, int(retry_after)))
        except (TypeError,ValueError):pass
    return min(3600, 2 ** max(0, min(attempt, 10)))

def merge_metric_results(db, owner, destination_id, platform, media_type, object_id, values, period_start=None, period_end=None, error=None):
    supported=METRICS.get(platform,{}).get(media_type,set()); captured=datetime.now(timezone.utc)
    classification=classify_provider_error(error) if error else None
    for name in supported:
        result=metric_status(name, values.get(name) if values else None, supported)
        if classification:
            result={"status":classification["status"],"value":None,"reason":str(error)[:512]}
        db.merge(EngagementMetricSnapshot(owner_user_id=owner,destination_id=destination_id,platform=platform,media_type=media_type,provider_object_id=object_id,metric_name=name,value=result["value"],status=result["status"],reason=result["reason"],period_start=period_start,period_end=period_end,captured_at=captured,next_sync_at=captured+timedelta(seconds=bounded_backoff(1)) if classification and classification["retryable"] else None,attempts=1,last_error=result["reason"] if classification else None))
    db.commit(); return classification

def metric_status(name, value, supported):
    if name not in supported:return {"status":"unsupported","value":None,"reason":"Metric is not supported for this content type."}
    if value is None:return {"status":"unavailable","value":None,"reason":"Provider did not return this metric."}
    return {"status":"available","value":value,"reason":None}

def fetch_insights(platform, object_id, token, media_type, transport=None):
    supported=METRICS.get(platform,{}).get(media_type,set()); endpoint=f"/{object_id}/insights" if platform=="instagram" else f"/{object_id}/insights"
    if transport:return transport(platform,endpoint,token,sorted(supported))
    version=os.getenv("FACEBOOK_GRAPH_API_VERSION","v27.0"); query=urllib.parse.urlencode({"metric":",".join(sorted(supported)),"access_token":token})
    req=urllib.request.Request(f"https://graph.facebook.com/{version}{endpoint}?{query}")
    with urllib.request.urlopen(req,timeout=10) as response:return json.loads(response.read(256*1024))

def sync_destination(db, owner, destination_id, transport=None):
    row=db.execute(select(PublishingDestination,Post).join(Post,Post.id==PublishingDestination.post_id).where(PublishingDestination.id==destination_id,PublishingDestination.owner_user_id==owner,Post.owner_user_id==owner)).first()
    if not row: return {"status":"unavailable","reason":"Destination not found for owner."}
    d,p=row; platform=d.platform; object_id=p.facebook_post_id if platform=="facebook" else p.instagram_media_id; media_type=getattr(p,"media_type","image")
    if not object_id:return {"status":"unavailable","reason":"Published provider identifier is missing."}
    token=get_facebook_page_access_token(db,owner,d.facebook_page_id) if platform=="facebook" else None
    if platform=="instagram":
        from instagram_credentials import get_instagram_account_access_token
        token=get_instagram_account_access_token(db,owner,d.instagram_account_id)
        if not token:return {"status":"expired_credential","reason":"Instagram credential is unavailable or expired."}
    if not token and platform=="facebook":return {"status":"expired_credential","reason":"Facebook credential is unavailable or expired."}
    try:data=normalize_provider_metrics(platform,fetch_insights(platform,object_id,token,media_type,transport))
    except Exception as exc:return {"status":"failed","reason":str(exc)[:512]}
    for name in METRICS.get(platform,{}).get(media_type,set()):
        result=metric_status(name,data.get(name),METRICS[platform][media_type]); db.merge(EngagementMetricSnapshot(owner_user_id=owner,destination_id=d.id,platform=platform,media_type=media_type,provider_object_id=object_id,metric_name=name,value=result["value"],status=result["status"],reason=result["reason"],captured_at=datetime.now(timezone.utc)))
    db.commit(); return {"status":"available","metrics":data}

def automatic_sync_enabled():return os.getenv("ENGAGEMENT_METRICS_SYNC_ENABLED","0").lower() in {"1","true","yes","on"}

def validate_insights_replacement(expected_owner, actual_owner, expected_account, granted_permissions, readonly_check_passed):
    if expected_owner != actual_owner or not expected_account: return "owner_binding_invalid"
    required="read_insights" if "read_insights" in set(granted_permissions or ()) else "instagram_manage_insights"
    if required not in set(granted_permissions or ()): return "permission_required"
    return "validated" if readonly_check_passed else "read_only_validation_failed"

def run_periodic_sync(session_factory, owner_ids, interval_seconds=3600, stop_event=None, transport=None):
    """Opt-in periodic entry point for a dedicated worker; never started by the API."""
    import time
    stop_event = stop_event or __import__("threading").Event()
    if not automatic_sync_enabled(): return 0
    total=0
    while not stop_event.is_set():
        db=session_factory()
        try:
            destinations=list(db.scalars(select(PublishingDestination).where(PublishingDestination.owner_user_id.in_(owner_ids),PublishingDestination.status=="published")))
        finally: db.close()
        for destination in destinations:
            with session_factory() as item_db:
                result=sync_destination(item_db,str(destination.owner_user_id),str(destination.id),transport)
                if result.get("status")=="available": total+=1
        stop_event.wait(max(1,int(interval_seconds)))
    return total
