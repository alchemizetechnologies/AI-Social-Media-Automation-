"""Owner-scoped scheduling transactions. Dispatch belongs to the scheduler."""

from datetime import datetime, timezone
from hashlib import sha256

from fastapi import HTTPException
from sqlalchemy import func, select, inspect
from sqlalchemy.exc import IntegrityError

from models import (Post, PublishingDestination as Destination, PublishingGroup as Group,
                    CampaignPost, Campaign,
                    FacebookReelJob, FacebookVideoJob, InstagramVideoJob)
from schma import PublishingRequest

MAX_ATTEMPTS = 3
RETRYABLE = {"authorization_required", "rate_limited", "provider_unavailable"}
SYNC_PREFIX = "ig-sync/"  # Slash is excluded by the public Idempotency-Key validator.


def is_managed(db, post_id):
    return db.scalar(select(Destination.id).where(Destination.post_id == post_id)) is not None


def _utc(value):
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def database_now(db):
    if db.get_bind().dialect.name == "postgresql":
        return _utc(db.scalar(select(func.clock_timestamp())))
    # SQLite's CURRENT_TIMESTAMP truncates fractional seconds.
    return _utc(datetime.fromisoformat(db.scalar(select(func.strftime("%Y-%m-%d %H:%M:%f", "now")))))


def _schedule(value, now):
    if value is not None and value <= now:
        raise HTTPException(422, "scheduled_at must be in the future.")
    return value or now


def _campaign_schedule_check(db, group, scheduled_at):
    # Migration 018 is deployed after the existing publishing schema. Ordinary
    # publishing must remain usable during that rollout window.
    if not inspect(db.get_bind()).has_table("campaigns"):
        return
    campaign = db.scalar(select(Campaign).join(CampaignPost, CampaignPost.campaign_id == Campaign.id)
                         .where(CampaignPost.publishing_group_id == group.id,
                                CampaignPost.owner_user_id == group.owner_user_id,
                                Campaign.deleted_at.is_(None)))
    if campaign and not (campaign.start_date <= scheduled_at <= campaign.end_date):
        raise HTTPException(422, "scheduled_at must be within the campaign date range.")


def _retryable(group, item, post, fb_job, ig_job, reel=None):
    if (group.cancelled_at or item.status != "failed" or item.error_code not in RETRYABLE
            or not 0 < item.attempt_count < MAX_ATTEMPTS or item.submitted_at
            or item.cancelled_at or item.lease_owner or fb_job is not None
            or post.status != "failed" or getattr(post, item.platform + "_status") != "failed"
            or post.published_at or post.facebook_publish_started_at or post.instagram_publish_started_at
            or post.facebook_post_id or post.facebook_video_id or post.instagram_media_id
            or post.instagram_permalink or post.facebook_permalink):
        return False
    if reel is not None:
        return (item.platform == "facebook" and item.media_type == "reel"
                and reel.state == "failed" and reel.publish_started_at is None
                and reel.published_at is None and reel.upload_attempts < MAX_ATTEMPTS
                and reel.facebook_page_id == item.facebook_page_id
                and reel.media_asset_id == item.media_asset_id and reel.owner_user_id == item.owner_user_id)
    return ig_job is None or (
        ig_job.state == "failed" and ig_job.container_id == post.instagram_container_id
        and ig_job.account_id == item.instagram_account_id and ig_job.asset_id == item.media_asset_id
    )


def _destination(group, item, post, fb_job, ig_job, reel=None):
    # Only publish stable error categories, never arbitrary provider diagnostics.
    code = item.error_code
    if code and code not in {"authorization_required", "invalid_media", "rate_limited",
                             "provider_unavailable", "publish_outcome_unknown"}:
        code = "publishing_failed"
    story = getattr(item, "content_intent", None) == "story"
    story_status = getattr(item, "story_status", None)
    retry_status = "eligible" if _retryable(group, item, post, fb_job, ig_job, reel) else "not_eligible"
    if story and story_status == "reconciliation_required":
        retry_status = "reconciliation_required"
    return dict(
        id=item.id, post_id=item.post_id, platform=item.platform, status=item.status,
        facebook_page_id=item.facebook_page_id, instagram_account_id=item.instagram_account_id,
        remote_id=(reel.remote_reel_id if reel else
                   post.instagram_media_id if item.platform == "instagram" else post.facebook_post_id),
        reel_status=reel.state if reel else None,
        reel_next_check_at=_utc(reel.due_at) if reel else None,
        facebook_video_id=post.facebook_video_id if item.platform == "facebook" else None,
        permalink=getattr(post, item.platform + "_permalink"), published_at=_utc(post.published_at),
        retry_eligible=_retryable(group, item, post, fb_job, ig_job, reel),
        attempt_count=item.attempt_count, next_retry_at=_utc(item.next_retry_at), error_code=code,
        claimed_at=_utc(item.claimed_at), submitted_at=_utc(item.submitted_at),
        created_at=_utc(item.created_at), updated_at=_utc(item.updated_at),
        cancelled_at=_utc(item.cancelled_at), completed_at=_utc(item.completed_at),
        content_intent=getattr(item, "content_intent", "feed"),
        story_media_kind=getattr(item, "story_media_kind", None),
        story_container_id=getattr(item, "story_container_id", None),
        story_remote_id=getattr(item, "story_remote_id", None),
        story_status=story_status,
        story_published_at=_utc(getattr(item, "story_published_at", None)),
        story_expires_at=_utc(getattr(item, "story_expires_at", None)),
        story_last_checked_at=_utc(getattr(item, "story_last_checked_at", None)),
        story_error_code=getattr(item, "story_error_code", None),
        story_error_detail=getattr(item, "story_error_detail", None),
        retry_status=retry_status,
        actions={"cancel": item.status in {"pending", "processing"},
                 "reschedule": item.status == "pending",
                 "retry": retry_status == "eligible"},
    )


def _response(group, destinations):
    states = {entry["status"] for entry in destinations}
    if len(states) == 1:
        status = next(iter(states))
    elif "reconciliation_required" in states:
        status = "reconciliation_required"
    elif states == {"published", "failed"}:
        status = "partial_success"
    else:
        status = "in_progress"
    return dict(
        id=group.id, status=status, caption=group.caption, media_asset_id=group.media_asset_id,
        media_type=group.media_type, scheduled_at=_utc(group.scheduled_at),
        content_intent=getattr(group, "content_intent", "feed"),
        created_at=_utc(group.created_at), updated_at=_utc(group.updated_at),
        cancelled_at=_utc(group.cancelled_at), completed_at=_utc(group.completed_at),
        destinations=destinations,
    )


def _read(db, owner, ids):
    rows = db.execute(
        select(Group, Destination, Post, FacebookVideoJob, InstagramVideoJob).select_from(Group)
        .join(Destination, Destination.group_id == Group.id)
        .join(Post, Post.id == Destination.post_id)
        .outerjoin(FacebookVideoJob, (FacebookVideoJob.post_id == Post.id)
                   & (FacebookVideoJob.owner_user_id == owner))
        .outerjoin(InstagramVideoJob, (InstagramVideoJob.post_id == Post.id)
                   & (InstagramVideoJob.owner_user_id == owner))
        .where(Group.owner_user_id == owner, Destination.owner_user_id == owner,
               Post.owner_user_id == owner, Group.id.in_(ids))
        .order_by(Group.created_at.desc(), Group.id.desc(), Destination.platform)
        .execution_options(populate_existing=True)
    )
    rows = rows.all()
    reel_ids = [d.post_id for _, d, *_ in rows if d.platform == "facebook" and d.media_type == "reel"]
    reels = {r.post_id: r for r in db.scalars(select(FacebookReelJob).where(
        FacebookReelJob.owner_user_id == owner, FacebookReelJob.post_id.in_(reel_ids)
    ).execution_options(populate_existing=True))} if reel_ids else {}
    groups = {}
    for group, dest, post, fb_job, ig_job in rows:
        groups.setdefault(group.id, (group, []))[1].append(
            _destination(group, dest, post, fb_job, ig_job, reels.get(dest.post_id)))
    return [_response(group, items) for group, items in groups.values()]


def detail(db, owner, group_id):
    found = _read(db, owner, [group_id])
    if not found:
        raise HTTPException(404, "Publishing group not found.")
    return found[0]


def history(db, owner, page, page_size, content_intent=None):
    # Paginate groups before joining so a two-platform request stays together.
    base = select(Group.id).where(Group.owner_user_id == owner)
    if content_intent:
        base = base.where(Group.content_intent == content_intent)
    ids = (base
           .order_by(Group.created_at.desc(), Group.id.desc())
           .offset((page - 1) * page_size).limit(page_size))
    count_q = select(func.count()).select_from(Group).where(Group.owner_user_id == owner)
    if content_intent:
        count_q = count_q.where(Group.content_intent == content_intent)
    total = db.scalar(count_q)
    return dict(items=_read(db, owner, ids), total=total, page=page, page_size=page_size)


def _attach(db, group, posts, now):
    for post in posts:
        post.status = "scheduled"
        post.facebook_status = "scheduled" if post.platform == "facebook" else None
        post.instagram_status = "scheduled" if post.platform == "instagram" else None
        db.add(post)
    db.flush()
    for post in posts:
        db.add(Destination(
            group_id=group.id, owner_user_id=group.owner_user_id, post_id=post.id,
            platform=post.platform, media_asset_id=post.media_asset_id, media_type=post.media_type,
            content_intent=post.content_intent,
            story_media_kind=post.media_type if post.content_intent == "story" else None,
            story_status="pending" if post.content_intent == "story" else None,
            facebook_page_id=post.facebook_page_id, instagram_account_id=post.instagram_account_id,
            created_at=now, updated_at=now,
        ))


def _save(db, group, commit=True):
    db.flush()
    result = detail(db, group.owner_user_id, group.id)
    if commit:
        db.commit()
    return result


def create(db, user, request, key, prepare_post, commit=True):
    owner = user.internal_user_id
    fingerprint = sha256(request.model_dump_json().encode()).hexdigest()
    lookup = select(Group).filter_by(owner_user_id=owner, idempotency_key=key)

    def replay(group):
        if group.request_hash != fingerprint:
            raise HTTPException(409, "Idempotency key already used for a different request.")
        return detail(db, owner, group.id)

    existing = db.scalar(lookup)
    if existing:
        return replay(existing)
    now = database_now(db)
    group = Group(
        owner_user_id=owner, idempotency_key=key, request_hash=fingerprint,
        media_asset_id=str(request.media_asset_id) if request.media_asset_id else None, media_type=request.media_type,
        content_intent=request.content_intent,
        caption=request.caption, scheduled_at=_schedule(request.scheduled_at, now),
        created_at=now, updated_at=now,
    )
    posts = [prepare_post(child, db, user) for child in request.children()]
    db.add(group)
    try:
        db.flush()
    except IntegrityError:
        # A racing insert can win the owner/key constraint after our first read.
        db.rollback()
        winner = db.scalar(lookup)
        if winner is None:
            raise
        return replay(winner)
    _attach(db, group, posts, now)
    return _save(db, group, commit=commit)


def _locked(db, owner, group_id):
    # Batch 2 claimers must recheck eligibility under this same lock order.
    group = db.scalar(select(Group).filter_by(id=group_id, owner_user_id=owner)
                      .with_for_update().execution_options(populate_existing=True))
    if group is None:
        raise HTTPException(404, "Publishing group not found.")
    destinations = db.scalars(
        select(Destination).filter_by(group_id=group_id, owner_user_id=owner)
        .order_by(Destination.platform).with_for_update().execution_options(populate_existing=True)
    ).all()
    if not destinations or group.cancelled_at or group.completed_at or any(
        d.status != "pending" or d.claim_generation or d.attempt_count or d.claimed_at
        or d.submitted_at or d.lease_owner or d.lease_expires_at or d.completed_at or d.cancelled_at
        for d in destinations
    ):
        raise HTTPException(409, "Publishing group is no longer editable.")
    posts = db.scalars(
        select(Post).where(Post.owner_user_id == owner, Post.id.in_([d.post_id for d in destinations]))
        .order_by(Post.id).with_for_update().execution_options(populate_existing=True)
    ).all()
    if len(posts) != len(destinations) or any(
        p.status != "scheduled" or p.published_at or p.instagram_publish_started_at
        or p.instagram_container_id or p.instagram_media_id or p.facebook_publish_started_at
        or p.facebook_post_id or p.facebook_video_id
        or p.instagram_status not in (None, "scheduled") or p.facebook_status not in (None, "scheduled")
        for p in posts
    ):
        raise HTTPException(409, "A destination has already started.")
    return group, destinations, posts


def edit(db, user, group_id, request: PublishingRequest, prepare_post):
    group, destinations, posts = _locked(db, user.internal_user_id, group_id)
    if group.idempotency_key.startswith(SYNC_PREFIX):
        raise HTTPException(409, "Imported publishing groups cannot be edited.")
    replacements = [prepare_post(child, db, user) for child in request.children()]
    now = database_now(db)
    if "scheduled_at" in request.model_fields_set:
        group.scheduled_at = _schedule(request.scheduled_at, now)
        _campaign_schedule_check(db, group, group.scheduled_at)
    # Remove the referencing rows first. Fresh destination IDs fence stale
    # candidates, while retained platforms keep their original child post IDs.
    for item in destinations:
        db.delete(item)
    db.flush()
    old = {p.platform: p for p in posts}
    updated = []
    for replacement in replacements:
        post = old.pop(replacement.platform, None)
        if post is None:
            post = replacement
        else:
            for field in ("caption", "image_url", "media_url", "media_asset_id", "media_type",
                          "facebook_page_id", "instagram_account_id", "content_intent"):
                setattr(post, field, getattr(replacement, field))
        updated.append(post)
    for removed in old.values():
        db.delete(removed)
    group.caption = request.caption
    group.media_asset_id = str(request.media_asset_id) if request.media_asset_id else None
    group.media_type = request.media_type
    group.updated_at = now
    _attach(db, group, updated, now)
    return _save(db, group)


def reschedule(db, owner, group_id, request):
    group, _, _ = _locked(db, owner, group_id)
    group.updated_at = database_now(db)
    group.scheduled_at = _schedule(request.scheduled_at, group.updated_at)
    _campaign_schedule_check(db, group, group.scheduled_at)
    return _save(db, group)


def retry(db, owner, group_id, destination_id):
    group = db.scalar(select(Group).filter_by(id=group_id, owner_user_id=owner).with_for_update())
    if not group:
        raise HTTPException(404, "Publishing group not found.")
    d = db.scalar(select(Destination).filter_by(
        id=destination_id, group_id=group_id, owner_user_id=owner).with_for_update())
    if not d:
        raise HTTPException(404, "Publishing destination not found.")
    # Follow the video workers' job-before-post lock order.
    fb, ig = (db.scalar(select(job).filter_by(post_id=d.post_id, owner_user_id=owner).with_for_update())
              for job in (FacebookVideoJob, InstagramVideoJob))
    reel = None
    if d.platform == "facebook" and d.media_type == "reel":
        reel = db.scalar(select(FacebookReelJob).filter_by(post_id=d.post_id, owner_user_id=owner).with_for_update())
    post = db.scalar(select(Post).filter_by(id=d.post_id, owner_user_id=owner).with_for_update())
    if not post or not _retryable(group, d, post, fb, ig, reel):
        raise HTTPException(409, "This destination cannot be retried.")
    now = database_now(db)
    group.updated_at = d.updated_at = now
    group.completed_at = d.completed_at = d.error_code = None
    d.status = "pending"
    post.status = "scheduled"
    setattr(post, d.platform + "_status", "scheduled")
    return _save(db, group)


def cancel(db, owner, group_id):
    group, destinations, posts = _locked(db, owner, group_id)
    now = database_now(db)
    group.cancelled_at = group.updated_at = now
    for d in destinations:
        d.status = "cancelled"
        d.cancelled_at = d.updated_at = now
    for post in posts:
        post.status = "cancelled"
        if post.platform == "instagram":
            post.instagram_status = "cancelled"
        else:
            post.facebook_status = "cancelled"
    return _save(db, group)
