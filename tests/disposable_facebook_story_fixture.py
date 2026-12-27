"""Reusable PostgreSQL fixture for scheduler-eligible Facebook Image Stories.

This module creates records only; it never calls a provider or scheduler
worker.  Callers supply a SQLAlchemy Session bound to a disposable database.
"""
from datetime import datetime, timedelta, timezone
from uuid import uuid4
from sqlalchemy import select

from disposable_auth_fixture import create_synthetic_session
from models import (FacebookPageCredential, FacebookStoryEligibilityEvidence,
                    MediaAsset, Post, PublishingDestination, PublishingGroup)


def create_facebook_story_fixture(db, *, scheduled_at=None, owner_id=None, page_id=None):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    scheduled_at = scheduled_at or now - timedelta(minutes=1)
    session = create_synthetic_session(db, owner_id=owner_id)
    owner = session["owner_id"]
    page_id = page_id or ("page-synthetic-" + uuid4().hex[:16])
    credential = FacebookPageCredential(
        internal_user_id=owner, page_id=page_id, is_active=True,
        encrypted_access_token=b"synthetic-page-token", encryption_key_version=1,
    )
    db.add(credential)
    db.flush()
    db.add(FacebookStoryEligibilityEvidence(
        internal_user_id=owner, page_credential_id=credential.id, page_id=page_id,
        credential_key_version=1, pages_show_list="granted",
        pages_read_engagement="granted", pages_manage_posts="granted",
        pages_read_user_content="granted", verified_tasks="CREATE_CONTENT,MANAGE",
        verified_at=now, expires_at=now + timedelta(hours=1), provenance="synthetic-test",
    ))
    asset_id = str(uuid4())
    storage_key = uuid4().hex + ".jpg"
    db.add(MediaAsset(
        id=asset_id, owner_user_id=owner, storage_key=storage_key,
        media_type="image", mime_type="image/jpeg", file_size=4,
        sha256_hex="a" * 64,
    ))
    db.flush()
    post = Post(
        owner_user_id=owner, user_id=session["subject"], user_name="Synthetic Test User",
        facebook_page_id=page_id, media_asset_id=asset_id, media_type="image",
        media_url="https://media.example.com/" + storage_key, platform="facebook",
        content_intent="story", status="scheduled", facebook_status="scheduled",
        caption="Synthetic Facebook Story",
    )
    db.add(post)
    db.flush()
    group_id = str(uuid4())
    group = PublishingGroup(
        id=group_id, owner_user_id=owner, idempotency_key="story-" + uuid4().hex,
        request_hash="b" * 64, caption="Synthetic Facebook Story",
        media_asset_id=asset_id, media_type="image", content_intent="story",
        scheduled_at=scheduled_at, created_at=now, updated_at=now,
    )
    db.add(group)
    db.flush()
    destination_id = str(uuid4())
    destination = PublishingDestination(
        id=destination_id, group_id=group_id, post_id=post.id, owner_user_id=owner,
        media_asset_id=asset_id, media_type="image", platform="facebook",
        facebook_page_id=page_id, status="pending", content_intent="story",
        story_media_kind="image", created_at=now, updated_at=now,
    )
    db.add(destination)
    db.flush()
    return {
        "session": session, "credential": credential, "evidence": db.scalar(
            select(FacebookStoryEligibilityEvidence).where(
                FacebookStoryEligibilityEvidence.page_credential_id == credential.id)),
        "asset": db.get(MediaAsset, asset_id), "post": post, "group": group,
        "destination": destination, "owner_id": owner, "page_id": page_id,
    }
