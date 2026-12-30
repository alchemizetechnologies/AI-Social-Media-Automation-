from datetime import datetime
from uuid import UUID
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session
from authentication import AuthenticatedUser, get_current_user
from database import SessionLocal
import scheduling_calendar as calendar_service

router=APIRouter(prefix="/calendar",tags=["calendar"])
def get_db():
    db=SessionLocal()
    try: yield db
    finally: db.close()
def owner(user):
    from fastapi import HTTPException
    if not user.internal_user_id: raise HTTPException(401,"Authenticated internal user is required.")
    return user.internal_user_id

@router.get("/events")
def calendar_events(start: datetime, end: datetime, timezone: str="UTC", platform: str|None=None, account_id: str|None=None, content_type: str|None=None, status: str|None=None, content_intent: str|None=None, campaign_id: UUID|None=None, db: Session=Depends(get_db), user: AuthenticatedUser=Depends(get_current_user)):
    return {"items":calendar_service.events(db,owner(user),start,end,timezone,platform,account_id,content_type,status,campaign_id,content_intent),"start":start,"end":end,"timezone":timezone}

@router.get("/events/{event_id}")
def calendar_event(event_id: UUID, timezone: str="UTC", db: Session=Depends(get_db), user: AuthenticatedUser=Depends(get_current_user)):
    return calendar_service.detail(db,owner(user),event_id,timezone)

@router.get("/summary")
def calendar_summary(start: datetime, end: datetime, timezone: str="UTC", platform: str|None=None, account_id: str|None=None, content_type: str|None=None, status: str|None=None, content_intent: str|None=None, campaign_id: UUID|None=None, db: Session=Depends(get_db), user: AuthenticatedUser=Depends(get_current_user)):
    return calendar_service.summary(db, owner(user), start, end, timezone, platform=platform, account_id=account_id, content_type=content_type, status=status, content_intent=content_intent, campaign_id=campaign_id)
