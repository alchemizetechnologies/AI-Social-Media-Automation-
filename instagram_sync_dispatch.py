"""Atomic Facebook-only handoff. No provider submission occurs in this module."""
from datetime import timedelta
from hashlib import sha256
import json
from types import SimpleNamespace

from fastapi import HTTPException
from sqlalchemy import select

import publishing
from instagram_sync_pipeline import _allowed, _credentials, _origin, _settings, _stop
from models import InstagramAutoSyncItem as Item, InstagramAutoSyncSettings as Settings
from models import PublishingDestination as Destination, PublishingGroup as Group
from models import Post, UserIdentity
from schma import PublishingRequest


def key(item):
    binding = [item.owner_user_id, item.instagram_account_id, item.instagram_media_id, item.facebook_page_id]
    return publishing.SYNC_PREFIX + sha256(json.dumps(binding).encode()).hexdigest()


def authorized(db, group, post, now):
    """Called in the transaction protecting the engine's durable attempt marker."""
    if not getattr(group, "idempotency_key", "").startswith(publishing.SYNC_PREFIX):
        return True
    owner = group.owner_user_id
    row = db.scalar(select(Settings).filter_by(owner_user_id=owner).with_for_update(read=True)
                    .execution_options(populate_existing=True))
    item = db.scalar(select(Item).filter_by(owner_user_id=owner, publishing_group_id=group.id))
    return bool(item and item.status == "submitted" and key(item) == group.idempotency_key
                and _allowed(row, item) and post.owner_user_id == owner and post.platform == "facebook"
                and post.instagram_account_id is None and post.facebook_page_id == item.facebook_page_id
                and post.media_type == item.media_type and post.media_asset_id == item.media_asset_id
                and post.caption == group.caption == (item.caption if row.include_caption else "")
                and _credentials(db, row, now) and not _origin(db, row, item.instagram_media_id))


def video_authorized(db, post):
    group = db.scalar(select(Group).join(Destination, Destination.group_id == Group.id)
                      .where(Destination.post_id == post.id, Group.idempotency_key.startswith(publishing.SYNC_PREFIX)))
    return group is None or authorized(db, group, post, publishing.database_now(db))


def _resolve_owner_identity(db, owner_user_id):
    identities = db.scalars(select(UserIdentity).where(
        UserIdentity.user_id == owner_user_id, UserIdentity.provider == "facebook",
    )).all()
    subjects = {
        f"{identity.provider}:{identity.authority}:{identity.subject}"
        for identity in identities
    }
    names = set(db.scalars(select(Post.user_name).where(
        Post.owner_user_id == owner_user_id,
        Post.user_id.in_(subjects) if subjects else Post.id == None,
        Post.user_name.is_not(None),
    )).all())
    if len(identities) != 1 or len(names) != 1:
        raise HTTPException(status_code=503, detail="The owner identity could not be resolved safely.")
    identity = identities[0]
    return SimpleNamespace(internal_user_id=owner_user_id, user_id=identity.subject,
                           user_name=next(iter(names)))


def _attach(db, row, item, now):
    from main import _prepare_post

    request = PublishingRequest(media_asset_id=item.media_asset_id, media_type=item.media_type,
                                caption=item.caption if row.include_caption else "",
                                facebook_page_id=item.facebook_page_id)
    # Use only the authenticated internal binding. Never borrow an external user's identity.
    identity = _resolve_owner_identity(db, row.owner_user_id)
    child, = request.children()
    post = _prepare_post(child, db, identity)
    group = Group(owner_user_id=row.owner_user_id, idempotency_key=key(item),
                  request_hash=sha256(request.model_dump_json().encode()).hexdigest(),
                  media_asset_id=item.media_asset_id, media_type=item.media_type, caption=request.caption,
                  scheduled_at=now, created_at=now, updated_at=now)
    db.add(group)
    db.flush()
    publishing._attach(db, group, [post], now)
    db.flush()
    item.publishing_group_id = group.id
    item.status, item.reason = "submitted", None


def dispatch_once(factory, owner):
    # No external requests. The row locks cover selection through linkage and commit.
    with factory.begin() as db:
        row = _settings(db, owner)
        now = publishing.database_now(db)
        if not _credentials(db, row, now):
            return "inactive"
        item = db.scalar(select(Item).where(
            Item.owner_user_id == owner, Item.status == "imported", Item.publishing_group_id.is_(None),
            Item.dispatch_after.is_(None) | (Item.dispatch_after <= now),
        ).order_by(Item.created_at, Item.id).limit(1).with_for_update(skip_locked=True))
        if not item:
            return "idle"
        item.dispatch_after = None
        if not _allowed(row, item):
            return _stop(item, "consent_changed")
        origin = _origin(db, row, item.instagram_media_id)
        if origin == "reconciliation_pending":
            item.reason, item.dispatch_after = origin, now + timedelta(minutes=5)
            return "deferred"
        if origin:
            return _stop(item, origin)
        if row.include_caption and len(item.caption) > 2200:
            return _stop(item, "caption_too_long")
        if db.scalar(select(Group.id).filter_by(owner_user_id=owner, idempotency_key=key(item))):
            # An atomic handoff cannot legitimately leave an unlinked group.
            item.status, item.reason = "failed", "linkage_review_required"
            return "failed"
        item.dispatch_attempts += 1
        try:
            _attach(db, row, item, now)
        except HTTPException as exc:
            if exc.status_code in (429, 503) and item.dispatch_attempts < 3:
                item.reason = "preflight_unavailable"
                item.dispatch_after = now + timedelta(seconds=60 * 2 ** (item.dispatch_attempts - 1))
                return "retry_wait"
            item.status, item.reason = "failed", "preflight_failed"
        return item.status
