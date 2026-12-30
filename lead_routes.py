from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy.orm import Session
from authentication import AuthenticatedUser,get_current_user
from database import SessionLocal
from rate_limiting import user_limit
from lead_schemas import LeadCreate,LeadUpdate,LeadNoteCreate
import leads
router=APIRouter(prefix='/leads',tags=['leads'])
def db():
    x=SessionLocal()
    try: yield x
    finally: x.close()
def owner(u):
    from fastapi import HTTPException
    if not u.internal_user_id: raise HTTPException(401,'Authenticated internal user is required.')
    return u.internal_user_id
@router.post('',dependencies=[Depends(user_limit('publishing'))])
def create(r:LeadCreate,db:Session=Depends(db),u:AuthenticatedUser=Depends(get_current_user)): return leads.create(db,owner(u),r)
@router.get('')
def list_(page:int=Query(1,ge=1),page_size:int=Query(20,ge=1,le=100),status:str|None=None,search:str|None=None,campaign_id:str|None=None,db:Session=Depends(db),u:AuthenticatedUser=Depends(get_current_user)): return leads.list_(db,owner(u),page,page_size,status,search,campaign_id)
@router.get('/summary')
def summary(db:Session=Depends(db),u:AuthenticatedUser=Depends(get_current_user)): return leads.summary(db,owner(u))
@router.get('/export.csv')
def export_csv(db:Session=Depends(db),u:AuthenticatedUser=Depends(get_current_user)): return Response(leads.csv_export(db,owner(u)),media_type='text/csv',headers={'Content-Disposition':'attachment; filename=leads.csv'})
@router.get('/{lead_id}')
def get(lead_id:str,db:Session=Depends(db),u:AuthenticatedUser=Depends(get_current_user)): return leads.get(db,owner(u),lead_id)
@router.patch('/{lead_id}',dependencies=[Depends(user_limit('publishing'))])
def update(lead_id:str,r:LeadUpdate,db:Session=Depends(db),u:AuthenticatedUser=Depends(get_current_user)): return leads.update(db,owner(u),lead_id,r)
@router.delete('/{lead_id}',status_code=204,dependencies=[Depends(user_limit('publishing'))])
def delete(lead_id:str,db:Session=Depends(db),u:AuthenticatedUser=Depends(get_current_user)): leads.remove(db,owner(u),lead_id)
@router.post('/{lead_id}/notes')
def add_note(lead_id:str,r:LeadNoteCreate,db:Session=Depends(db),u:AuthenticatedUser=Depends(get_current_user)): return leads.note(db,owner(u),lead_id,r)
