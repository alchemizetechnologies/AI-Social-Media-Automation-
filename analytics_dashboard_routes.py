from datetime import datetime
from fastapi import APIRouter,Depends,HTTPException,Query
from sqlalchemy.orm import Session
from authentication import AuthenticatedUser,get_current_user
from database import SessionLocal
from rate_limiting import user_limit
import analytics_dashboard as service
router=APIRouter(prefix="/analytics",tags=["analytics"])
def db():
    x=SessionLocal()
    try:yield x
    finally:x.close()
def owner(u):
    if not u.internal_user_id:raise HTTPException(401,"Authenticated internal user is required.")
    return u.internal_user_id
@router.get("/summary")
def summary(start:datetime|None=None,end:datetime|None=None,db:Session=Depends(db),u:AuthenticatedUser=Depends(get_current_user),_=Depends(user_limit("analytics"))):
    if start and end and end<start:raise HTTPException(422,"end must be after start")
    return service.summary(db,owner(u),start,end)
@router.get("/trends")
def trends(start:datetime,end:datetime,interval:str=Query("day"),db:Session=Depends(db),u:AuthenticatedUser=Depends(get_current_user),_=Depends(user_limit("analytics"))):
    if end<start:raise HTTPException(422,"end must be after start")
    try:return service.trends(db,owner(u),start,end,interval)
    except ValueError as e:raise HTTPException(422,str(e)) from None
