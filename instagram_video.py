"""Durable Instagram Reels queue. Only the explicit worker invokes Meta."""

import argparse
import hashlib
import json
import os
import re
import secrets
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

import instagram_publishing as graph
from database import SessionLocal
from facebook_video_delivery import (
    FacebookVideoDeliveryConfigurationError,
    FacebookVideoDeliveryFileError,
    VideoSnapshotCapacityError,
    open_verified_video_snapshot,
)
from instagram_business_credentials import get_instagram_publishing_token, instagram_publishing_binding
from instagram_credentials import InstagramCredentialError
from media_storage import MAX_REEL_BYTES, MAX_VIDEO_BYTES, MediaStorageConfigurationError, _public_media_base_url
from models import InstagramVideoJob as Job, MediaAsset, Post, PublishingDestination
from publishing import is_managed


DELIVERY_PATH = "/media/instagram-video/deliver.mp4"
LEASE = timedelta(minutes=3)
TTL = timedelta(minutes=30)
POLL = timedelta(seconds=60)


class VideoError(Exception):
    """Only fixed, public error codes may be persisted."""


def now():
    return datetime.now(timezone.utc)


def utc(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _asset(db, post):
    if (post.platform != "instagram" or post.media_type not in ("video", "reel")
            or not post.instagram_account_id or not post.media_asset_id):
        raise VideoError("instagram_video_target_required")
    asset = db.scalar(select(MediaAsset).filter(
        MediaAsset.id == post.media_asset_id,
        MediaAsset.owner_user_id == post.owner_user_id,
        MediaAsset.media_type.in_(("video", "reel")),
        MediaAsset.mime_type == "video/mp4",
    ).execution_options(populate_existing=True))
    limit = MAX_REEL_BYTES if post.media_type == "reel" else MAX_VIDEO_BYTES
    if (asset is None or not 0 < asset.file_size <= limit
            or not re.fullmatch(r"[a-f0-9]{32}\.mp4", asset.storage_key)):
        raise VideoError("invalid_video_asset")
    return asset


def _authorize(db, post, job=None):
    asset = _asset(db, post)
    args = (db, post.owner_user_id, post.instagram_account_id)
    try:
        token = get_instagram_publishing_token(*args)
        identity = instagram_publishing_binding(*args) if token else None
    except InstagramCredentialError:
        raise VideoError("instagram_credentials_unavailable") from None
    if not identity:
        raise VideoError("instagram_credentials_unavailable")
    account, updated, connection, version = identity
    binding = _digest(json.dumps([
        post.id, post.owner_user_id, post.instagram_account_id, post.caption,
        account, utc(updated).isoformat(), connection, version,
        asset.id, asset.storage_key, asset.sha256_hex, asset.file_size, asset.media_type,
    ]))
    if job and (not matches(job, post) or job.binding != binding):
        raise VideoError("instagram_binding_changed")
    return token, asset, binding


def matches(job, post):
    return (
        post is not None and job.owner_user_id == post.owner_user_id
        and job.account_id == post.instagram_account_id and job.asset_id == post.media_asset_id
        and post.platform == "instagram" and job.media_type == post.media_type
        and job.container_id == post.instagram_container_id
    )


def _transition(job, post, state, error=None, delay=None):
    job.updated_at = now()
    job.state = state
    job.error_code = error
    job.due_at = job.updated_at + delay if delay is not None else None
    if state not in ("creating", "processing"):
        job.capability_hash = None
    if matches(job, post):
        post.status = post.instagram_status = state


def enqueue(db, owner, post_id):
    # Workers and retries take locks in job -> post -> credential order.
    job = db.scalar(select(Job).filter_by(post_id=post_id, owner_user_id=owner).with_for_update())
    post = db.scalar(select(Post).filter_by(id=post_id, owner_user_id=owner).with_for_update())
    if post is None:
        raise VideoError("post_not_found")
    if is_managed(db, post_id):
        raise VideoError("managed_by_publishing_group")
    return prepare_job(db, post, owner, job)


def prepare_job(db, post, owner, job=None):
    if not owner or post.owner_user_id != owner:
        raise VideoError("post_not_found")
    if post.instagram_publish_started_at is not None or post.instagram_media_id is not None:
        raise VideoError("publish_already_attempted")
    if job:
        if (not matches(job, post) or job.state != "failed"
                or post.status != "failed" or post.instagram_status != "failed"):
            raise VideoError("video_already_queued_or_blocked")
    elif (post.status != "pending" or post.instagram_status not in (None, "pending")
          or post.instagram_container_id is not None):
        raise VideoError("post_not_pending")
    _, asset, binding = _authorize(db, post)
    if not job:
        job = Job(post_id=post.id, owner_user_id=owner, account_id=post.instagram_account_id,
                  asset_id=asset.id, media_type=post.media_type, generation=0)
        db.add(job)
    # An explicit pre-publication retry always creates a fresh bound container.
    job.binding = binding
    job.generation += 1
    job.created_at = now()
    job.container_id = post.instagram_container_id = None
    job.expires_at = None
    _transition(job, post, "queued", delay=timedelta())
    db.flush()
    return job


def status(job, post):
    if not job or not matches(job, post):
        raise VideoError("video_job_not_found")
    return dict(post_id=post.id, state=job.state, instagram_status=post.instagram_status,
                instagram_media_id=post.instagram_media_id, permalink=post.instagram_permalink,
                published_at=post.published_at, updated_at=job.updated_at,
                error_code=job.error_code, retry_allowed=job.state == "failed"
                and post.instagram_publish_started_at is None and post.instagram_media_id is None)


def delivery_asset(db, capability):
    if not re.fullmatch("[0-9a-f]{64}", capability or ""):
        raise VideoError("unavailable")
    job = db.scalar(select(Job).where(
        Job.capability_hash == _digest(capability), Job.expires_at > now(),
        Job.state.in_(("creating", "processing")),
    ))
    post = db.get(Post, job.post_id) if job else None
    if (not job or not matches(job, post) or post.status != job.state
            or post.instagram_status != job.state or post.instagram_publish_started_at
            or post.instagram_media_id):
        raise VideoError("unavailable")
    _, asset, _ = _authorize(db, post, job)
    db.expunge(asset)
    db.rollback()
    return asset


def _check_mp4(asset):
    # The shared snapshot checks signature, file identity, size and SHA-256.
    # Walk bounded ISO BMFF boxes without loading the video into memory.
    snapshot = open_verified_video_snapshot(asset)
    stream = snapshot.stream
    budget = 4096

    def boxes(start, end):
        nonlocal budget
        while start < end:
            budget -= 1
            if budget < 0 or end - start < 8:
                raise VideoError("invalid_mp4")
            stream.seek(start)
            size = int.from_bytes(stream.read(4), "big")
            kind = stream.read(4)
            header = 8
            if size == 1:
                size = int.from_bytes(stream.read(8), "big")
                header = 16
            elif size == 0:
                size = end - start
            if size < header or start + size > end:
                raise VideoError("invalid_mp4")
            yield kind, start + header, start + size
            start += size

    def children(parents, kind):
        return [(a, b) for start, end in parents for key, a, b in boxes(start, end) if key == kind]

    def integer(offset, count, end):
        if offset + count > end:
            raise VideoError("invalid_mp4")
        stream.seek(offset)
        return int.from_bytes(stream.read(count), "big")

    def check_timing(media, tables):
        headers = children(media, b"mdhd")
        samples = children(tables, b"stts")
        if len(headers) != 1 or len(samples) != 1:
            raise VideoError("invalid_mp4")
        a, b = headers[0]
        version = integer(a, 1, b)
        if version not in (0, 1):
            raise VideoError("invalid_mp4")
        scale = integer(a + (20 if version else 12), 4, b)
        a, b = samples[0]
        count = integer(a + 4, 4, b)
        if not scale or not 1 <= count <= 100000 or b - a != 8 + count * 8:
            raise VideoError("invalid_mp4")
        frames = ticks = 0
        for i in range(count):
            n = integer(a + 8 + i * 8, 4, b)
            delta = integer(a + 12 + i * 8, 4, b)
            frames += n
            ticks += n * delta
        if not 3 * scale <= ticks <= 900 * scale:
            raise VideoError("invalid_video_duration")
        if not 23 * ticks <= frames * scale <= 60 * ticks:
            raise VideoError("unsupported_video_frame_rate")

    try:
        root = [(0, asset.file_size)]
        if not any(b > a for a, b in children(root, b"mdat")):
            raise VideoError("missing_media_data")
        tracks = children(children(root, b"moov"), b"trak")
        found = False
        for track in tracks:
            media = children([track], b"mdia")
            for start, end in children(media, b"hdlr"):
                stream.seek(start + 8)
                if end - start < 12 or stream.read(4) != b"vide":
                    continue
                tables = children(children(media, b"minf"), b"stbl")
                check_timing(media, tables)
                for a, b in children(tables, b"stsd"):
                    for codec, first, last in boxes(a + 8, b):
                        if (found or codec not in (b"avc1", b"avc3", b"hvc1", b"hev1")
                                or last - first < 78):
                            raise VideoError("unsupported_mp4_video_track")
                        if not 0 < integer(first + 24, 2, last) <= 1920 or not integer(first + 26, 2, last):
                            raise VideoError("unsupported_video_dimensions")
                        found = True
        if not found:
            raise VideoError("unsupported_mp4_video_track")
    finally:
        snapshot.close()


def _claim(db):
    controlled = os.getenv("PUBLISHING_SCHEDULER_CONTROLLED", "0").casefold() in {"1", "true", "yes"}
    allowed = {v.strip() for v in os.getenv("PUBLISHING_SCHEDULER_DESTINATIONS", "").split(",") if v.strip()}
    destination_scope = (PublishingDestination.id.in_(allowed) if allowed else False) if controlled else True
    criteria = [Job.state.in_(("queued", "creating", "processing", "publishing")), Job.due_at <= now()]
    if controlled:
        criteria.append(select(PublishingDestination.id).where(
            PublishingDestination.post_id == Job.post_id,
            PublishingDestination.owner_user_id == Job.owner_user_id,
            destination_scope,
        ).exists())
    job = db.scalar(select(Job).where(*criteria)
                    .order_by(Job.due_at, Job.post_id).limit(1).with_for_update(skip_locked=True))
    if job is None:
        return None
    post = db.get(Post, job.post_id, with_for_update=True)
    if job.state == "publishing" or post.instagram_publish_started_at or post.instagram_media_id:
        _transition(job, post, "reconciliation_required", "publish_outcome_unknown")
        return False
    if job.state == "creating":
        _transition(job, post, "failed", "creation_lease_expired")
        return False
    if post.status != job.state or post.instagram_status != job.state or not matches(job, post):
        _transition(job, None, "failed", "post_changed")
        return False
    if job.expires_at and utc(job.expires_at) <= now():
        _transition(job, post, "failed", "processing_timeout")
        return False
    try:
        token, asset, _ = _authorize(db, post, job)
    except VideoError as exc:
        _transition(job, post, "failed", str(exc))
        return False
    job.generation += 1
    cap = None
    if job.state == "queued":
        cap = secrets.token_hex(32)
        job.capability_hash = _digest(cap)
        job.expires_at = now() + TTL
        _transition(job, post, "creating", delay=LEASE)
    else:
        job.due_at = now() + LEASE
    db.expunge(asset)
    return (job.post_id, job.generation, token, asset, job.account_id, post.caption or "",
            job.media_type, cap, job.container_id)


def _locked(db, post_id, generation):
    job = db.get(Job, post_id, with_for_update=True)
    if not job or job.generation != generation or not job.due_at or utc(job.due_at) <= now():
        return None, None
    post = db.get(Post, post_id, with_for_update=True)
    if (not matches(job, post) or post.status != job.state or post.instagram_status != job.state
            or post.instagram_media_id or bool(post.instagram_publish_started_at) != (job.state == "publishing")):
        return None, None
    return job, post


def run_once(factory=SessionLocal):
    """Claim one due operation. No DB transaction spans file validation or HTTP."""
    with factory.begin() as db:
        work = _claim(db)
    if not work:
        return work is not None
    post_id, generation, token, asset, account, caption, kind, cap, container = work
    try:
        version = graph.get_instagram_graph_api_version()
        if cap:
            _check_mp4(asset)
            url = _public_media_base_url() + DELIVERY_PATH + "?cap=" + cap
            container = graph.create_video_container(token, account, url, caption, kind, version)
            result = "IN_PROGRESS"
        else:
            result = graph.get_video_container_status(token, container, version)
    except VideoError as exc:
        result = str(exc)
    except (graph.InstagramTransportError, VideoSnapshotCapacityError):
        result = "creation_unavailable" if cap else "IN_PROGRESS"
    except (graph.InstagramPublishingError, graph.InstagramInputError, graph.InstagramConfigurationError,
            FacebookVideoDeliveryFileError, FacebookVideoDeliveryConfigurationError,
            MediaStorageConfigurationError, OSError):
        result = "video_processing_failed"

    with factory.begin() as db:
        job, post = _locked(db, post_id, generation)
        if not job:
            return True
        if result == "PUBLISHED":
            _transition(job, post, "reconciliation_required", "container_already_published")
            return True
        if result not in ("FINISHED", "IN_PROGRESS"):
            allowed = ("invalid_mp4", "missing_media_data", "unsupported_mp4_video_track",
                       "unsupported_video_dimensions", "invalid_video_duration", "unsupported_video_frame_rate",
                       "creation_unavailable", "video_processing_failed")
            _transition(job, post, "failed", result if result in allowed else "container_rejected")
            return True
        if utc(job.expires_at) <= now():
            _transition(job, post, "failed", "processing_timeout")
            return True
        try:
            current, _, _ = _authorize(db, post, job)
            if current != token:
                raise VideoError("instagram_credentials_changed")
        except VideoError as exc:
            _transition(job, post, "failed", str(exc))
            return True
        if cap:
            job.container_id = post.instagram_container_id = container
        if result == "IN_PROGRESS":
            _transition(job, post, "processing", delay=POLL)
            return True
        # Commit the irreversible attempt before issuing the only publish call.
        post.instagram_publish_started_at = now()
        _transition(job, post, "publishing", delay=LEASE)

    try:
        media_id = graph.publish_container(token, account, container, version)
    except graph.InstagramPublishingError:
        media_id = None
    with factory.begin() as db:
        job, post = _locked(db, post_id, generation)
        if not job:
            return True
        try:
            current, _, _ = _authorize(db, post, job)
        except VideoError:
            current = None
        if not media_id or current != token:
            _transition(job, post, "reconciliation_required", "publish_outcome_unknown")
            return True
        post.instagram_media_id = media_id
        post.published_at = now()
        _transition(job, post, "published", "permalink_recovery_required")
    try:
        link = graph.get_media_permalink(token, media_id, version)
    except graph.InstagramPublishingError:
        return True
    with factory.begin() as db:
        job = db.get(Job, post_id, with_for_update=True)
        post = db.get(Post, post_id, with_for_update=True)
        if (job.generation == generation and job.state == "published" and matches(job, post)
                and post.instagram_media_id == media_id and not post.instagram_permalink):
            try:
                _authorize(db, post, job)
            except VideoError:
                return True
            post.instagram_permalink = link
            _transition(job, post, "published")
    return True


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Process queued Instagram videos")
    parser.add_argument("--run", action="store_true", required=True)
    parser.parse_args()
    while True:
        try:
            if not run_once():
                time.sleep(2)
        except SQLAlchemyError:
            print("Instagram worker database operation failed. Inspect job status.", flush=True)
            time.sleep(5)
