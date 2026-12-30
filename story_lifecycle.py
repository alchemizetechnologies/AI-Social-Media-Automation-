"""Story retry, reconciliation and expiration helpers.

These helpers deliberately preserve the existing destination ``status`` as the
publishing-history state. Story-specific state records remote Story lifecycle
without turning expiration into republication or deleting source media.
"""
from datetime import datetime, timedelta, timezone
import json
from sqlalchemy import select, text
from sqlalchemy.exc import NoResultFound

from models import PublishingDestination as Destination, Post, PublishingGroup

RETRYABLE_ERRORS = frozenset({"provider_unavailable", "rate_limited", "container_processing"})
STORY_EXPIRY = timedelta(hours=24)
PERMANENT_ERRORS = frozenset({"invalid_media", "authorization_required", "story_api_disabled", "account_ineligible"})


def classify_story_failure(code: str | None) -> str:
    if code in RETRYABLE_ERRORS:
        return "retryable"
    if code in PERMANENT_ERRORS:
        return "permanent"
    return "uncertain" if code else "permanent"


def should_retry_story(code: str | None, *, attempts: int, max_attempts: int) -> bool:
    return attempts < max_attempts and classify_story_failure(code) == "retryable"


def expire_stories(db, now: datetime | None = None) -> int:
    """Idempotently mark confirmed-published Stories expired after their UTC expiry.

    ``status`` remains ``published`` so historical success is preserved. No
    remote call, media deletion, or republication is performed.
    """
    now = now or datetime.now(timezone.utc)
    rows = db.scalars(select(Destination).where(
        Destination.content_intent == "story",
        Destination.story_status == "published",
        Destination.story_expires_at.is_not(None),
        Destination.story_expires_at <= now,
    ).with_for_update(skip_locked=True)).all()
    for destination in rows:
        destination.story_status = "expired"
        destination.story_last_checked_at = now
        destination.updated_at = now
    return len(rows)


def preserve_uncertain_outcome(destination, code="publish_outcome_unknown", detail=None):
    destination.story_status = "reconciliation_required"
    destination.story_error_code = code
    destination.story_error_detail = (detail or "Remote publication outcome requires reconciliation.")[:2048]
    destination.reconciliation_next_check_at = datetime.now(timezone.utc)
    destination.reconciliation_deadline_at = getattr(destination, "reconciliation_deadline_at", None) or datetime.now(timezone.utc) + timedelta(hours=24)


def record_confirmed_publication(destination, remote_id: str, published_at: datetime, expires_at: datetime):
    if not remote_id or expires_at <= published_at:
        raise ValueError("Confirmed Story publication requires a valid remote ID and later expiration.")
    destination.story_remote_id = remote_id
    destination.story_published_at = published_at
    destination.story_expires_at = expires_at
    destination.story_status = "published"
    destination.story_last_checked_at = published_at


def reconcile_facebook_story(db, destination_id: str, owner_user_id: str, *, now=None):
    """Finalize a quarantined Facebook Story using already-durable evidence.

    This is deliberately database-only. It accepts an authoritative ``story_id``
    already stored in acknowledgement metadata; provider ``post_id`` is never
    sufficient. The caller owns the surrounding transaction.
    """
    now = now or datetime.now(timezone.utc)
    if not db.scalar(text("SELECT pg_has_role(current_user, 'facebook_image_reconciler', 'member')")):
        raise PermissionError("Facebook Story reconciliation role required.")
    destination = db.scalars(select(Destination).where(
        Destination.id == destination_id,
        Destination.owner_user_id == owner_user_id,
        Destination.platform == "facebook",
        Destination.content_intent == "story",
    ).with_for_update()).one_or_none()
    if destination is None:
        raise PermissionError("Facebook Story destination is not owned by the caller.")
    if destination.status == "published" and destination.story_status == "published":
        return destination
    if destination.status != "reconciliation_required" or destination.story_status != "reconciliation_required":
        raise ValueError("Destination is not awaiting reconciliation.")
    metadata = destination.story_ack_metadata if isinstance(destination.story_ack_metadata, dict) else {}
    identifiers = metadata.get("identifiers") if isinstance(metadata.get("identifiers"), dict) else {}
    verification = metadata.get("verification") if isinstance(metadata.get("verification"), dict) else {}
    remote_id = identifiers.get("story_id")
    verified_post = verification.get("post_id") == destination.story_provider_post_id
    verified_photo = verification.get("media_id") == destination.story_container_id
    verified = (verification.get("status") == "published" and verified_post and verified_photo
                and isinstance(verification.get("url"), str) and bool(verification.get("url")))
    if not ((isinstance(remote_id, str) and remote_id.strip() and len(remote_id) <= 255) or verified):
        return destination
    published_at = destination.story_acknowledged_at or now
    if remote_id:
        record_confirmed_publication(destination, remote_id.strip(), published_at, published_at + STORY_EXPIRY)
    else:
        destination.story_published_at = published_at
        destination.story_expires_at = published_at + STORY_EXPIRY
        destination.story_status = "published"
        destination.story_last_checked_at = published_at
    destination.story_external_state = "confirmed"
    destination.status = "published"
    destination.error_code = None
    destination.story_error_code = None
    destination.story_error_detail = None
    destination.lease_owner = destination.lease_expires_at = None
    destination.next_retry_at = None
    destination.completed_at = now
    destination.updated_at = now
    post = db.scalar(select(Post).where(Post.id == destination.post_id, Post.owner_user_id == owner_user_id).with_for_update())
    if post is not None:
        post.status = "published"
        if destination.platform == "facebook":
            post.facebook_status = "published"
    group = db.scalar(select(PublishingGroup).where(PublishingGroup.id == destination.group_id, PublishingGroup.owner_user_id == owner_user_id).with_for_update())
    if group is not None:
        group.completed_at = now
        group.updated_at = now
    return destination

def reconcile_facebook_story_evidence(db, destination_id: str, owner_user_id: str,
                                      verification: dict, *, now=None):
    """Apply fresh provider read-back evidence for an owner-scoped Story.

    This service path never initiates provider writes and requires exact
    post/media/status/url evidence before atomically completing the lifecycle.
    Operator-only database reconciliation remains separately protected above.
    """
    now = now or datetime.now(timezone.utc)
    destination = db.scalars(select(Destination).where(
        Destination.id == destination_id, Destination.owner_user_id == owner_user_id,
        Destination.platform == "facebook", Destination.content_intent == "story",
    ).with_for_update()).one_or_none()
    if destination is None:
        raise PermissionError("Facebook Story destination is not owned by the caller.")
    if destination.status == "published" and destination.story_status == "published":
        return destination
    if destination.status != "reconciliation_required":
        raise ValueError("Destination is not awaiting reconciliation.")
    if not destination.story_container_id or not destination.story_provider_post_id:
        try:
            detail = json.loads(destination.story_error_detail or "{}")
            observations = detail.get("response_metadata", [])
            ids = {}
            for observation in observations:
                if isinstance(observation, dict) and isinstance(observation.get("identifiers"), dict):
                    ids.update(observation["identifiers"])
            destination.story_container_id = destination.story_container_id or ids.get("video_id")
            destination.story_provider_post_id = destination.story_provider_post_id or ids.get("post_id")
        except (TypeError, ValueError):
            pass
    if not isinstance(verification, dict) or verification.get("status") != "published":
        return destination
    if (verification.get("post_id") != destination.story_provider_post_id
            or verification.get("media_id") != destination.story_container_id
            or not isinstance(verification.get("url"), str)
            or not verification.get("url")):
        return destination
    destination.story_ack_metadata = dict(destination.story_ack_metadata or {})
    destination.story_ack_metadata["verification"] = verification
    destination.story_external_state = "confirmed"
    destination.story_status = "published"
    destination.story_published_at = destination.story_acknowledged_at or now
    destination.story_expires_at = destination.story_published_at + STORY_EXPIRY
    destination.story_last_checked_at = now
    destination.status = "published"
    destination.error_code = destination.story_error_code = destination.story_error_detail = None
    destination.lease_owner = destination.lease_expires_at = destination.next_retry_at = None
    destination.completed_at = destination.updated_at = now
    post = db.scalar(select(Post).where(Post.id == destination.post_id, Post.owner_user_id == owner_user_id).with_for_update())
    if post is not None:
        post.status = "published"; post.facebook_status = "published"
    group = db.scalar(select(PublishingGroup).where(PublishingGroup.id == destination.group_id, PublishingGroup.owner_user_id == owner_user_id).with_for_update())
    if group is not None:
        group.completed_at = now; group.updated_at = now
    return destination
