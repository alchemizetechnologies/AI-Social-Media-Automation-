import csv, io
from threading import Lock
from uuid import UUID, uuid4
from fastapi import HTTPException
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from models import Lead, LeadNote, LeadStatusHistory, Campaign
from lead_schemas import LeadCreate, LeadUpdate, LeadNoteCreate

STATUSES={'new','contacted','qualified','converted','lost'}
_CREATE_LOCK = Lock()
def _get(db,owner,lid):
    x=db.scalar(select(Lead).where(Lead.id==str(lid),Lead.owner_user_id==owner))
    if not x: raise HTTPException(404,'Lead not found.')
    return x
def _out(x, notes=(), history=()):
    return {'id':str(x.id),'name':x.name,'email':x.email,'phone':x.phone,'source':x.source,'platform':x.platform,'campaign_id':str(x.campaign_id) if x.campaign_id else None,'requirements':x.requirements,'status':x.status,'created_at':x.created_at,'updated_at':x.updated_at,'notes':[{'id':str(n.id),'note':n.note,'created_at':n.created_at} for n in notes],'status_history':[{'old_status':h.old_status,'new_status':h.new_status,'created_at':h.created_at} for h in history]}
def _create(db,owner,r):
    if r.campaign_id and not db.scalar(select(Campaign).where(Campaign.id==r.campaign_id,Campaign.owner_user_id==owner)): raise HTTPException(404,'Campaign not found.')
    if r.email and db.scalar(select(Lead).where(Lead.owner_user_id==owner,func.lower(Lead.email)==r.email.lower())): raise HTTPException(409,'A lead with this email already exists.')
    x=Lead(owner_user_id=owner,**r.model_dump()); db.add(x); db.flush(); saved_id=str(x.id); db.add(LeadStatusHistory(lead_id=x.id,owner_user_id=owner,new_status='new'))
    try: db.commit()
    except IntegrityError:
        db.rollback(); raise HTTPException(409,'A lead with this email already exists.') from None
    x=db.scalar(select(Lead).where(Lead.id==saved_id,Lead.owner_user_id==owner))
    return _out(x)
def create(db,owner,r):
    # The database unique index is the cross-process authority. This small
    # process-local lock also makes SQLite/TestClient concurrency deterministic.
    with _CREATE_LOCK:
        return _create(db, owner, r)
def get(db,owner,lid):
    x=_get(db,owner,lid); return _out(x,db.scalars(select(LeadNote).where(LeadNote.lead_id==x.id,LeadNote.owner_user_id==owner).order_by(LeadNote.created_at)).all(),db.scalars(select(LeadStatusHistory).where(LeadStatusHistory.lead_id==x.id,LeadStatusHistory.owner_user_id==owner).order_by(LeadStatusHistory.created_at)).all())
def list_(db,owner,page,size,status,search,campaign_id):
    q=select(Lead).where(Lead.owner_user_id==owner)
    if status: q=q.where(Lead.status==status)
    if campaign_id:q=q.where(Lead.campaign_id==campaign_id)
    if search:q=q.where(or_(Lead.name.ilike(f'%{search}%'),Lead.email.ilike(f'%{search}%'),Lead.phone.ilike(f'%{search}%')))
    total=db.scalar(select(func.count()).select_from(q.subquery())) or 0; items=db.scalars(q.order_by(Lead.created_at.desc(),Lead.id).offset((page-1)*size).limit(size)).all(); return {'items':[_out(x) for x in items],'total':total,'page':page,'page_size':size}
def update(db,owner,lid,r):
    x=_get(db,owner,lid); vals=r.model_dump(exclude_unset=True); new=vals.pop('status',None)
    if new and new not in STATUSES: raise HTTPException(422,'Invalid lead status.')
    if 'campaign_id' in vals and vals['campaign_id'] and not db.scalar(select(Campaign).where(Campaign.id==vals['campaign_id'],Campaign.owner_user_id==owner)): raise HTTPException(404,'Campaign not found.')
    old=x.status
    for k,v in vals.items(): setattr(x,k,v)
    if new and new!=old: x.status=new; db.add(LeadStatusHistory(lead_id=x.id,owner_user_id=owner,old_status=old,new_status=new))
    try: db.commit()
    except IntegrityError:
        db.rollback(); raise HTTPException(409,'A lead with this email already exists.') from None
    return get(db,owner,lid)
def remove(db,owner,lid): db.delete(_get(db,owner,lid)); db.commit()
def note(db,owner,lid,r):
    x=_get(db,owner,lid); db.add(LeadNote(lead_id=x.id,owner_user_id=owner,note=r.note)); db.commit(); return get(db,owner,lid)
def summary(db,owner):
    rows=db.execute(select(Lead.status,func.count()).where(Lead.owner_user_id==owner).group_by(Lead.status)).all(); counts={s:0 for s in STATUSES}; counts.update({s:n for s,n in rows}); total=sum(counts.values()); return {'total':total,'by_status':counts,'conversion_rate_percent':round(counts['converted']/total*100,2) if total else 0.0,'metrics_scope':'operational_lead_records'}
def _csv_value(value):
    value='' if value is None else str(value)
    return "'"+value if value[:1] in {'=','+','-','@'} else value
def csv_export(db,owner):
    rows=db.scalars(select(Lead).where(Lead.owner_user_id==owner).order_by(Lead.created_at)).all(); out=io.StringIO(); w=csv.writer(out); w.writerow(['id','name','email','phone','source','platform','campaign_id','requirements','status','created_at','updated_at']); [w.writerow([_csv_value(v) for v in [x.id,x.name,x.email,x.phone,x.source,x.platform,x.campaign_id,x.requirements,x.status,x.created_at,x.updated_at]]) for x in rows]; return out.getvalue()
