"""Owner-scoped operational monitoring. Provider engagement metrics are never inferred."""
from datetime import datetime, timezone
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from models import (Post, PublishingDestination, PublishingGroup,
                    FacebookPageCredential, InstagramAccountCredential,
                    InstagramBusinessConnection, Campaign)

def _iso(value):
    if value is None: return None
    if value.tzinfo is None: value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()

def _metric_unavailable():
    return {"status": "unavailable", "value": None, "reason": "Provider metrics are not available from stored data."}

def accounts(db: Session, owner: str):
    result=[]
    for row in db.scalars(select(FacebookPageCredential).where(FacebookPageCredential.internal_user_id==owner)).all():
        expired = bool(row.token_expires_at and row.token_expires_at <= datetime.now(timezone.utc))
        result.append({"platform":"facebook","account_id":row.page_id,"name":row.page_name,
                       "status":"active" if row.is_active and not expired else ("expired" if expired else "disconnected"),
                       "token_expires_at":_iso(row.token_expires_at),"connection_health":"expired" if expired else ("healthy" if row.is_active else "disconnected")})
    for row in db.scalars(select(InstagramAccountCredential).where(InstagramAccountCredential.internal_user_id==owner)).all():
        expired=bool(row.token_expires_at and row.token_expires_at <= datetime.now(timezone.utc))
        result.append({"platform":"instagram","account_id":row.instagram_user_id,"name":row.instagram_username,
                       "status":"active" if row.is_active and not expired else ("expired" if expired else "disconnected"),
                       "token_expires_at":_iso(row.token_expires_at),"connection_health":"expired" if expired else ("healthy" if row.is_active else "disconnected")})
    return result

def _base_query(db, owner, start, end, platform, account_id, campaign_id):
    q=(select(PublishingDestination, PublishingGroup, Post)
       .join(PublishingGroup, PublishingGroup.id==PublishingDestination.group_id)
       .join(Post, Post.id==PublishingDestination.post_id)
       .where(PublishingDestination.owner_user_id==owner, PublishingGroup.owner_user_id==owner,
              Post.owner_user_id==owner))
    if start: q=q.where(PublishingGroup.scheduled_at>=start)
    if end: q=q.where(PublishingGroup.scheduled_at<=end)
    if platform: q=q.where(PublishingDestination.platform==platform.lower())
    if account_id: q=q.where((PublishingDestination.facebook_page_id==account_id)|(PublishingDestination.instagram_account_id==account_id))
    if campaign_id:
        from models import CampaignPost
        q=q.join(CampaignPost, CampaignPost.publishing_group_id==PublishingGroup.id).where(CampaignPost.campaign_id==campaign_id, CampaignPost.owner_user_id==owner)
    return q

def posts(db, owner, start=None, end=None, platform=None, account_id=None, campaign_id=None, status=None, limit=100, offset=0):
    from models import EngagementMetricSnapshot
    rows=db.execute(_base_query(db,owner,start,end,platform,account_id,campaign_id).order_by(PublishingGroup.scheduled_at.desc()).offset(offset).limit(limit)).all()
    out=[]
    for d,g,p in rows:
        if status and d.status != status: continue
        snapshots=db.scalars(select(EngagementMetricSnapshot).where(EngagementMetricSnapshot.owner_user_id==owner,EngagementMetricSnapshot.destination_id==d.id).order_by(EngagementMetricSnapshot.captured_at.desc())).all()
        metrics={}; seen=set()
        for metric in snapshots:
            if metric.metric_name not in seen: metrics[metric.metric_name]={"status":metric.status,"value":float(metric.value) if metric.value is not None else None,"reason":metric.reason,"captured_at":_iso(metric.captured_at)}; seen.add(metric.metric_name)
        out.append({"destination_id":str(d.id),"publishing_group_id":str(g.id),"post_id":p.id,"platform":d.platform,
                    "account_id":d.facebook_page_id if d.platform=="facebook" else d.instagram_account_id,
                    "campaign_id":None,"media_type":p.media_type,"caption":p.caption,"status":d.status,
                    "scheduled_at":_iso(g.scheduled_at),"published_at":_iso(p.published_at),
                    "error_code":d.error_code,"attempt_count":d.attempt_count,
                    "remote_id":p.facebook_post_id if d.platform=="facebook" else p.instagram_media_id,
                    "content_intent":getattr(d,"content_intent","feed"), "story_media_kind":getattr(d,"story_media_kind",None),
                    "story_status":getattr(d,"story_status",None), "story_expires_at":_iso(getattr(d,"story_expires_at",None)),
                    "retry_status":"eligible" if d.status=="failed" and d.error_code in {"authorization_required","rate_limited","provider_unavailable"} else "not_eligible","metrics":metrics})
    return out

def summary(db, owner, start=None, end=None, platform=None, account_id=None, campaign_id=None):
    rows=posts(db,owner,start,end,platform,account_id,campaign_id,limit=10000)
    by_status={}; by_platform={}
    for row in rows:
        by_status[row["status"]]=by_status.get(row["status"],0)+1
        by_platform.setdefault(row["platform"],{})[row["status"]]=by_platform.setdefault(row["platform"],{}).get(row["status"],0)+1
    by_intent={}
    for row in rows: by_intent[row["content_intent"]]=by_intent.get(row["content_intent"],0)+1
    return {"range":{"start":_iso(start),"end":_iso(end)},"total_destinations":len(rows),"by_status":by_status,"by_platform":by_platform,"by_content_intent":by_intent,
            "accounts":accounts(db,owner),"engagement":{"likes":_metric_unavailable(),"comments":_metric_unavailable(),"shares":_metric_unavailable(),"reach":_metric_unavailable(),"impressions":_metric_unavailable()},
            "data_quality":"operational_only"}
