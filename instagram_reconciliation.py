from datetime import datetime, timezone

from sqlalchemy import update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from instagram_publishing import (
    InstagramPublishingError,
    get_account_media,
    get_media_permalink,
)
from models import Post


class InstagramReconciliationError(Exception):
    pass


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _verify_candidate(post: Post, media: dict) -> None:
    if (media.get("caption") or "") != (post.caption or ""):
        raise InstagramReconciliationError(
            "The confirmed Instagram media caption does not match the stored post."
        )

    timestamp = media.get("timestamp")
    if not isinstance(timestamp, str) or post.instagram_publish_started_at is None:
        raise InstagramReconciliationError(
            "A publish timestamp is unavailable; manual account review is required."
        )
    try:
        media_timestamp = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except ValueError:
        raise InstagramReconciliationError(
            "Instagram returned an invalid media timestamp."
        ) from None
    if _as_utc(media_timestamp) < _as_utc(post.instagram_publish_started_at):
        raise InstagramReconciliationError(
            "The confirmed media predates this publish attempt."
        )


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


def reconcile_post(
    db: Session,
    post_id: int,
    expected_owner_user_id: str,
    access_token: str,
    instagram_user_id: str,
    graph_api_version: str,
    confirmed_media_id: str | None = None,
    operator_confirmed: bool = False,
) -> dict[str, str | int]:
    post = db.get(Post, post_id)
    if (
        post is None
        or not expected_owner_user_id
        or post.owner_user_id != expected_owner_user_id
    ):
        raise InstagramReconciliationError("Post not found.")
    if (post.platform or "").casefold() != "instagram":
        raise InstagramReconciliationError(
            "Only Instagram posts can be reconciled."
        )
    if (post.media_type or "unknown").casefold() != "image":
        raise InstagramReconciliationError(
            "Only verified image posts can be reconciled while video and Reel "
            "publishing are disabled."
        )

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
        permalink = post.instagram_permalink
        if not permalink:
            permalink = get_media_permalink(
                access_token,
                media_id,
                graph_api_version,
            )
        claim = (
            update(Post)
            .where(
                Post.id == post_id,
                Post.owner_user_id == expected_owner_user_id,
                Post.instagram_media_id == media_id,
                Post.status.in_(allowed_statuses),
            )
            .values(status="published", instagram_permalink=permalink)
        )
    else:
        if post.status not in {"publishing", "reconciliation_required"}:
            raise InstagramReconciliationError(
                "Only a blocked publish attempt without a media ID can be reconciled."
            )
        if not confirmed_media_id or not operator_confirmed:
            raise InstagramReconciliationError(
                "A human-confirmed Instagram media ID is required."
            )
        if post.instagram_publish_started_at is None:
            raise InstagramReconciliationError(
                "No publish-attempt timestamp is saved; manual review is required."
            )

        media_items = get_account_media(
            access_token,
            instagram_user_id,
            graph_api_version,
        )
        candidate = next(
            (
                item
                for item in media_items
                if item.get("id") == confirmed_media_id
            ),
            None,
        )
        if candidate is None:
            raise InstagramReconciliationError(
                "The confirmed media ID was not found in this Instagram account's media."
            )
        _verify_candidate(post, candidate)
        permalink = candidate.get("permalink")
        if not isinstance(permalink, str) or not permalink:
            permalink = get_media_permalink(
                access_token,
                confirmed_media_id,
                graph_api_version,
            )
        media_id = confirmed_media_id
        claim = (
            update(Post)
            .where(
                Post.id == post_id,
                Post.owner_user_id == expected_owner_user_id,
                Post.status.in_({"publishing", "reconciliation_required"}),
                Post.instagram_media_id.is_(None),
            )
            .values(
                status="published",
                instagram_media_id=media_id,
                instagram_permalink=permalink,
            )
        )

    try:
        result = db.execute(claim)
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
