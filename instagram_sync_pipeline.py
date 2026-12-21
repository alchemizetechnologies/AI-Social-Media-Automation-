"""Single bounded operations for a future scheduler. No loop or publishing side effects."""
from datetime import timedelta
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import and_, or_, select

from instagram_auto_sync import _require_connections, _utc, eligible, globally_enabled
from instagram_business_credentials import get_instagram_business_connection_token, InstagramBusinessCredentialError
from instagram_credentials import InstagramCredentialError
from instagram_media_discovery import discover, refresh, SyncError
from instagram_media_import import import_media
from media_storage import delete_uploaded_media
from media_quota import enforce_media_storage_quota
from models import InstagramAutoSyncItem as Item, InstagramAutoSyncSettings as Settings, Post, MediaAsset
from publishing import database_now


def _settings(db, owner):
    return db.scalar(select(Settings).where(Settings.owner_user_id == owner).with_for_update(skip_locked=True))


def _credentials(db, row, now):
    if not row or not row.enabled or not row.native_sharing_disabled_confirmed or not globally_enabled():
        return None
    try:
        _require_connections(db, row.owner_user_id, row.instagram_account_id, row.facebook_page_id, now)
        return get_instagram_business_connection_token(db, row.owner_user_id, row.instagram_account_id, now)
    except (HTTPException, InstagramCredentialError, InstagramBusinessCredentialError):
        return None


def _origin(db, row, remote_id):
    scope = select(Post.id).where(Post.owner_user_id == row.owner_user_id,
                                  Post.instagram_account_id == row.instagram_account_id)
    if db.scalar(scope.where(Post.instagram_media_id == remote_id).limit(1)) is not None:
        return "backend_published"
    uncertain = ("publishing", "reconciliation_required")
    if db.scalar(scope.where(Post.instagram_media_id.is_(None), or_(
            Post.instagram_publish_started_at.is_not(None), Post.instagram_status.in_(uncertain),
            and_(Post.platform == "instagram", Post.status.in_(uncertain)))).limit(1)) is not None:
        return "reconciliation_pending"
    return None


def _release(row):
    row.lease_owner = row.claimed_at = row.lease_expires_at = None


def _claim(row, now):
    row.claim_generation += 1
    row.lease_owner = uuid4().hex
    row.claimed_at = now
    row.lease_expires_at = now + timedelta(minutes=5)
    return row.lease_owner, row.claim_generation


def _current(row, claim, now):
    return (row is not None and (row.lease_owner, row.claim_generation) == claim
            and _utc(row.lease_expires_at) > now)


def _throttled(row, now):
    return row and row.rate_limited_until and _utc(row.rate_limited_until) > now


def _throttle(row, now, error):
    if error.code == "rate_limited":
        until = now + timedelta(seconds=max(60, error.delay))
        row.rate_limited_until = max(until, _utc(row.rate_limited_until) or now)


def _remember(db, row, source):
    if not eligible(row, source.kind, source.published):
        return
    # The owner settings lock serializes scans. A savepoint-independent conflict
    # guard also handles shared Page/account assignments and replayed windows.
    from sqlalchemy.dialects.postgresql import insert as pg_insert
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert
    insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    reason = _origin(db, row, source.remote_id)
    if not reason and source.restricted_audio:
        reason = "music_rights_unverified"
    if not reason and not source.url:
        reason = "media_unavailable"
    status = "deferred" if reason == "reconciliation_pending" else "skipped" if reason else "pending"
    db.execute(insert(Item).values(
        owner_user_id=row.owner_user_id, instagram_account_id=row.instagram_account_id,
        facebook_page_id=row.facebook_page_id, instagram_media_id=source.remote_id,
        media_type=source.kind, published_at=source.published, activated_at=row.activated_at,
        caption=source.caption if row.include_caption and status != "skipped" else "",
        status=status, reason=reason).on_conflict_do_nothing(
            index_elements=["instagram_account_id", "instagram_media_id", "facebook_page_id"]))


def poll_once(factory, owner, interval=300):
    """Scan at most one day, overlapping successful windows by five minutes."""
    with factory.begin() as db:
        row = _settings(db, owner)
        now = database_now(db)
        if (not row or not row.enabled or _utc(row.next_poll_at) > now or _throttled(row, now)
                or row.lease_owner and _utc(row.lease_expires_at) > now):
            return "idle"
        token = _credentials(db, row, now)
        if not token:
            return "inactive"
        account = row.instagram_account_id
        start = _utc(row.activated_at)
        if row.last_polled_at:
            start = max(start, _utc(row.last_polled_at) - timedelta(minutes=5))
        # Narrow the next attempt after a dense or failed scan rather than
        # repeatedly requesting the same overfull window.
        span = max(timedelta(minutes=10), timedelta(days=1) / 2 ** min(row.poll_failures, 8))
        end = min(now, start + span)
        claim = _claim(row, now)

    error = None
    try:
        sources = discover(token, account, start, end)
    except SyncError as exc:
        error = exc

    with factory.begin() as db:
        row = _settings(db, owner)
        now = database_now(db)
        if not _current(row, claim, now):
            return "stale"
        _release(row)
        if token != _credentials(db, row, now):
            return "inactive"
        if error:
            _throttle(row, now, error)
            row.poll_failures += 1
            delay = max(error.delay, min(3600, 60 * 2 ** min(row.poll_failures, 6)))
            row.next_poll_at = now + timedelta(seconds=delay)
            return error.code
        for source in sources:
            _remember(db, row, source)
        row.last_polled_at, row.poll_failures = end, 0
        row.next_poll_at = now + timedelta(seconds=interval if end >= now - timedelta(minutes=5) else 30)
        return "scanned"


def _allowed(row, item):
    return (row and row.instagram_account_id == item.instagram_account_id
            and row.facebook_page_id == item.facebook_page_id
            and _utc(row.activated_at) == _utc(item.activated_at)
            and eligible(row, item.media_type, _utc(item.published_at)))


def _stop(item, reason):
    _release(item)
    item.next_retry_at = None
    item.reason = reason
    item.status = "deferred" if reason == "reconciliation_pending" else "skipped"
    if item.status == "skipped":
        item.caption = ""
    return item.status


def _claim_import(factory, owner):
    with factory.begin() as db:
        row = _settings(db, owner)
        now = database_now(db)
        if _throttled(row, now):
            return "rate_limited"
        token = _credentials(db, row, now)
        if not token:
            return "inactive"
        item = db.scalar(select(Item).where(Item.owner_user_id == owner, or_(
            Item.status == "pending",
            and_(Item.status == "deferred", Item.updated_at <= now - timedelta(minutes=5)),
            and_(Item.status == "retry_wait", Item.next_retry_at <= now),
            and_(Item.status == "claimed", Item.lease_expires_at <= now),
        )).order_by(Item.updated_at, Item.id).limit(1).with_for_update(skip_locked=True))
        if not item:
            return "idle"
        if not _allowed(row, item):
            return _stop(item, "consent_changed")
        origin = _origin(db, row, item.instagram_media_id)
        if origin:
            item.updated_at = now
            return _stop(item, origin)
        if item.attempt_count >= 3:
            _release(item)
            item.status, item.reason = "failed", "attempt_limit"
            return "failed"
        claim = _claim(item, now)
        item.status, item.next_retry_at, item.reason = "claimed", None, None
        item.attempt_count += 1
        return item.id, claim, token, item.instagram_account_id, item.instagram_media_id, item.media_type, _utc(item.published_at)


def import_once(factory, owner):
    work = _claim_import(factory, owner)
    if isinstance(work, str):
        return work
    item_id, claim, token, account, remote_id, kind, stamp = work
    saved = error = None
    try:
        source = refresh(token, account, remote_id)
        if source.kind != kind or source.published != stamp:
            raise SyncError("source_mismatch")
        if source.restricted_audio:
            raise SyncError("music_rights_unverified")
        saved = import_media(source.url, kind)
    except SyncError as exc:
        error = exc

    registered = False
    try:
        with factory.begin() as db:
            row = _settings(db, owner)
            if not row:
                return "stale"
            item = db.scalar(select(Item).where(Item.id == item_id, Item.owner_user_id == owner).with_for_update())
            now = database_now(db)
            if not _current(item, claim, now):
                return "stale"
            if not _allowed(row, item):
                return _stop(item, "consent_changed")
            if _credentials(db, row, now) != token:
                error = SyncError("credential_changed", True)
            origin = _origin(db, row, remote_id)
            if origin:
                return _stop(item, origin)
            if error:
                if not error.retry:
                    return _stop(item, error.code)
                _release(item)
                _throttle(row, now, error)
                item.reason = error.code
                if item.attempt_count >= 3:
                    item.status = "failed"
                else:
                    item.status = "retry_wait"
                    item.next_retry_at = now + timedelta(seconds=max(error.delay, 60 * 2 ** item.attempt_count))
                return item.status
            try:
                enforce_media_storage_quota(db, owner, int(saved["size_bytes"]))
            except HTTPException:
                _release(item)
                item.status, item.reason = "failed", "storage_quota_exceeded"
                return item.status
            asset = MediaAsset(owner_user_id=owner, storage_key=saved["filename"], media_type=kind,
                               mime_type=saved["mime_type"], file_size=saved["size_bytes"],
                               sha256_hex=saved["sha256_hex"])
            db.add(asset)
            db.flush()
            _release(item)
            item.media_asset_id = asset.id
            if not row.include_caption:
                item.caption = ""
            item.status = "imported"
        registered = True
        return "imported"
    finally:
        if saved and not registered:
            delete_uploaded_media(saved["filename"])
