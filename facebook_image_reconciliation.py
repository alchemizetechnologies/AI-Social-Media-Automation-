"""Operator-only reconciliation for independently verified Facebook images."""
from datetime import datetime, timezone
from hashlib import sha256
from urllib.parse import urlparse

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from models import (FacebookImageReconciliationAudit as Audit, InstagramAutoSyncItem,
                    Post, PublishingDestination as Destination, PublishingGroup as Group)


class ImageReconciliationError(Exception):
    pass


def _utc(value):
    return value.replace(tzinfo=timezone.utc) if value and value.tzinfo is None else value.astimezone(timezone.utc) if value else None


def _valid_url(value):
    parsed = urlparse(value or "")
    return parsed.scheme == "https" and bool(parsed.netloc) and not parsed.query


def evidence_hash(evidence):
    fields = ("post_id", "photo_id", "facebook_post_id", "page_id", "caption", "published_at", "permalink")
    return sha256("\x1f".join(str(evidence.get(field, "")) for field in fields).encode()).hexdigest()


def reconcile_image(db, *, owner_id, post_id, group_id, destination_id, evidence, operator_label, operator_confirmed):
    if not operator_confirmed or not operator_label or not operator_label.strip():
        raise ImageReconciliationError("Explicit operator confirmation and label are required.")
    required = ("post_id", "photo_id", "facebook_post_id", "page_id", "caption", "published_at", "permalink")
    if any(not evidence.get(field) for field in required):
        raise ImageReconciliationError("Complete Meta image evidence is required.")
    if str(evidence["post_id"]) != str(evidence["facebook_post_id"]):
        raise ImageReconciliationError("Post evidence ID does not match Facebook post ID.")
    if str(evidence["page_id"]) != str(evidence["facebook_post_id"]).split("_", 1)[0]:
        raise ImageReconciliationError("Facebook Page binding does not match remote post ID.")
    if not evidence.get("is_published") or not _valid_url(evidence["permalink"]):
        raise ImageReconciliationError("Evidence must be a published object with a safe permalink.")
    try:
        published_at = datetime.fromisoformat(str(evidence["published_at"]).replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        raise ImageReconciliationError("Invalid publication timestamp.") from None

    post = db.scalar(select(Post).where(Post.id == post_id, Post.owner_user_id == owner_id).with_for_update())
    group = db.scalar(select(Group).where(Group.id == group_id, Group.owner_user_id == owner_id).with_for_update())
    destination = db.scalar(select(Destination).where(Destination.id == destination_id, Destination.group_id == group_id, Destination.post_id == post_id, Destination.owner_user_id == owner_id).with_for_update())
    if not post or not group or not destination:
        raise ImageReconciliationError("Owner-scoped publishing binding not found.")
    if post.platform != "facebook" or post.media_type != "image" or destination.platform != "facebook" or destination.media_type != "image":
        raise ImageReconciliationError("Binding is not a Facebook image publication.")
    if post.facebook_page_id != evidence["page_id"] or destination.facebook_page_id != evidence["page_id"]:
        raise ImageReconciliationError("Page binding mismatch.")
    if post.caption != group.caption or post.caption != evidence["caption"]:
        raise ImageReconciliationError("Caption mismatch.")
    existing = db.scalar(select(Audit).where(Audit.post_id == post_id, Audit.facebook_post_id == evidence["facebook_post_id"]))
    if existing:
        return {"post_id": post_id, "facebook_post_id": existing.facebook_post_id, "idempotent": True}
    if post.status != "reconciliation_required" or destination.status != "reconciliation_required":
        raise ImageReconciliationError("Publication is not an uncertain reconciliation outcome.")
    if destination.lease_owner or destination.lease_expires_at:
        raise ImageReconciliationError("Active lease prevents reconciliation.")
    if post.facebook_post_id and post.facebook_post_id != evidence["facebook_post_id"]:
        raise ImageReconciliationError("Conflicting Facebook post ID.")
    conflict = db.scalar(select(Post.id).where(Post.owner_user_id == owner_id, Post.facebook_post_id == evidence["facebook_post_id"], Post.id != post_id))
    if conflict:
        raise ImageReconciliationError("Remote Facebook post ID is already bound to another post.")
    now = datetime.now(timezone.utc)
    post.facebook_post_id = evidence["facebook_post_id"]
    post.facebook_permalink = evidence["permalink"]
    post.status = post.facebook_status = "published"
    post.published_at = post.published_at or published_at
    destination.status = "published"
    destination.error_code = None
    destination.completed_at = now
    item = db.scalar(select(InstagramAutoSyncItem).where(InstagramAutoSyncItem.publishing_group_id == group_id, InstagramAutoSyncItem.owner_user_id == owner_id).with_for_update())
    if item:
        item.status, item.reason = "published", None
    if not db.scalar(select(Destination.id).where(Destination.group_id == group_id, Destination.status.not_in(("published", "failed", "cancelled")))):
        group.completed_at = group.completed_at or now
    db.add(Audit(post_id=post_id, publishing_group_id=group_id, facebook_post_id=evidence["facebook_post_id"], facebook_photo_id=evidence["photo_id"], permalink=evidence["permalink"], caption=evidence["caption"], published_at=published_at, evidence_hash=evidence_hash(evidence), operator_label=operator_label.strip(), database_operator=str(owner_id)))
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise ImageReconciliationError("Concurrent or repeated reconciliation detected.") from None
    return {"post_id": post_id, "facebook_post_id": evidence["facebook_post_id"], "idempotent": False}
