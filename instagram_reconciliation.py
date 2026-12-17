from datetime import datetime, timezone

from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from instagram_business_credentials import (
    get_instagram_publishing_token,
    instagram_publishing_binding,
)
from instagram_credentials import InstagramCredentialError
from instagram_publishing import (
    get_account_media,
    get_reconciliation_media,
)
from models import InstagramVideoJob, Post
from instagram_video import matches as video_matches, now, utc


class InstagramReconciliationError(Exception):
    pass


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _verify_candidate(caption: str | None, started_at: datetime, media: dict) -> datetime:
    if (media.get("caption") or "") != (caption or ""):
        raise InstagramReconciliationError(
            "The confirmed Instagram media caption does not match the stored post."
        )

    return _media_timestamp(media, started_at)


def _media_timestamp(media: dict, started_at: datetime | None) -> datetime:
    timestamp = media.get("timestamp")
    if not isinstance(timestamp, str):
        raise InstagramReconciliationError(
            "A publish timestamp is unavailable; manual account review is required."
        )
    try:
        media_timestamp = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except ValueError:
        raise InstagramReconciliationError(
            "Instagram returned an invalid media timestamp."
        ) from None
    if started_at and _as_utc(media_timestamp) < _as_utc(started_at):
        raise InstagramReconciliationError(
            "The confirmed media predates this publish attempt."
        )
    return _as_utc(media_timestamp)


def _commit_reconciliation(db: Session) -> None:
    try:
        db.commit()
    except SQLAlchemyError:
        try:
            db.rollback()
        except SQLAlchemyError:
            raise InstagramReconciliationError(
                "Reconciliation commit and rollback failed; inspect database state."
            ) from None
        raise InstagramReconciliationError(
            "Reconciliation was not saved; the post remains blocked. "
            "Inspect its database state before retrying."
        ) from None


def _credentials(db: Session, owner_id: str, account_id: str):
    try:
        token = get_instagram_publishing_token(db, owner_id, account_id)
        binding = instagram_publishing_binding(db, owner_id, account_id) if token else None
    except InstagramCredentialError:
        raise InstagramReconciliationError("Instagram credentials are unavailable.") from None
    if not binding:
        raise InstagramReconciliationError("Instagram credentials are unavailable.")
    return token, binding


def reconcile_post(
    db: Session,
    post_id: int,
    expected_owner_user_id: str,
    graph_api_version: str,
    confirmed_media_id: str | None = None,
    operator_confirmed: bool = False,
) -> dict[str, str | int]:
    if not expected_owner_user_id:
        raise InstagramReconciliationError("Post not found.")
    scope = (Post.id == post_id, Post.owner_user_id == expected_owner_user_id)
    post = db.scalar(select(Post).where(*scope).execution_options(populate_existing=True))
    if post is None:
        raise InstagramReconciliationError("Post not found.")
    account_id = post.instagram_account_id
    if not account_id:
        raise InstagramReconciliationError("No Instagram account selected for this post.")
    if (post.platform or "").casefold() != "instagram":
        raise InstagramReconciliationError(
            "Only Instagram posts can be reconciled."
        )
    video = post.media_type in ("video", "reel")
    if not video and post.media_type != "image":
        raise InstagramReconciliationError("Unknown media type.")
    remote_type = "VIDEO" if video else "IMAGE"
    started_at = post.instagram_publish_started_at
    if video:
        job = db.get(InstagramVideoJob, post_id, populate_existing=True)
        if (not job or not video_matches(job, post)
                or job.state not in ("published", "reconciliation_required", "publishing")
                or (job.due_at and utc(job.due_at) > now())):
            raise InstagramReconciliationError("Video attempt is active or cannot be verified.")
        generation = job.generation
        # Meta can report PUBLISHED before a local publish call was recorded.
        # Only a verified, job-bound container permits operator recovery here.
        if (not started_at and job.state == "reconciliation_required"
                and job.error_code == "container_already_published" and job.container_id):
            started_at = job.created_at

    if post.instagram_media_id is not None:
        allowed_statuses = {
            "publishing",
            "reconciliation_required",
            "published",
            "failed",
        }
        if post.status not in allowed_statuses:
            raise InstagramReconciliationError(
                "A saved media ID can only be reconciled from a blocked or "
                "published state."
            )
        if confirmed_media_id not in (None, post.instagram_media_id):
            raise InstagramReconciliationError(
                "The supplied media ID does not match the saved Instagram media ID."
            )
        media_id = post.instagram_media_id
    else:
        if post.status not in {"publishing", "reconciliation_required"}:
            raise InstagramReconciliationError(
                "Only a blocked publish attempt without a media ID can be reconciled."
            )
        if not confirmed_media_id or not operator_confirmed:
            raise InstagramReconciliationError(
                "A human-confirmed Instagram media ID is required."
            )
        if started_at is None:
            raise InstagramReconciliationError(
                "No publish-attempt timestamp is saved; manual review is required."
            )

        media_id = confirmed_media_id

    if not isinstance(media_id, str) or not media_id.strip():
        raise InstagramReconciliationError("A valid Instagram media ID is required.")

    # Capture the original attempt before any remote reads. A later change
    # to the owner, target, attempt or recovery state must invalidate this write.
    claim = update(Post).where(
        *scope,
        Post.instagram_account_id == account_id,
        Post.platform == post.platform,
        Post.media_type == post.media_type,
        Post.media_asset_id == post.media_asset_id,
        Post.status == post.status,
        Post.instagram_status == post.instagram_status,
        Post.instagram_container_id == post.instagram_container_id,
        Post.instagram_publish_started_at == post.instagram_publish_started_at,
        Post.instagram_media_id == post.instagram_media_id,
        Post.instagram_permalink == post.instagram_permalink,
        Post.published_at == post.published_at,
        Post.caption == post.caption,
    )
    saved_id = post.instagram_media_id
    caption = post.caption
    previous_publication = post.published_at
    try:
        access_token, binding = _credentials(db, expected_owner_user_id, account_id)
    finally:
        # End the read transaction and release credential locks before Meta I/O.
        db.rollback()

    fields = {"reel": True} if video else {}
    if saved_id is None:
        items = get_account_media(access_token, account_id, graph_api_version, **fields)
        matches = [item for item in items if item.get("id") == media_id]
        if len(matches) != 1 or matches[0].get("media_type") != remote_type:
            raise InstagramReconciliationError("Confirmed media not found on this account.")
        candidate = matches[0]
        if video and candidate.get("media_product_type") != "REELS":
            raise InstagramReconciliationError("Confirmed media is not a Reel.")
        if "owner" in candidate and (
            not isinstance(candidate["owner"], dict)
            or candidate["owner"].get("id") != account_id
        ):
            raise InstagramReconciliationError("Confirmed media owner does not match.")
        published_at = _verify_candidate(caption, started_at, candidate)
        for other in items:
            if other is candidate or other.get("media_type") != remote_type:
                continue
            if (other.get("caption") or "") != (caption or ""):
                continue
            try:
                other_time = _media_timestamp(other, None)
            except InstagramReconciliationError:
                raise InstagramReconciliationError("Cannot rule out another matching item.") from None
            if other_time >= _as_utc(started_at):
                raise InstagramReconciliationError(
                    "Multiple videos match this publish attempt." if video
                    else "Multiple images match this publish attempt."
                )
        permalink = candidate.get("permalink")
    else:
        permalink = None

    if not permalink:
        media = get_reconciliation_media(access_token, media_id, graph_api_version, **fields)
        owner = media.get("owner")
        if (
            media.get("id") != media_id
            or media.get("media_type") != remote_type
            or (video and media.get("media_product_type") != "REELS")
            or not isinstance(owner, dict)
            or owner.get("id") != account_id
        ):
            raise InstagramReconciliationError("Cannot verify media ownership on this account.")
        published_at = previous_publication or _media_timestamp(media, started_at)
        permalink = media.get("permalink")
    if not isinstance(permalink, str) or not permalink.strip():
        raise InstagramReconciliationError("Instagram did not return a verified permalink.")

    claim = claim.values(
        status="published",
        instagram_status="published",
        instagram_media_id=media_id,
        instagram_permalink=permalink,
        published_at=previous_publication or published_at,
    )
    try:
        if video:
            job = db.get(InstagramVideoJob, post_id, with_for_update=True, populate_existing=True)
            if (not job or job.generation != generation or job.owner_user_id != expected_owner_user_id
                    or job.account_id != account_id or job.state not in (
                        "published", "publishing", "reconciliation_required"
                    )):
                raise InstagramReconciliationError("Video attempt changed during verification.")
            job.state = "published"
            job.error_code = job.capability_hash = job.due_at = None
            job.updated_at = now()
        if _credentials(db, expected_owner_user_id, account_id) != (access_token, binding):
            raise InstagramReconciliationError("Instagram credentials changed during verification.")
        result = db.execute(claim)
    except InstagramReconciliationError:
        db.rollback()
        raise
    except SQLAlchemyError:
        try:
            db.rollback()
        except SQLAlchemyError:
            raise InstagramReconciliationError(
                "Reconciliation could not be saved; inspect the database state."
            ) from None
        raise InstagramReconciliationError(
            "Reconciliation could not be saved; inspect the database state."
        ) from None
    if result.rowcount != 1:
        db.rollback()
        raise InstagramReconciliationError(
            "Post state changed during reconciliation; inspect it before retrying."
        )
    _commit_reconciliation(db)
    return {
        "post_id": post_id,
        "status": "published",
        "instagram_media_id": media_id,
        "permalink": permalink,
    }
