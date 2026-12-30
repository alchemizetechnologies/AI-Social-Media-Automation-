from datetime import datetime
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session
from authentication import AuthenticatedUser, get_current_user
from database import SessionLocal
import social_monitoring as service
from rate_limiting import user_limit

router=APIRouter(prefix="/monitoring", tags=["social-monitoring"])
def get_db():
    db=SessionLocal()
    try: yield db
    finally: db.close()
def owner(user: AuthenticatedUser):
    from fastapi import HTTPException
    if not user.internal_user_id: raise HTTPException(401,"Authenticated internal user is required.")
    return user.internal_user_id

@router.get("/accounts")
def monitoring_accounts(db:Session=Depends(get_db), user:AuthenticatedUser=Depends(get_current_user), _=Depends(user_limit("monitoring"))):
    return {"items":service.accounts(db,owner(user))}

@router.get("/posts")
def monitoring_posts(start:datetime|None=None,end:datetime|None=None,platform:str|None=None,account_id:str|None=None,campaign_id:str|None=None,status:str|None=None,limit:int=Query(100,ge=1,le=500),offset:int=Query(0,ge=0),db:Session=Depends(get_db),user:AuthenticatedUser=Depends(get_current_user),_=Depends(user_limit("monitoring"))):
    if start and end and end<start: from fastapi import HTTPException; raise HTTPException(422,"end must be after start")
    return {"items":service.posts(db,owner(user),start,end,platform,account_id,campaign_id,status,limit,offset),"limit":limit,"offset":offset}

@router.get("/summary")
def monitoring_summary(start:datetime|None=None,end:datetime|None=None,platform:str|None=None,account_id:str|None=None,campaign_id:str|None=None,db:Session=Depends(get_db),user:AuthenticatedUser=Depends(get_current_user),_=Depends(user_limit("monitoring"))):
    if start and end and end<start: from fastapi import HTTPException; raise HTTPException(422,"end must be after start")
    return service.summary(db,owner(user),start,end,platform,account_id,campaign_id)

@router.get("/posts/{destination_id}")
def monitoring_post(destination_id:str,db:Session=Depends(get_db),user:AuthenticatedUser=Depends(get_current_user),_=Depends(user_limit("monitoring"))):
    from fastapi import HTTPException
    items=service.posts(db,owner(user),limit=500)
    for item in items:
        if item["destination_id"]==destination_id:return item
    raise HTTPException(404,"Monitoring record not found.")
