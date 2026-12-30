"""Opt-in Facebook Page Reel worker. One leased network phase per cycle."""
import argparse
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import logging
import os
import re
import signal
from threading import Event
from uuid import uuid4

from sqlalchemy import func, or_, select
from sqlalchemy.exc import SQLAlchemyError

from database import SessionLocal
from facebook_credentials import FacebookCredentialError, get_facebook_page_access_token
from facebook_publishing import FacebookConfigurationError, get_facebook_graph_api_version
from facebook_reel_api import PageReels, ReelError
from models import (FacebookPageCredential, FacebookReelJob as Job, MediaAsset, Post,
                    PublishingDestination as Destination, PublishingGroup as Group)
from media_resource_limits import media_inspection_slot
from publishing import MAX_ATTEMPTS, _utc, database_now
import reel_compatibility as media

LEASE = timedelta(minutes=5)
WINDOW = timedelta(hours=1)
REVIEW = "reconciliation_required"
ACTIVE = ("queued", "initializing", "uploading", "publishing", "verifying")
log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Work:
    post_id: int
    owner: str
    worker: str
    generation: int
    operation: str
    remote: str | None
    url: str | None
    offset: int
    caption: str = field(repr=False)
    asset: MediaAsset = field(repr=False)
    api: PageReels = field(repr=False)


def _resources(db, job, now):
    post = db.scalar(select(Post).filter_by(
        id=job.post_id, owner_user_id=job.owner_user_id, facebook_page_id=job.facebook_page_id,
        platform="facebook", media_type="reel", media_asset_id=job.media_asset_id,
    ).with_for_update())
    asset = db.scalar(select(MediaAsset).where(
        MediaAsset.id == job.media_asset_id,
        MediaAsset.owner_user_id == job.owner_user_id,
        MediaAsset.media_type.in_(("video", "reel")),
        MediaAsset.mime_type == "video/mp4",
    ))
    group = db.scalar(select(Group).join(Destination, Destination.group_id == Group.id).where(
        Destination.post_id == job.post_id, Destination.owner_user_id == job.owner_user_id,
        Destination.status.in_(("submitted", REVIEW)), Group.owner_user_id == job.owner_user_id,
        Group.cancelled_at.is_(None), Group.completed_at.is_(None), Group.scheduled_at <= now))
    if (not group or not post or not asset or post.caption != group.caption
            or not re.fullmatch(r"[a-f0-9]{32}\.mp4", asset.storage_key)
            or not 0 < asset.file_size <= media.MAX_REEL_BYTES
            or post.status not in ("queued", "publishing", REVIEW)
            or post.facebook_status != post.status or post.instagram_account_id
            or post.facebook_post_id or post.facebook_video_id or post.published_at
            or _utc(post.facebook_publish_started_at) != _utc(job.publish_started_at)):
        raise ReelError("binding_changed")
    if not job.publish_started_at:
        from instagram_sync_dispatch import authorized
        if not authorized(db, group, post, now):
            raise ReelError("authorization_required")
    return post, asset


def _credentials(db, job, post, asset, now):
    page = db.scalar(select(FacebookPageCredential).filter_by(
        internal_user_id=job.owner_user_id, page_id=job.facebook_page_id,
        is_active=True).with_for_update().execution_options(populate_existing=True))
    if not page or not page.encrypted_access_token or (
            page.token_expires_at and _utc(page.token_expires_at) <= now):
        raise ReelError("authorization_required")
    try:
        token = get_facebook_page_access_token(db, job.owner_user_id, job.facebook_page_id)
        version = get_facebook_graph_api_version()
    except (FacebookCredentialError, FacebookConfigurationError):
        raise ReelError("authorization_required") from None
    if not token:
        raise ReelError("authorization_required")
    content = sha256(json.dumps([
        job.post_id, job.owner_user_id, job.facebook_page_id, asset.id, asset.storage_key,
        asset.file_size, asset.sha256_hex, post.caption,
    ]).encode()).hexdigest()
    if job.content_binding and job.content_binding != content:
        raise ReelError("binding_changed")
    job.content_binding = content
    binding = sha256(json.dumps([
        page.id, page.encryption_key_version, sha256(page.encrypted_access_token).hexdigest(), version,
    ]).encode()).hexdigest()
    if job.credential_binding and job.credential_binding != binding:
        raise ReelError("authorization_required")
    job.credential_binding = binding
    return PageReels(job.facebook_page_id, token, version)


def _release(job, now, state, delay=None, code=None):
    job.state, job.error_code, job.updated_at = state, code, now
    job.due_at = now + timedelta(seconds=delay) if delay is not None else None
    job.lease_owner = job.lease_expires_at = None


def _fail(job, now, error):
    marked = job.publish_started_at is not None
    if error.transient and job.attempt_count < MAX_ATTEMPTS and now < _utc(job.deadline_at):
        _release(job, now, "verifying" if marked else job.state,
                 15 * 2 ** max(0, job.attempt_count - 1), error.code)
    elif marked or error.code in ("binding_changed", "publication_unverified"):
        _release(job, now, REVIEW, code="publish_outcome_unknown")
    else:
        _release(job, now, "failed", code=error.code)


def _operation(job, size):
    if job.publish_started_at:
        return "verify"
    if not job.remote_reel_id:
        return "start"
    if job.upload_started_at and job.uploaded_bytes == size:
        return "finish"
    return "status" if job.upload_started_at else "upload"


def _page_limit(db, page, now):
    # Serialize final-attempt reservations across owners of the same Page.
    if db.get_bind().dialect.name == "postgresql":
        db.execute(select(func.pg_advisory_xact_lock(func.hashtext("reel:" + page))))
    dates = db.scalars(select(Job.publish_started_at).where(
        Job.facebook_page_id == page, Job.publish_started_at > now - timedelta(days=1)
    ).order_by(Job.publish_started_at.desc()).limit(30)).all()
    return _utc(dates[-1]) + timedelta(days=1) if len(dates) == 30 else None


def _claim(db, worker):
    now = database_now(db)
    criteria = [
        Job.state.in_(ACTIVE), Job.due_at <= now,
        or_(Job.lease_expires_at.is_(None), Job.lease_expires_at <= now),
    ]
    if os.getenv("PUBLISHING_SCHEDULER_CONTROLLED", "0").casefold() in {"1", "true", "yes"}:
        allowed = {v.strip() for v in os.getenv("PUBLISHING_SCHEDULER_DESTINATIONS", "").split(",") if v.strip()}
        criteria.append(select(Destination.id).where(
            Destination.post_id == Job.post_id,
            Destination.owner_user_id == Job.owner_user_id,
            Destination.platform == "facebook",
            Destination.media_type == "reel",
            Destination.id.in_(allowed) if allowed else False,
        ).exists())
    job = db.scalar(select(Job).where(*criteria)
                    .order_by(Job.due_at, Job.post_id).limit(1).with_for_update(skip_locked=True))
    if not job:
        return None
    job.deadline_at = job.deadline_at or now + WINDOW
    if now >= _utc(job.deadline_at) or job.attempt_count >= MAX_ATTEMPTS:
        _fail(job, now, ReelError("provider_unavailable"))
        return None
    try:
        post, asset = _resources(db, job, now)
        api = _credentials(db, job, post, asset, now)
        operation = _operation(job, asset.file_size)
        if operation == "upload" and job.upload_attempts >= MAX_ATTEMPTS:
            raise ReelError("provider_unavailable")
        if operation == "finish":
            due = _page_limit(db, job.facebook_page_id, now)
            if due:
                _release(job, now, "uploading", max(1, (due - now).total_seconds()), "rate_limited")
                job.deadline_at = due + WINDOW
                return None
    except ReelError as error:
        _fail(job, now, error)
        return None
    if operation == "start":
        job.state = "initializing"
    elif operation == "upload":
        job.upload_attempts += 1
        job.upload_started_at = now
    elif operation == "finish":
        # No later claim can issue finish, even if the process dies before HTTP.
        post.facebook_publish_started_at = job.publish_started_at = now
        post.status = post.facebook_status = job.state = "publishing"
        job.deadline_at = now + WINDOW
    elif operation == "verify":
        job.state = "verifying"
    job.generation += 1
    job.attempt_count += 1
    job.lease_owner, job.lease_expires_at = worker, now + LEASE
    job.updated_at = now
    db.expunge(asset)
    return Work(job.post_id, job.owner_user_id, worker, job.generation, operation,
                job.remote_reel_id, job.upload_url, job.uploaded_bytes, post.caption or "", asset, api)


def _upload(work, factory):
    snapshot = None
    try:
        with media_inspection_slot():
            snapshot = media.open_verified_video_snapshot(work.asset)
            media.validate_profile(media._probe(snapshot.stream), snapshot.stream)
        # Probing a large file may outlast the original authorization.
        with factory.begin() as db:
            job = db.scalar(select(Job).filter_by(post_id=work.post_id, owner_user_id=work.owner)
                            .with_for_update())
            now = database_now(db)
            if not _current(job, work, now):
                raise ReelError("binding_changed")
            post, asset = _resources(db, job, now)
            if _credentials(db, job, post, asset, now).token != work.api.token:
                raise ReelError("authorization_required")
        work.api.upload(work.remote, work.url, snapshot.stream, work.asset.file_size, work.offset)
    except (media.VideoSnapshotCapacityError, media.FacebookVideoDeliveryConfigurationError,
            media.MediaStorageConfigurationError, OSError, media.subprocess.TimeoutExpired, media.HTTPException):
        raise ReelError("provider_unavailable", True) from None
    except (media.FacebookVideoDeliveryFileError, ValueError, KeyError, TypeError, IndexError,
            ArithmeticError, media.subprocess.CalledProcessError):
        raise ReelError("invalid_media") from None
    finally:
        if snapshot is not None:
            snapshot.close()


def _remote(work, factory):
    api, remote = work.api, work.remote
    if work.operation == "start":
        return api.start()
    if work.operation == "upload":
        return _upload(work, factory)
    if work.operation == "finish":
        return api.finish(remote, work.caption)
    data = api.status(remote)
    phase = data.get("publishing_phase") or {}
    if not isinstance(phase, dict):
        raise ReelError()
    if work.operation == "verify":
        if phase.get("status") == "error" or phase.get("publish_status") == "error":
            raise ReelError("publication_unverified")
        if phase.get("status") not in ("complete", "completed") or phase.get("publish_status") != "published":
            return None
        stamp = phase.get("publish_time")
        if isinstance(stamp, str) and not stamp.isdecimal():
            try:
                parsed = datetime.fromisoformat(stamp)
                stamp = int(parsed.timestamp()) if parsed.tzinfo else None
            except (ValueError, OverflowError, OSError):
                stamp = None
        return api.page_proof(remote), stamp
    if phase.get("status") not in (None, "not_started") or phase.get("publish_status") not in (None, "draft"):
        raise ReelError("publication_unverified")
    upload = data.get("uploading_phase")
    processing = data.get("processing_phase") or {}
    if not isinstance(upload, dict) or not isinstance(processing, dict):
        raise ReelError()
    if (data.get("video_status") in ("error", "expired") or processing.get("status") == "error"):
        raise ReelError("invalid_media")
    transferred = upload.get("bytes_transfered", upload.get("bytes_transferred"))
    size = work.asset.file_size
    if str(upload.get("source_file_size", size)) != str(size):
        raise ReelError("invalid_offset")
    # Missing progress is not evidence of a safe resume offset. Poll until the job deadline.
    if (transferred is None and data.get("video_status") == "uploading"
            and upload.get("status") == "in_progress" and not upload.get("errors")):
        return None
    if transferred is None or not str(transferred).isdecimal() or not work.offset <= int(transferred) <= size:
        raise ReelError("invalid_offset")
    offset = int(transferred)
    if upload.get("status") in ("complete", "completed") and offset == size:
        return size
    if (upload.get("status") in ("not_started", "error", "in_progress")
            or data.get("video_status") == "upload_failed") and offset < size:
        return offset
    return None


def _current(job, work, now):
    return (job and job.owner_user_id == work.owner and job.generation == work.generation
            and job.lease_owner == work.worker and _utc(job.lease_expires_at) > now
            and job.remote_reel_id == work.remote and job.state in ACTIVE)


def _save(db, work, result, error):
    job = db.scalar(select(Job).filter_by(post_id=work.post_id, owner_user_id=work.owner).with_for_update())
    now = database_now(db)
    if not _current(job, work, now):
        return
    try:
        post, asset = _resources(db, job, now)
        current = _credentials(db, job, post, asset, now)
        if current.token != work.api.token:
            raise ReelError("authorization_required")
    except ReelError as changed:
        error = changed
    if work.operation == "start" and result:
        job.remote_reel_id, job.upload_url = result
    if error:
        if work.operation == "finish" and error.code not in ("authorization_required", "binding_changed"):
            _release(job, now, "verifying", 15, "publish_outcome_unknown")
            return
        _fail(job, now, error)
        return
    job.attempt_count = 0
    if work.operation == "start":
        _release(job, now, "uploading", 0)
    elif work.operation == "upload":
        _release(job, now, "uploading", 5)
    elif work.operation == "status":
        if result is not None:
            job.uploaded_bytes = result
            if result < asset.file_size:
                job.upload_started_at = None
        _release(job, now, "uploading", 0 if result is not None else 15)
    elif work.operation == "verify" and result:
        link, stamp = result
        published = now
        if str(stamp).isdecimal() and 0 < int(stamp) <= now.timestamp():
            published = datetime.fromtimestamp(int(stamp), timezone.utc)
        post.facebook_permalink = job.permalink = link
        post.published_at = job.published_at = published
        post.status = post.facebook_status = "published"
        _release(job, now, "published")
    else:
        _release(job, now, "verifying", 15)


def run_once(factory, worker):
    with factory.begin() as db:
        work = _claim(db, worker)
    if not work:
        return False
    result = error = None
    try:
        result = _remote(work, factory)
    except ReelError as exc:
        error = exc
    except Exception:
        error = ReelError("provider_unavailable", True)
    with factory.begin() as db:
        _save(db, work, result, error)
    return True


def reconcile(factory, post_id):
    """Reauthorize read-only verification of an already marked attempt."""
    with factory.begin() as db:
        job = db.scalar(select(Job).filter_by(post_id=post_id, state=REVIEW).with_for_update())
        if not job or not job.publish_started_at or not job.remote_reel_id:
            return False
        now = database_now(db)
        post, asset = _resources(db, job, now)
        job.credential_binding = None
        _credentials(db, job, post, asset, now)
        job.deadline_at, job.attempt_count = now + WINDOW, 0
        _release(job, now, "verifying", 0)
    return True


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--reconcile-post", type=int)
    args = parser.parse_args()
    if os.getenv("FACEBOOK_REEL_WORKER_ENABLED") != "1":
        return
    stop = Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    if args.reconcile_post is not None:
        try:
            if not reconcile(SessionLocal, args.reconcile_post):
                raise SystemExit("No eligible Reel attempt.")
        except (SQLAlchemyError, ReelError):
            raise SystemExit("Could not authorize Reel verification.") from None
        return
    worker = uuid4().hex
    while not stop.is_set():
        try:
            if not run_once(SessionLocal, worker):
                stop.wait(3)
        except SQLAlchemyError:
            log.exception("Reel database operation failed. Outstanding leases will expire.")
            stop.wait(5)


if __name__ == "__main__":
    main()
