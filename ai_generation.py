from datetime import datetime, timezone, timedelta
from uuid import UUID
from fastapi import HTTPException
from sqlalchemy import select, func, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session
from models import AIGenerationJob, AIGenerationMedia, AIQuotaReservation
from fal_provider import FalProviderError, FalProvider

IMAGE_MODELS={"fal-ai/flux/schnell","fal-ai/flux/dev","fal-ai/nano-banana-2"}
VIDEO_MODELS={"fal-ai/wan/v2.1/1.3b",
"fal-ai/minimax/video-01"}
TEXT_MODELS={"fal-ai/any-llm/text-generation"}
ASPECT_RATIOS={"square":"1:1","landscape":"16:9","portrait":"4:5","vertical":"9:16"}
def create(db:Session, owner:str, request, key:str, content_type="image"):
    from models import BusinessProfile
    model=request.model or ("fal-ai/flux/schnell" if content_type=="image" else ("fal-ai/any-llm/text-generation" if content_type=="text" else "fal-ai/wan/v2.1/1.3b"))
    allowed = TEXT_MODELS if content_type=="text" else (IMAGE_MODELS if content_type=="image" else VIDEO_MODELS)
    if model not in allowed: raise HTTPException(422,"Unsupported text model." if content_type=="text" else ("Unsupported video model." if content_type!="image" else "Unsupported image model."))
    existing=db.scalar(select(AIGenerationJob).where(AIGenerationJob.owner_user_id==owner,AIGenerationJob.idempotency_key==key))
    if existing: return serialize(existing)
    now=datetime.now(timezone.utc); daily=int(__import__('os').getenv('AI_DAILY_LIMIT','20')); monthly=int(__import__('os').getenv('AI_MONTHLY_LIMIT','200')); concurrent=int(__import__('os').getenv('AI_CONCURRENT_LIMIT','2'))
    if db.get_bind().dialect.name == "postgresql": db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:owner, 0))"), {"owner":owner})
    active_reserved=select(func.count()).select_from(AIQuotaReservation).where(AIQuotaReservation.owner_user_id==owner,AIQuotaReservation.state=="reserved")
    if db.scalar(select(func.count()).select_from(AIQuotaReservation).where(AIQuotaReservation.owner_user_id==owner,AIQuotaReservation.state.in_(["reserved","consumed"]),AIQuotaReservation.created_at>=now-timedelta(days=1))) >= daily: raise HTTPException(429,"Daily AI generation limit reached.")
    if db.scalar(select(func.count()).select_from(AIQuotaReservation).where(AIQuotaReservation.owner_user_id==owner,AIQuotaReservation.state.in_(["reserved","consumed"]),AIQuotaReservation.created_at>=now-timedelta(days=30))) >= monthly: raise HTTPException(429,"Monthly AI generation limit reached.")
    if db.scalar(active_reserved) >= concurrent: raise HTTPException(429,"Concurrent AI generation limit reached.")
    profile=db.scalar(select(BusinessProfile).where(BusinessProfile.owner_user_id==owner))
    params={"num_images":getattr(request,"num_images",1),"business_profile":({"company_name":profile.company_name,"industry":profile.industry,"description":profile.description,"products_services":profile.products_services,"target_audience":profile.target_audience,"brand_tone":profile.brand_tone,"preferred_language":profile.preferred_language,"social_media_goals":profile.social_media_goals} if profile and profile.completion_status=="complete" else None)}
    if content_type != "text": params["aspect_ratio"] = request.aspect_ratio
    if content_type in {"video", "reel", "story"}: params.update({"duration":request.duration,"source_media_asset_id":request.source_media_asset_id,"media_kind":getattr(request,"media_kind",None)})
    if content_type == "text": params.update({"content_description":request.content_description,"platform":request.platform,"language":request.language,"tone":request.tone,"caption_length":request.caption_length,"hashtag_count":request.hashtag_count,"call_to_action":request.call_to_action,"text_kind":request.text_kind})
    job=AIGenerationJob(owner_user_id=owner,idempotency_key=key,prompt=request.prompt,negative_prompt=getattr(request,"negative_prompt",None),parameters=params,content_type=content_type,provider="fal.ai",model=model)
    db.add(job)
    try:
        db.flush(); db.add(AIQuotaReservation(job_id=job.id,owner_user_id=owner)); db.commit()
    except IntegrityError: db.rollback(); existing=db.scalar(select(AIGenerationJob).where(AIGenerationJob.owner_user_id==owner,AIGenerationJob.idempotency_key==key)); return serialize(existing)
    except SQLAlchemyError: db.rollback(); raise HTTPException(503,"Generation job could not be saved.") from None
    return serialize(job)

def release_reservation(db, owner, job_id, non_billable=True):
    reservation=db.scalar(select(AIQuotaReservation).where(AIQuotaReservation.job_id==str(job_id),AIQuotaReservation.owner_user_id==owner).with_for_update())
    if reservation and reservation.state=="reserved" and non_billable:
        reservation.state="released"; reservation.released_at=datetime.now(timezone.utc); db.commit()

def consume_reservation(db, owner, job_id, provider_cost=None):
    reservation=db.scalar(select(AIQuotaReservation).where(AIQuotaReservation.job_id==str(job_id),AIQuotaReservation.owner_user_id==owner).with_for_update())
    if reservation and reservation.state=="reserved":
        reservation.state="consumed"; reservation.consumed_at=datetime.now(timezone.utc); reservation.provider_cost=provider_cost; db.commit()
def serialize(job):
    media=[]
    if hasattr(job,"media_outputs"): media=[{"media_asset_id":str(x.media_asset_id),"output_index":x.output_index} for x in sorted(job.media_outputs,key=lambda y:y.output_index)]
    return {"id":str(job.id),"status":job.status,"content_type":job.content_type,"provider":job.provider,"model":job.model,"prompt":job.prompt,"parameters":job.parameters,"media_asset_id":str(job.media_asset_id) if job.media_asset_id else None,"media_assets":media,"provider_request_id":job.provider_request_id,"error_code":job.error_code,"created_at":job.created_at,"completed_at":job.completed_at}
def get(db,owner,job_id):
    job=db.scalar(select(AIGenerationJob).where(AIGenerationJob.id==str(job_id),AIGenerationJob.owner_user_id==owner))
    if not job: raise HTTPException(404,"AI generation job not found.")
    return serialize(job)
def history(db,owner,page,size):
    q=select(AIGenerationJob).where(AIGenerationJob.owner_user_id==owner).order_by(AIGenerationJob.created_at.desc(),AIGenerationJob.id.desc())
    return {"items":[serialize(j) for j in db.scalars(q.offset((page-1)*size).limit(size))],"total":db.scalar(select(func.count()).select_from(AIGenerationJob).where(AIGenerationJob.owner_user_id==owner)) or 0,"page":page,"page_size":size}
def usage(db,owner):
    jobs=db.scalars(select(AIGenerationJob).where(AIGenerationJob.owner_user_id==owner)).all()
    return {"total_jobs":len(jobs),"completed_jobs":sum(j.status=="completed" for j in jobs),"provider":"fal.ai","cost":None,"currency":None}
