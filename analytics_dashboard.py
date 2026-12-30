"""Read-only owner-scoped dashboard aggregates; unavailable data is explicit."""
from datetime import datetime, timezone
from sqlalchemy import func, inspect, select
from models import (Post, PublishingDestination, PublishingGroup, Campaign,
                    CampaignBudget, AIGenerationJob, FacebookPageCredential,
                    InstagramAccountCredential)

def _iso(v):
    if v is None:return None
    if v.tzinfo is None:v=v.replace(tzinfo=timezone.utc)
    return v.astimezone(timezone.utc).isoformat()
def _unavailable(reason): return {"status":"unavailable","reason":reason}
def _range(q, column, start, end):
    if start:q=q.where(column>=start)
    if end:q=q.where(column<=end)
    return q

def summary(db, owner, start=None, end=None):
    # Destination-level counts are authoritative for publishing operations.
    q=_range(select(PublishingDestination.status,func.count()).where(PublishingDestination.owner_user_id==owner),PublishingDestination.created_at,start,end).group_by(PublishingDestination.status)
    statuses=dict(db.execute(q).all()); total=sum(statuses.values())
    platform=dict(db.execute(_range(select(PublishingDestination.platform,func.count()).where(PublishingDestination.owner_user_id==owner),PublishingDestination.created_at,start,end).group_by(PublishingDestination.platform)).all())
    content=dict(db.execute(_range(select(PublishingDestination.media_type,func.count()).where(PublishingDestination.owner_user_id==owner),PublishingDestination.created_at,start,end).group_by(PublishingDestination.media_type)).all())
    intents=dict(db.execute(_range(select(PublishingDestination.content_intent,func.count()).where(PublishingDestination.owner_user_id==owner),PublishingDestination.created_at,start,end).group_by(PublishingDestination.content_intent)).all())
    expired = db.scalar(_range(select(func.count()).where(PublishingDestination.owner_user_id==owner, PublishingDestination.content_intent=="story", PublishingDestination.story_status=="expired"), PublishingDestination.created_at, start, end)) or 0
    campaign_q=_range(select(Campaign).where(Campaign.owner_user_id==owner,Campaign.deleted_at.is_(None)),Campaign.created_at,start,end)
    campaigns=[{"id":str(c.id),"name":c.name,"status":c.status,"start_date":_iso(c.start_date),"end_date":_iso(c.end_date)} for c in db.scalars(campaign_q).all()]
    budgets=[]
    if inspect(db.get_bind()).has_table("campaign_budgets"):
        for b in db.scalars(select(CampaignBudget).where(CampaignBudget.owner_user_id==owner)).all():
            total_budget=float(b.total_planned_amount); actual=float(b.actual_expenditure)
            budgets.append({"campaign_id":str(b.campaign_id),"currency":b.currency,"planned":total_budget,"actual":actual,"remaining":total_budget-actual,"utilization_percent":round(actual/total_budget*100,2) if total_budget else 0.0})
    ai_q=_range(select(AIGenerationJob.status,func.count()).where(AIGenerationJob.owner_user_id==owner),AIGenerationJob.created_at,start,end).group_by(AIGenerationJob.status)
    ai=dict(db.execute(ai_q).all())
    lead_available=inspect(db.get_bind()).has_table("leads")
    if lead_available:
        from models import Lead
        lead=dict(db.execute(select(Lead.status,func.count()).where(Lead.owner_user_id==owner).group_by(Lead.status)).all())
        leads={"status":"available","total":sum(lead.values()),"by_status":lead,"conversion_rate_percent":round(lead.get("converted",0)/sum(lead.values())*100,2) if sum(lead.values()) else 0.0}
    else: leads=_unavailable("Lead Management migration 025 is not applied.")
    from models import EngagementMetricSnapshot
    metric_rows=db.execute(select(EngagementMetricSnapshot.metric_name,EngagementMetricSnapshot.status,func.sum(EngagementMetricSnapshot.value)).where(EngagementMetricSnapshot.owner_user_id==owner).group_by(EngagementMetricSnapshot.metric_name,EngagementMetricSnapshot.status)).all() if inspect(db.get_bind()).has_table("engagement_metric_snapshots") else []
    metrics={}
    for name,state,value in metric_rows: metrics.setdefault(name,{"status":state,"value":None,"reason":None}); metrics[name]["value"]=float(value) if value is not None else None
    engagement=metrics or _unavailable("No verified provider engagement metrics are stored.")
    return {"range":{"start":_iso(start),"end":_iso(end)},"posts":{"total":total,"published":statuses.get("published",0),"scheduled":statuses.get("pending",0),"pending":statuses.get("pending",0),"failed":statuses.get("failed",0),"by_status":statuses,"by_platform":platform,"by_content_type":content,"by_content_intent":intents,"story_expired":expired},"accounts":{"facebook":db.scalar(select(func.count()).select_from(FacebookPageCredential).where(FacebookPageCredential.internal_user_id==owner)) or 0,"instagram":db.scalar(select(func.count()).select_from(InstagramAccountCredential).where(InstagramAccountCredential.internal_user_id==owner)) or 0},"campaigns":{"items":campaigns,"count":len(campaigns),"budgets":budgets},"leads":leads,"ai_generation":{"by_status":ai,"total":sum(ai.values())},"engagement_metrics":engagement}

def trends(db, owner, start, end, interval="day"):
    if interval not in {"day","week","month"}: raise ValueError("interval must be day, week, or month")
    bucket={"day":"day","week":"week","month":"month"}[interval]
    q=select(func.date_trunc(bucket,PublishingDestination.created_at).label("bucket"),PublishingDestination.status,func.count()).where(PublishingDestination.owner_user_id==owner,PublishingDestination.created_at>=start,PublishingDestination.created_at<=end).group_by("bucket",PublishingDestination.status).order_by("bucket")
    rows=db.execute(q).all(); items={}
    for b,s,n in rows: items.setdefault(_iso(b),{})[s]=n
    return {"start":_iso(start),"end":_iso(end),"interval":interval,"items":[{"period":k,"counts":v} for k,v in items.items()]}
