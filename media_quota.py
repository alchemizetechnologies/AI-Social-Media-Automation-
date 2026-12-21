"""Owner-scoped media quotas serialized by the existing users row."""
import os

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from models import MediaAsset, User


DEFAULT_MEDIA_STORAGE_QUOTA_BYTES = 2 * 1024 * 1024 * 1024


def media_storage_quota_bytes() -> int:
    raw = os.getenv("MEDIA_STORAGE_QUOTA_BYTES")
    if raw is None or not raw.strip():
        return DEFAULT_MEDIA_STORAGE_QUOTA_BYTES
    try:
        quota = int(raw)
    except ValueError:
        raise HTTPException(503, "Media storage quota is not configured.") from None
    if quota < 1:
        raise HTTPException(503, "Media storage quota is not configured.")
    return quota


def lock_media_owner(db: Session, owner_user_id: str) -> None:
    """Hold a cross-process per-owner mutex until this transaction commits."""
    if db.scalar(select(User.id).where(User.id == owner_user_id).with_for_update()) is None:
        raise HTTPException(404, "Media owner not found.")


def enforce_media_storage_quota(
    db: Session,
    owner_user_id: str,
    incoming_bytes: int,
) -> int:
    if isinstance(incoming_bytes, bool) or not isinstance(incoming_bytes, int) or incoming_bytes < 0:
        raise ValueError("A non-negative media size is required.")
    lock_media_owner(db, owner_user_id)
    current = db.scalar(
        select(func.coalesce(func.sum(MediaAsset.file_size), 0)).where(
            MediaAsset.owner_user_id == owner_user_id
        )
    ) or 0
    quota = media_storage_quota_bytes()
    if current + incoming_bytes > quota:
        raise HTTPException(
            413,
            "This account's media storage quota would be exceeded.",
            headers={"X-Media-Quota-Limit": str(quota),
                     "X-Media-Quota-Used": str(current)},
        )
    return int(current)
