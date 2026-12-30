"""Owner-scoped Campaign CRUD and read-only progress aggregation."""

from datetime import datetime, timezone
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import and_, func, select, inspect
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from campaign_schemas import CampaignCreate, CampaignUpdate
from models import Campaign, CampaignPost, CampaignBudget, CampaignBudgetAllocation, CampaignBudgetExpenditure, Post, PublishingDestination, PublishingGroup
from schma import PublishingRequest
import publishing
from publishing import database_now

ACTIVE_DESTINATION_STATES = {"pending", "claimed", "submitted", "retry_wait"}


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _get(db: Session, owner: str, campaign_id: UUID) -> Campaign:
    campaign = db.scalar(select(Campaign).where(
        Campaign.id == str(campaign_id), Campaign.owner_user_id == owner, Campaign.deleted_at.is_(None)
    ))
    if campaign is None:
        raise HTTPException(404, "Campaign not found.")
    return campaign


def _progress(db: Session, campaign: Campaign) -> dict[str, int | float]:
    rows = db.execute(
        select(CampaignPost.post_id, PublishingDestination.status)
        .select_from(CampaignPost)
        .outerjoin(PublishingGroup, and_(
            PublishingGroup.id == CampaignPost.publishing_group_id,
            PublishingGroup.owner_user_id == CampaignPost.owner_user_id,
        ))
        .outerjoin(PublishingDestination, and_(
            PublishingDestination.group_id == PublishingGroup.id,
            PublishingDestination.owner_user_id == campaign.owner_user_id,
        ))
        .where(CampaignPost.campaign_id == campaign.id, CampaignPost.owner_user_id == campaign.owner_user_id)
    ).all()
    by_post: dict[int, list[str | None]] = {}
    for post_id, status in rows:
        by_post.setdefault(post_id, []).append(status)
    total = len(by_post)
    published = failed = scheduled = 0
    for statuses in by_post.values():
        actual = [s for s in statuses if s is not None]
        if actual and all(s == "published" for s in actual):
            published += 1
        elif any(s == "failed" for s in actual):
            failed += 1
        elif any(s in ACTIVE_DESTINATION_STATES for s in actual):
            scheduled += 1
    return {
        "total_posts": total,
        "scheduled_posts": scheduled,
        "published_posts": published,
        "failed_posts": failed,
        "progress_percent": round((published / total) * 100, 2) if total else 0.0,
    }


def serialize(db: Session, campaign: Campaign) -> dict:
    progress = _progress(db, campaign)
    result = {
        "id": str(campaign.id), "name": campaign.name, "description": campaign.description,
        "start_date": campaign.start_date, "end_date": campaign.end_date,
        "status": campaign.status, "created_at": campaign.created_at,
        "updated_at": campaign.updated_at, "deleted_at": campaign.deleted_at, **progress,
    }
    if inspect(db.get_bind()).has_table("campaign_budgets"):
        budget = db.scalar(select(CampaignBudget).where(CampaignBudget.campaign_id == campaign.id, CampaignBudget.owner_user_id == campaign.owner_user_id))
        if budget: result["budget"] = budget_summary(db, campaign.owner_user_id, campaign.id)
    return result

def budget_summary(db: Session, owner: str, campaign_id: UUID) -> dict:
    campaign = _get(db, owner, campaign_id)
    budget = db.scalar(select(CampaignBudget).where(CampaignBudget.campaign_id == campaign.id, CampaignBudget.owner_user_id == owner))
    if not budget: raise HTTPException(404, "Campaign budget not found.")
    allocations = db.scalars(select(CampaignBudgetAllocation).where(CampaignBudgetAllocation.budget_id == budget.id, CampaignBudgetAllocation.owner_user_id == owner).order_by(CampaignBudgetAllocation.platform)).all()
    expenditures = db.scalars(select(CampaignBudgetExpenditure).where(CampaignBudgetExpenditure.budget_id == budget.id, CampaignBudgetExpenditure.owner_user_id == owner).order_by(CampaignBudgetExpenditure.recorded_at.desc())).all()
    total = float(budget.total_planned_amount); actual = float(budget.actual_expenditure)
    utilization = round(actual / total * 100, 2) if total else 0.0
    threshold = "critical" if utilization >= 100 else "warning" if utilization >= 80 else "normal"
    return {"campaign_id": str(campaign.id), "total_planned_amount": budget.total_planned_amount, "daily_planned_amount": budget.daily_planned_amount, "currency": budget.currency, "start_date": budget.start_date, "end_date": budget.end_date, "actual_expenditure": budget.actual_expenditure, "remaining_budget": max(budget.total_planned_amount - budget.actual_expenditure, 0), "budget_utilization_percent": utilization, "budget_status": "overspent" if actual > total else "on_track", "threshold_alert": threshold, "allocations": [{"platform": a.platform, "planned_amount": a.planned_amount, "actual_expenditure": a.actual_expenditure, "remaining_budget": max(a.planned_amount-a.actual_expenditure, 0)} for a in allocations], "expenditure_history": [{"id": str(e.id), "amount": e.amount, "platform": e.platform, "source": e.source, "recorded_at": e.recorded_at} for e in expenditures]}

def upsert_budget(db: Session, owner: str, campaign_id: UUID, request):
    campaign = _get(db, owner, campaign_id)
    if request.start_date < campaign.start_date or request.end_date > campaign.end_date: raise HTTPException(422, "Budget dates must be within the campaign date range.")
    budget = db.scalar(select(CampaignBudget).where(CampaignBudget.campaign_id == campaign.id, CampaignBudget.owner_user_id == owner).with_for_update())
    if budget is None: budget = CampaignBudget(campaign_id=campaign.id, owner_user_id=owner); db.add(budget); db.flush()
    budget.total_planned_amount=request.total_planned_amount; budget.daily_planned_amount=request.daily_planned_amount; budget.currency=request.currency; budget.start_date=request.start_date; budget.end_date=request.end_date; budget.updated_at=datetime.now(timezone.utc)
    old = db.scalars(select(CampaignBudgetAllocation).where(CampaignBudgetAllocation.budget_id == budget.id)).all(); old_by={a.platform.lower():a for a in old}
    for item in request.allocations:
        a=old_by.pop(item.platform.lower(), None)
        if a is None: a=CampaignBudgetAllocation(budget_id=budget.id, owner_user_id=owner, platform=item.platform.lower(), planned_amount=item.planned_amount); db.add(a)
        else: a.planned_amount=item.planned_amount
    for a in old_by.values(): db.delete(a)
    db.commit(); return budget_summary(db, owner, campaign.id)

def record_expenditure(db: Session, owner: str, campaign_id: UUID, request, idempotency_key: str):
    campaign = _get(db, owner, campaign_id); budget = db.scalar(select(CampaignBudget).where(CampaignBudget.campaign_id == campaign.id, CampaignBudget.owner_user_id == owner).with_for_update())
    if budget is None: raise HTTPException(404, "Campaign budget not found.")
    existing = db.scalar(select(CampaignBudgetExpenditure).where(CampaignBudgetExpenditure.owner_user_id==owner, CampaignBudgetExpenditure.idempotency_key==idempotency_key))
    if existing: return budget_summary(db, owner, campaign.id)
    budget.actual_expenditure += request.amount
    if request.platform:
        a=db.scalar(select(CampaignBudgetAllocation).where(CampaignBudgetAllocation.budget_id==budget.id, CampaignBudgetAllocation.owner_user_id==owner, CampaignBudgetAllocation.platform==request.platform.lower()).with_for_update())
        if a is None: raise HTTPException(422, "Platform allocation not found.")
        a.actual_expenditure += request.amount
    db.add(CampaignBudgetExpenditure(budget_id=budget.id, owner_user_id=owner, amount=request.amount, platform=request.platform.lower() if request.platform else None, idempotency_key=idempotency_key))
    db.commit(); return budget_summary(db, owner, campaign.id)


def create(db: Session, owner: str, request: CampaignCreate) -> dict:
    campaign = Campaign(owner_user_id=owner, name=request.name, description=request.description,
                        start_date=request.start_date, end_date=request.end_date)
    db.add(campaign)
    try:
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        raise HTTPException(503, "Campaign could not be saved.") from None
    db.refresh(campaign)
    return serialize(db, campaign)


def list_campaigns(db: Session, owner: str, page: int, page_size: int, status: str | None) -> dict:
    conditions = [Campaign.owner_user_id == owner, Campaign.deleted_at.is_(None)]
    if status:
        conditions.append(Campaign.status == status)
    total = db.scalar(select(func.count()).select_from(Campaign).where(*conditions)) or 0
    items = db.scalars(select(Campaign).where(*conditions).order_by(Campaign.created_at.desc(), Campaign.id)
                       .offset((page - 1) * page_size).limit(page_size)).all()
    return {"items": [serialize(db, item) for item in items], "total": total,
            "page": page, "page_size": page_size}


def update(db: Session, owner: str, campaign_id: UUID, request: CampaignUpdate) -> dict:
    campaign = _get(db, owner, campaign_id)
    values = request.model_dump(exclude_unset=True)
    start = values.get("start_date", campaign.start_date)
    end = values.get("end_date", campaign.end_date)
    if _utc(end) < _utc(start):
        raise HTTPException(422, "Campaign end_date must be greater than or equal to start_date.")
    if "start_date" in values or "end_date" in values:
        # Use an explicit OR query because a linked schedule may violate either boundary.
        linked = db.scalar(select(func.count()).select_from(CampaignPost).join(
            PublishingGroup, and_(PublishingGroup.id == CampaignPost.publishing_group_id,
                                  PublishingGroup.owner_user_id == owner))
            .where(CampaignPost.campaign_id == campaign.id,
                   (PublishingGroup.scheduled_at < start) | (PublishingGroup.scheduled_at > end)))
        if linked:
            raise HTTPException(409, "Campaign dates would exclude an existing publishing schedule.")
    for key, value in values.items():
        setattr(campaign, key, value)
    campaign.updated_at = datetime.now(timezone.utc)
    try:
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        raise HTTPException(503, "Campaign could not be updated.") from None
    db.refresh(campaign)
    return serialize(db, campaign)


def soft_delete(db: Session, owner: str, campaign_id: UUID) -> None:
    campaign = _get(db, owner, campaign_id)
    active = db.scalar(select(func.count()).select_from(CampaignPost)
        .join(PublishingGroup, and_(PublishingGroup.id == CampaignPost.publishing_group_id,
                                    PublishingGroup.owner_user_id == owner))
        .join(PublishingDestination, and_(PublishingDestination.group_id == PublishingGroup.id,
                                          PublishingDestination.owner_user_id == owner))
        .where(CampaignPost.campaign_id == campaign.id,
               PublishingDestination.status.in_(ACTIVE_DESTINATION_STATES)))
    if active:
        raise HTTPException(409, "Campaign has pending or active publishing.")
    campaign.deleted_at = datetime.now(timezone.utc)
    campaign.updated_at = campaign.deleted_at
    try:
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        raise HTTPException(503, "Campaign could not be deleted.") from None


def _campaign(db, owner, campaign_id):
    return _get(db, owner, campaign_id)


def _create_post_impl(db: Session, owner: str, campaign_id: UUID, user, request: PublishingRequest, key: str, prepare_post):
    campaign = db.scalar(select(Campaign).where(
        Campaign.id == str(campaign_id), Campaign.owner_user_id == owner, Campaign.deleted_at.is_(None)
    ).with_for_update())
    if campaign is None:
        raise HTTPException(404, "Campaign not found.")
    if campaign.status in ("cancelled", "completed", "failed"):
        raise HTTPException(409, "Campaign is not eligible for new posts.")
    schedule = request.scheduled_at
    if schedule is None or schedule < campaign.start_date or schedule > campaign.end_date:
        raise HTTPException(422, "scheduled_at must be within the campaign date range.")
    result = publishing.create(db, user, request, f"campaign/{campaign.id}/{key}", prepare_post, commit=False)
    # publishing.create(commit=False) may rollback after losing an idempotency
    # race. Reacquire the campaign lock and replay an existing association before
    # attempting a new insert.
    campaign = db.scalar(select(Campaign).where(
        Campaign.id == str(campaign_id), Campaign.owner_user_id == owner, Campaign.deleted_at.is_(None)
    ).with_for_update())
    if campaign is None:
        raise HTTPException(404, "Campaign not found.")
    group = db.get(PublishingGroup, result["id"])
    existing = db.scalar(select(CampaignPost).where(
        CampaignPost.campaign_id == campaign.id,
        CampaignPost.owner_user_id == owner,
        CampaignPost.publishing_group_id == group.id,
    ).with_for_update())
    if existing is not None:
        return {"campaign_id": str(campaign.id), "campaign_post_ids": [str(group.id)],
                "publishing": result}
    children = db.scalars(select(Post).where(Post.owner_user_id == owner,
                                             Post.id.in_([d["post_id"] for d in result["destinations"]]))).all()
    db.add(CampaignPost(campaign_id=campaign.id, owner_user_id=owner,
                        post_id=children[0].id if children else None, publishing_group_id=group.id))
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        original = getattr(exc, "orig", None)
        sqlstate = getattr(original, "sqlstate", None)
        constraint = getattr(getattr(original, "diag", None), "constraint_name", None)
        if sqlstate != "23505" or constraint != "uq_campaign_posts_campaign_group":
            raise
        replay = db.scalar(select(CampaignPost).where(
            CampaignPost.campaign_id == str(campaign_id),
            CampaignPost.owner_user_id == owner,
            CampaignPost.publishing_group_id == group.id,
        ))
        if replay is not None:
            return {"campaign_id": str(campaign_id), "campaign_post_ids": [str(group.id)],
                    "publishing": result}
        raise HTTPException(503, "Campaign post could not be saved.") from None
    except SQLAlchemyError:
        db.rollback()
        raise HTTPException(503, "Campaign post could not be saved.") from None
    return {"campaign_id": str(campaign.id), "campaign_post_ids": [str(group.id)],
            "publishing": result}


def create_post(db: Session, owner: str, campaign_id: UUID, user, request: PublishingRequest, key: str, prepare_post):
    """Create a campaign post atomically under a campaign-owned transaction boundary."""
    try:
        return _create_post_impl(db, owner, campaign_id, user, request, key, prepare_post)
    except Exception:
        db.rollback()
        raise


def list_posts(db: Session, owner: str, campaign_id: UUID):
    campaign = _campaign(db, owner, campaign_id)
    rows = db.execute(select(CampaignPost, Post, PublishingGroup).join(
        Post, and_(Post.id == CampaignPost.post_id, Post.owner_user_id == owner)).outerjoin(
        PublishingGroup, and_(PublishingGroup.id == CampaignPost.publishing_group_id,
                              PublishingGroup.owner_user_id == owner)).where(
        CampaignPost.campaign_id == campaign.id, CampaignPost.owner_user_id == owner)
        .order_by(CampaignPost.created_at, CampaignPost.id)).all()
    return [_post_item(cp, post, group) for cp, post, group in rows]


def _post_item(cp, post, group):
    return {"id": str(cp.id), "post_id": post.id, "publishing_group_id": str(cp.publishing_group_id),
            "caption": post.caption, "platform": post.platform, "media_type": post.media_type,
            "scheduled_at": group.scheduled_at if group else None, "post_status": post.status}


def get_post(db, owner, campaign_id, campaign_post_id):
    campaign = _campaign(db, owner, campaign_id)
    row = db.execute(select(CampaignPost, Post, PublishingGroup).join(
        Post, and_(Post.id == CampaignPost.post_id, Post.owner_user_id == owner)).outerjoin(
        PublishingGroup, and_(PublishingGroup.id == CampaignPost.publishing_group_id,
                              PublishingGroup.owner_user_id == owner)).where(
        CampaignPost.id == str(campaign_post_id), CampaignPost.campaign_id == campaign.id,
        CampaignPost.owner_user_id == owner)).first()
    if not row:
        raise HTTPException(404, "Campaign post not found.")
    return row


def remove_post(db, owner, campaign_id, campaign_post_id):
    cp, post, group = get_post(db, owner, campaign_id, campaign_post_id)
    if group:
        states = db.scalars(select(PublishingDestination.status).where(PublishingDestination.group_id == group.id)).all()
        if any(s not in ("cancelled", "failed") for s in states):
            raise HTTPException(409, "Campaign post is no longer removable.")
    db.delete(cp)
    try:
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        raise HTTPException(503, "Campaign post could not be deleted.") from None


def summary(db, owner, campaign_id):
    campaign = _campaign(db, owner, campaign_id)
    rows = db.execute(select(CampaignPost, PublishingGroup, PublishingDestination).join(
        PublishingGroup, and_(PublishingGroup.id == CampaignPost.publishing_group_id,
                              PublishingGroup.owner_user_id == owner)).join(
        PublishingDestination, and_(PublishingDestination.group_id == PublishingGroup.id,
                                    PublishingDestination.owner_user_id == owner)).where(
        CampaignPost.campaign_id == campaign.id, CampaignPost.owner_user_id == owner)).all()
    groups = {}
    platforms = {"facebook": {}, "instagram": {}}
    for cp, group, dest in rows:
        groups.setdefault(str(group.id), []).append(dest.status)
        platforms.setdefault(dest.platform, {})[dest.status] = platforms.setdefault(dest.platform, {}).get(dest.status, 0) + 1
    categories = {"scheduled": 0, "processing": 0, "published": 0, "failed": 0,
                  "partial": 0, "cancelled": 0, "reconciliation_required": 0}
    for statuses in groups.values():
        if "reconciliation_required" in statuses:
            categories["reconciliation_required"] += 1
        elif any(s == "failed" for s in statuses) and any(s == "published" for s in statuses):
            categories["partial"] += 1
        elif all(s == "published" for s in statuses):
            categories["published"] += 1
        elif all(s == "cancelled" for s in statuses):
            categories["cancelled"] += 1
        elif any(s in ("claimed", "submitted") for s in statuses):
            categories["processing"] += 1
        elif any(s in ("pending", "retry_wait") for s in statuses):
            categories["scheduled"] += 1
        elif any(s == "failed" for s in statuses):
            categories["failed"] += 1
    total = len(groups)
    terminal = categories["published"] + categories["failed"] + categories["partial"] + categories["cancelled"] + categories["reconciliation_required"]
    if campaign.deleted_at or campaign.status == "cancelled": lifecycle = "cancelled"
    elif categories["reconciliation_required"]: lifecycle = "failed"
    elif total and terminal == total and categories["failed"] == 0 and categories["partial"] == 0: lifecycle = "completed"
    elif any(categories[k] for k in ("processing", "published", "partial")): lifecycle = "active"
    elif total: lifecycle = "scheduled"
    else: lifecycle = "draft"
    return {"campaign_id": str(campaign.id), "start_date": campaign.start_date, "end_date": campaign.end_date,
            "lifecycle_status": lifecycle, "total_logical_posts": total,
            "total_platform_destinations": sum(len(v) for v in groups.values()),
            "scheduled_posts": categories["scheduled"], "processing_posts": categories["processing"],
            "published_posts": categories["published"], "failed_posts": categories["failed"],
            "partially_published_posts": categories["partial"], "cancelled_posts": categories["cancelled"],
            "reconciliation_required_posts": categories["reconciliation_required"],
            "progress_percent": round((categories["published"] / total) * 100, 2) if total else 0.0,
            "destinations": platforms}


def cancel_campaign(db, owner, campaign_id):
    campaign = _campaign(db, owner, campaign_id)
    # Lock in stable group/destination/post order. This adapter deliberately does
    # not call publishing.cancel(), whose all-destinations contract is retained
    # for ordinary publishing groups.
    groups = db.scalars(select(PublishingGroup).join(CampaignPost, CampaignPost.publishing_group_id == PublishingGroup.id)
                        .where(CampaignPost.campaign_id == campaign.id, PublishingGroup.owner_user_id == owner)
                        .order_by(PublishingGroup.id).with_for_update()).all()
    result = {"cancelled": 0, "skipped": 0, "blocked": 0}
    now = database_now(db)
    protected = False
    for group in groups:
        destinations = db.scalars(select(PublishingDestination).where(
            PublishingDestination.group_id == group.id, PublishingDestination.owner_user_id == owner)
            .order_by(PublishingDestination.id).with_for_update()).all()
        posts = db.scalars(select(Post).where(Post.id.in_([d.post_id for d in destinations]),
                                             Post.owner_user_id == owner).order_by(Post.id).with_for_update()).all()
        post_by_id = {p.id: p for p in posts}
        pending = [d for d in destinations if d.status == "pending" and not d.lease_owner and not d.claimed_at]
        protected_states = {"claimed", "submitted", "reconciliation_required"}
        if any(d.status in protected_states or d.lease_owner or d.lease_expires_at for d in destinations):
            protected = True; result["blocked"] += 1
        for dest in pending:
            dest.status = "cancelled"
            dest.cancelled_at = dest.updated_at = now
            post = post_by_id.get(dest.post_id)
            if post and not post.published_at:
                post.status = "cancelled"
                setattr(post, dest.platform + "_status", "cancelled")
            result["cancelled"] += 1
        if not pending and not any(d.status in protected_states for d in destinations):
            result["skipped"] += 1
    if not protected:
        campaign.status = "cancelled"
    db.commit()
    return result


def retry_failed(db, owner, campaign_id):
    campaign = _campaign(db, owner, campaign_id)
    result = {"retried": 0, "skipped": 0, "blocked": 0}
    groups = db.scalars(select(PublishingGroup).join(CampaignPost, CampaignPost.publishing_group_id == PublishingGroup.id)
                        .where(CampaignPost.campaign_id == campaign.id, PublishingGroup.owner_user_id == owner)).all()
    for group in groups:
        for dest in db.scalars(select(PublishingDestination).where(PublishingDestination.group_id == group.id)).all():
            if dest.status != "failed": result["skipped"] += 1; continue
            if group.scheduled_at < campaign.start_date or group.scheduled_at > campaign.end_date:
                result["blocked"] += 1; continue
            try:
                publishing.retry(db, owner, str(group.id), str(dest.id)); result["retried"] += 1
            except HTTPException:
                result["blocked"] += 1
    return result
