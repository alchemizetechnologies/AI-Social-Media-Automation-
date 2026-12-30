"""Owner-scoped calendar projection over existing publishing groups."""
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from fastapi import HTTPException
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session
from models import PublishingGroup, PublishingDestination, Post, MediaAsset, CampaignPost, Campaign
from media_storage import public_media_url

def _tz(name: str) -> ZoneInfo:
    try: return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError): raise HTTPException(422, "timezone must be a valid IANA timezone.") from None
def _status(destinations):
    story_states={getattr(d,"story_status",None) for d in destinations if getattr(d,"content_intent",None)=="story"}
    if story_states and story_states <= {"expired"}:
        return "expired"
    states={d.status for d in destinations}
    if len(states)==1: return next(iter(states))
    if "reconciliation_required" in states: return "reconciliation_required"
    if states=={"published","failed"}: return "partial_success"
    return "in_progress"
def _event(group, rows, tz):
    _, post, asset, campaign, cp = rows[0]; dests=[d for d,*_ in rows]
    platforms=[]
    for d in dests:
        platforms.append({"platform":d.platform,"destination_id":str(d.id),"account_id":d.facebook_page_id if d.platform=="facebook" else d.instagram_account_id,"status":d.status,"content_intent":getattr(d,"content_intent","feed"),"story_status":getattr(d,"story_status",None),"story_expires_at":getattr(d,"story_expires_at",None)})
    local=group.scheduled_at.astimezone(tz) if group.scheduled_at.tzinfo else group.scheduled_at.replace(tzinfo=timezone.utc).astimezone(tz)
    actions={"edit": all(d.status=="pending" for d in dests), "reschedule": all(d.status=="pending" for d in dests), "cancel": any(d.status=="pending" for d in dests), "retry": any(d.status=="failed" for d in dests)}
    return {"event_id":str(group.id),"publishing_group_id":str(group.id),"post_ids":[p.id for _,p,*_ in rows],"destination_ids":[str(d.id) for d in dests],"caption":group.caption,"platforms":platforms,"content_type":group.media_type,"content_intent":getattr(group,"content_intent","feed"),"story_media_kind":next((getattr(d,"story_media_kind",None) for d in dests if getattr(d,"content_intent",None)=="story"),None),"media_preview_url":public_media_url(asset.storage_key) if asset else None,"scheduled_at_utc":group.scheduled_at,"scheduled_at":local,"timezone":str(tz),"status":_status(dests),"campaign":({"id":str(campaign.id),"name":campaign.name} if campaign else None),"actions":actions}
def events(db: Session, owner: str, start: datetime, end: datetime, timezone_name: str, platform=None, account_id=None, content_type=None, status=None, campaign_id=None, content_intent=None, enforce_range=True):
    if end <= start: raise HTTPException(422,"end must be after start.")
    if enforce_range and (end-start).days > 93: raise HTTPException(422,"Calendar range cannot exceed 93 days.")
    tz=_tz(timezone_name); start=start.astimezone(timezone.utc); end=end.astimezone(timezone.utc)
    q=select(PublishingGroup, PublishingDestination, Post, MediaAsset, Campaign, CampaignPost).join(PublishingDestination, and_(PublishingDestination.group_id==PublishingGroup.id,PublishingDestination.owner_user_id==owner)).join(Post,and_(Post.id==PublishingDestination.post_id,Post.owner_user_id==owner)).outerjoin(MediaAsset,and_(MediaAsset.id==PublishingGroup.media_asset_id,MediaAsset.owner_user_id==owner)).outerjoin(CampaignPost,and_(CampaignPost.publishing_group_id==PublishingGroup.id,CampaignPost.owner_user_id==owner)).outerjoin(Campaign,and_(Campaign.id==CampaignPost.campaign_id,Campaign.owner_user_id==owner)).where(PublishingGroup.owner_user_id==owner,PublishingGroup.scheduled_at>=start,PublishingGroup.scheduled_at<end)
    if platform: q=q.where(PublishingDestination.platform==platform)
    if account_id: q=q.where(or_(PublishingDestination.facebook_page_id==account_id,PublishingDestination.instagram_account_id==account_id))
    if content_type: q=q.where(PublishingGroup.media_type==content_type)
    if content_intent: q=q.where(PublishingGroup.content_intent==content_intent)
    if campaign_id: q=q.where(Campaign.id==str(campaign_id))
    rows=db.execute(q.order_by(PublishingGroup.scheduled_at,PublishingGroup.id)).all(); grouped={}
    for group,dest,post,asset,campaign,cp in rows: grouped.setdefault(group.id,[]).append((dest,post,asset,campaign,cp))
    result=[_event(next(r[0] for r in rows if r[0].id==gid), items, tz) for gid,items in grouped.items()]
    if status: result=[e for e in result if e["status"]==status]
    return result
def detail(db, owner, group_id, timezone_name):
    for item in events(db,owner,datetime.min.replace(tzinfo=timezone.utc),datetime.max.replace(tzinfo=timezone.utc),timezone_name,enforce_range=False):
        if item["event_id"]==str(group_id): return item
    raise HTTPException(404,"Calendar event not found.")
def summary(db: Session, owner: str, start: datetime, end: datetime, timezone_name: str, **filters):
    items=events(db,owner,start,end,timezone_name,**filters); counts={"pending":0,"published":0,"failed":0,"cancelled":0,"reconciliation_required":0,"in_progress":0,"partial_success":0}
    for item in items: counts[item["status"]]=counts.get(item["status"],0)+1
    return {"start":start,"end":end,"timezone":timezone_name,"total_events":len(items),"counts_by_status":counts}
