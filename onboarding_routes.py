from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field, ConfigDict, HttpUrl
from sqlalchemy.orm import Session
from authentication import AuthenticatedUser,get_current_user
from database import SessionLocal
import business_profile
router=APIRouter(prefix="/customer/onboarding",tags=["customer-onboarding"])
class Profile(BaseModel):
    model_config=ConfigDict(extra="forbid")
    company_name:str=Field(min_length=1,max_length=255); industry:str|None=None; description:str|None=None; products_services:str|None=None; website_url:HttpUrl|None=None; location:str|None=None; contact_details:dict|None=None; logo:str|None=None; brand_colors:list[str]|None=None; target_audience:str|None=None; brand_tone:str|None=None; preferred_language:str|None=None; social_media_goals:str|None=None
def db():
    x=SessionLocal()
    try: yield x
    finally: x.close()
def owner(u):
    from fastapi import HTTPException
    if not u.internal_user_id: raise HTTPException(401,"Authenticated internal user is required.")
    return u.internal_user_id
@router.get("/profile")
def get_profile(db:Session=Depends(db),u:AuthenticatedUser=Depends(get_current_user)): return business_profile.get(db,owner(u))
@router.put("/profile")
def put_profile(r:Profile,db:Session=Depends(db),u:AuthenticatedUser=Depends(get_current_user)): return business_profile.save(db,owner(u),r.model_dump(mode="json"),"manual")
@router.post("/website/preview")
def website_preview(body:dict, u:AuthenticatedUser=Depends(get_current_user)):
    url=body.get("website_url")
    if not isinstance(url,str): from fastapi import HTTPException; raise HTTPException(422,"website_url is required.")
    return business_profile.preview(url)
@router.post("/website/confirm")
def website_confirm(r:Profile,db:Session=Depends(db),u:AuthenticatedUser=Depends(get_current_user)): return business_profile.save(db,owner(u),r.model_dump(mode="json"),"website")
