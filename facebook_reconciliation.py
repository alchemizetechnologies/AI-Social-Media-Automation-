from datetime import datetime

from sqlalchemy import update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from models import FacebookRetryRecoveryRecord, Post


class FacebookReconciliationError(Exception):
    pass


def authorize_failed_facebook_retry(
    db: Session,
    post_id: int,
    operator_name: str,
    operator_confirmed: bool,
) -> datetime:
    if not operator_confirmed:
        raise FacebookReconciliationError(
            "Explicit confirmation that the Facebook post is absent is required."
        )
    if not operator_name.strip():
        raise FacebookReconciliationError("An operator name is required.")

    post = db.get(Post, post_id)
    if (
        post is None
        or (post.platform or "").casefold() != "instagram"
        or post.status != "published"
        or (post.media_type or "").casefold() != "image"
        or post.instagram_media_id is None
        or post.facebook_status != "failed"
        or post.facebook_post_id is not None
        or post.facebook_publish_started_at is None
    ):
        raise FacebookReconciliationError(
            "Post state is not eligible for confirmed Facebook retry recovery."
        )

    prior_attempt = post.facebook_publish_started_at
    recovery_claim = (
        update(Post)
        .where(
            Post.id == post_id,
            Post.platform == "instagram",
            Post.status == "published",
            Post.media_type == "image",
            Post.instagram_media_id == post.instagram_media_id,
            Post.instagram_media_id.is_not(None),
            Post.facebook_status == "failed",
            Post.facebook_post_id.is_(None),
            Post.facebook_publish_started_at == prior_attempt,
        )
        .values(facebook_publish_started_at=None)
    )

    try:
        result = db.execute(recovery_claim)
        if result.rowcount != 1:
            db.rollback()
            raise FacebookReconciliationError(
                "Post state changed during recovery; no retry was authorized."
            )
        db.add(
            FacebookRetryRecoveryRecord(
                post_id=post_id,
                prior_facebook_publish_started_at=prior_attempt,
                operator_name=operator_name.strip(),
            )
        )
        db.commit()
    except SQLAlchemyError:
        try:
            db.rollback()
        except SQLAlchemyError:
            raise FacebookReconciliationError(
                "Recovery commit and rollback failed; inspect the post state."
            ) from None
        raise FacebookReconciliationError(
            "Recovery was not saved; the post remains blocked. Inspect its state."
        ) from None

    return prior_attempt
