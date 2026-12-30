from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Header
from sqlalchemy.orm import Session
from sqlalchemy import select

from authentication import AuthenticatedUser, get_current_user
from campaign_schemas import CampaignCreate, CampaignUpdate, CampaignPostUpdate, CampaignBudgetUpsert, BudgetExpenditure
from schma import PublishingRequest
import campaigns
import campaign_optimization
from database import SessionLocal
from models import PublishingDestination
from rate_limiting import user_limit

router = APIRouter(prefix="/campaigns", tags=["campaigns"])


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def owner(user: AuthenticatedUser) -> str:
    if not user.internal_user_id:
        raise HTTPException(401, "Authenticated internal user is required.")
    return user.internal_user_id


@router.post("", dependencies=[Depends(user_limit("publishing"))])
def create(request: CampaignCreate, db: Session = Depends(get_db), user: AuthenticatedUser = Depends(get_current_user)):
    return campaigns.create(db, owner(user), request)


@router.get("")
def list_(page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100),
          status: str | None = Query(None), db: Session = Depends(get_db), user: AuthenticatedUser = Depends(get_current_user)):
    return campaigns.list_campaigns(db, owner(user), page, page_size, status)


@router.get("/{campaign_id}")
def detail(campaign_id: UUID, db: Session = Depends(get_db), user: AuthenticatedUser = Depends(get_current_user)):
    return campaigns.serialize(db, campaigns._get(db, owner(user), campaign_id))


@router.patch("/{campaign_id}", dependencies=[Depends(user_limit("publishing"))])
def update(campaign_id: UUID, request: CampaignUpdate, db: Session = Depends(get_db), user: AuthenticatedUser = Depends(get_current_user)):
    return campaigns.update(db, owner(user), campaign_id, request)


@router.delete("/{campaign_id}", status_code=204, dependencies=[Depends(user_limit("publishing"))])
def delete(campaign_id: UUID, db: Session = Depends(get_db), user: AuthenticatedUser = Depends(get_current_user)):
    campaigns.soft_delete(db, owner(user), campaign_id)


@router.get("/{campaign_id}/summary")
def summary(campaign_id: UUID, db: Session = Depends(get_db), user: AuthenticatedUser = Depends(get_current_user)):
    return campaigns.summary(db, owner(user), campaign_id)

@router.get("/{campaign_id}/optimization")
def optimization(campaign_id: UUID, db: Session = Depends(get_db), user: AuthenticatedUser = Depends(get_current_user)):
    return campaign_optimization.analyze(db, owner(user), campaign_id)

@router.get("/{campaign_id}/optimization/summary")
def optimization_summary(campaign_id: UUID, db: Session = Depends(get_db), user: AuthenticatedUser = Depends(get_current_user)):
    return campaign_optimization.analyze(db, owner(user), campaign_id)

@router.put("/{campaign_id}/budget", dependencies=[Depends(user_limit("publishing"))])
def upsert_budget(campaign_id: UUID, request: CampaignBudgetUpsert, db: Session = Depends(get_db), user: AuthenticatedUser = Depends(get_current_user)):
    return campaigns.upsert_budget(db, owner(user), campaign_id, request)

@router.get("/{campaign_id}/budget")
def get_budget(campaign_id: UUID, db: Session = Depends(get_db), user: AuthenticatedUser = Depends(get_current_user)):
    return campaigns.budget_summary(db, owner(user), campaign_id)

@router.post("/{campaign_id}/budget/expenditure", dependencies=[Depends(user_limit("publishing"))])
def expenditure(campaign_id: UUID, request: BudgetExpenditure, idempotency_key: str = Header(..., alias="Idempotency-Key", min_length=1, max_length=128), db: Session = Depends(get_db), user: AuthenticatedUser = Depends(get_current_user)):
    return campaigns.record_expenditure(db, owner(user), campaign_id, request, idempotency_key)


@router.post("/{campaign_id}/cancel", dependencies=[Depends(user_limit("publishing"))])
def cancel(campaign_id: UUID, db: Session = Depends(get_db), user: AuthenticatedUser = Depends(get_current_user)):
    return campaigns.cancel_campaign(db, owner(user), campaign_id)


@router.post("/{campaign_id}/retry-failed", dependencies=[Depends(user_limit("publishing"))])
def retry_failed(campaign_id: UUID, db: Session = Depends(get_db), user: AuthenticatedUser = Depends(get_current_user)):
    return campaigns.retry_failed(db, owner(user), campaign_id)


@router.post("/{campaign_id}/posts", dependencies=[Depends(user_limit("publishing")), Depends(user_limit("media_inspection"))])
def create_post(campaign_id: UUID, request: PublishingRequest, idempotency_key: str = Header(..., alias="Idempotency-Key", min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$"),
                db: Session = Depends(get_db), user: AuthenticatedUser = Depends(get_current_user)):
    from main import _prepare_post
    return campaigns.create_post(db, owner(user), campaign_id, user, request, idempotency_key, _prepare_post)


@router.get("/{campaign_id}/posts")
def list_posts(campaign_id: UUID, db: Session = Depends(get_db), user: AuthenticatedUser = Depends(get_current_user)):
    return {"items": campaigns.list_posts(db, owner(user), campaign_id)}


@router.get("/{campaign_id}/posts/{campaign_post_id}")
def get_post(campaign_id: UUID, campaign_post_id: UUID, db: Session = Depends(get_db), user: AuthenticatedUser = Depends(get_current_user)):
    cp, post, group = campaigns.get_post(db, owner(user), campaign_id, campaign_post_id)
    return campaigns._post_item(cp, post, group)


@router.patch("/{campaign_id}/posts/{campaign_post_id}", dependencies=[Depends(user_limit("publishing"))])
def update_post(campaign_id: UUID, campaign_post_id: UUID, request: CampaignPostUpdate,
                db: Session = Depends(get_db), user: AuthenticatedUser = Depends(get_current_user)):
    cp, post, group = campaigns.get_post(db, owner(user), campaign_id, campaign_post_id)
    if group is None or any(d.status != "pending" for d in db.scalars(select(PublishingDestination).where(PublishingDestination.group_id == group.id)).all()):
        raise HTTPException(409, "Campaign post is no longer editable.")
    campaign = campaigns._campaign(db, owner(user), campaign_id)
    if request.scheduled_at is not None:
        if not (campaign.start_date <= request.scheduled_at <= campaign.end_date):
            raise HTTPException(422, "scheduled_at must be within the campaign date range.")
        group.scheduled_at = request.scheduled_at
    if request.caption is not None:
        post.caption = request.caption
        group.caption = request.caption
    db.commit()
    return campaigns._post_item(cp, post, group)


@router.delete("/{campaign_id}/posts/{campaign_post_id}", status_code=204, dependencies=[Depends(user_limit("publishing"))])
def remove_post(campaign_id: UUID, campaign_post_id: UUID, db: Session = Depends(get_db), user: AuthenticatedUser = Depends(get_current_user)):
    campaigns.remove_post(db, owner(user), campaign_id, campaign_post_id)
