"""Owner-scoped auto-sync consent and history. No remote requests or dispatch."""
import os
from datetime import timezone

from fastapi import HTTPException
from sqlalchemy import func, select

from models import (
    FacebookPageCredential as Page, InstagramAccountCredential as Account,
    InstagramBusinessConnection as Connection, InstagramAutoSyncSettings as Settings,
    InstagramAutoSyncItem as Item, User, PublishingDestination as Destination,
)
from publishing import database_now
from schma import AutoSyncSettingsResponse, AutoSyncHistoryItem


def globally_enabled():
    return os.getenv("INSTAGRAM_AUTO_SYNC_ENABLED", "0") == "1"


def _utc(value):
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def eligible(settings, media_type, published_at):
    """Use again under the settings row lock before handing off any future import."""
    return bool(settings and globally_enabled() and settings.enabled and settings.activated_at
                and settings.native_sharing_disabled_confirmed
                and published_at and published_at.utcoffset() is not None
                and published_at > _utc(settings.activated_at)
                and {"image": settings.sync_photos, "video": settings.sync_videos,
                     "reel": settings.sync_reels}.get(media_type, False))


def _require_connections(db, owner, account_id, page_id, now):
    # Check the same business binding and expiry rules as the discovery token resolver.
    connection = db.scalar(
        select(Connection).join(Account, Account.business_connection_id == Connection.id)
        .where(Account.internal_user_id == owner, Connection.internal_user_id == owner,
               Account.instagram_user_id == account_id, Account.is_active.is_(True),
               Connection.connection_status == "active", Connection.encrypted_system_user_token.is_not(None),
               ((Connection.token_expiry_kind == "never") & Connection.token_expires_at.is_(None))
               | ((Connection.token_expiry_kind == "finite") & (Connection.token_expires_at > now)))
        .with_for_update(read=True))
    page = db.scalar(select(Page).where(
        Page.internal_user_id == owner, Page.page_id == page_id, Page.is_active.is_(True),
        Page.encrypted_access_token.is_not(None),
        Page.token_expires_at.is_(None) | (Page.token_expires_at > now)).with_for_update(read=True))
    if not connection or not page:
        raise HTTPException(404, "Active Instagram account and Facebook Page required.")


def _locked(db, owner):
    # Serialize the first PUT as well as subsequent consent transitions.
    if not db.scalar(select(User.id).where(User.id == owner).with_for_update()):
        raise HTTPException(404, "Owner unavailable.")
    return db.scalar(select(Settings).where(Settings.owner_user_id == owner).with_for_update())


def _response(row):
    if row is None:
        return AutoSyncSettingsResponse(globally_enabled=globally_enabled())
    return AutoSyncSettingsResponse(
        globally_enabled=globally_enabled(), enabled=row.enabled,
        native_sharing_disabled_confirmed=row.native_sharing_disabled_confirmed,
        instagram_account_id=row.instagram_account_id, facebook_page_id=row.facebook_page_id,
        sync_photos=row.sync_photos, sync_videos=row.sync_videos, sync_reels=row.sync_reels,
        include_caption=row.include_caption, activated_at=_utc(row.activated_at),
        next_poll_at=_utc(row.next_poll_at), last_polled_at=_utc(row.last_polled_at))


def settings(db, owner):
    return _response(db.get(Settings, owner))


def _invalidate_poll(row):
    row.claim_generation += 1
    row.claimed_at = row.lease_owner = row.lease_expires_at = None


def _save(db, row):
    db.flush()
    result = _response(row)
    db.commit()
    return result


def configure(db, owner, request):
    row = _locked(db, owner)
    _require_connections(db, owner, request.instagram_account_id, request.facebook_page_id, database_now(db))
    if row is None:
        row = Settings(owner_user_id=owner)
        db.add(row)
    else:
        if (row.instagram_account_id, row.facebook_page_id) != (request.instagram_account_id, request.facebook_page_id):
            if row.enabled:
                raise HTTPException(409, "Disable sync before changing accounts.")
            row.last_polled_at = None
            row.rate_limited_until = None
        _invalidate_poll(row)
    for key, value in request.model_dump().items():
        setattr(row, key, value)
    return _save(db, row)


def set_enabled(db, owner, enabled, *, native_sharing_disabled=False):
    row = _locked(db, owner)
    if enabled:
        if native_sharing_disabled is not True:
            raise HTTPException(409, "Disable native Facebook sharing in Instagram and confirm before enabling.")
        if not globally_enabled():
            raise HTTPException(409, "Instagram auto sync is disabled globally.")
        if row is None:
            raise HTTPException(409, "Configure sync before enabling it.")
        _require_connections(db, owner, row.instagram_account_id, row.facebook_page_id, database_now(db))
    # Opt-out must work even after disconnection or a global shutdown.
    if row is None or row.enabled == enabled:
        return _response(row)
    _invalidate_poll(row)
    row.enabled = enabled
    row.native_sharing_disabled_confirmed = enabled
    row.next_work_at = None
    row.activated_at = row.next_poll_at = database_now(db) if enabled else None
    row.poll_failures = 0
    if enabled:
        row.last_polled_at = None
    return _save(db, row)


def history(db, owner, page, page_size):
    scope = Item.owner_user_id == owner
    total = db.scalar(select(func.count()).select_from(Item).where(scope))
    rows = db.execute(select(Item, Destination).outerjoin(Destination, (
        (Destination.group_id == Item.publishing_group_id) & (Destination.owner_user_id == owner)
        & (Destination.facebook_page_id == Item.facebook_page_id) & (Destination.platform == "facebook")
    )).where(scope).order_by(Item.created_at.desc(), Item.id.desc())
                      .offset((page - 1) * page_size).limit(page_size))
    items = [AutoSyncHistoryItem(
        media_asset_id=row.media_asset_id, reason=dest.error_code if dest else row.reason,
        publishing_status=dest.status if dest else None, publishing_attempts=dest.attempt_count if dest else 0,
        id=row.id, instagram_account_id=row.instagram_account_id, instagram_media_id=row.instagram_media_id,
        facebook_page_id=row.facebook_page_id, media_type=row.media_type, published_at=_utc(row.published_at),
        status=dest.status if dest else row.status, attempt_count=row.attempt_count,
        next_retry_at=_utc(dest.next_retry_at if dest else row.dispatch_after or row.next_retry_at),
        publishing_group_id=row.publishing_group_id, created_at=_utc(row.created_at)) for row, dest in rows]
    return dict(items=items, page=page, page_size=page_size, total=total)
