"""Opt-in scheduler. Run separately with python -m publishing_scheduler.

Video submission transfers ownership to the existing platform workers. Photo
services commit their own attempt markers before making irreversible calls.
"""
import logging
import os
import signal
from dataclasses import dataclass
from datetime import timedelta
from threading import Event
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import and_, event, inspect, or_, select
from sqlalchemy.orm import aliased
from sqlalchemy.exc import SQLAlchemyError

import instagram_video
import instagram_sync_dispatch
import facebook_video_worker as facebook_worker
import main as engines
from database import SessionLocal
from models import (
    FacebookReelJob, FacebookVideoJob, InstagramVideoJob, MediaAsset, Post,
    PublishingDestination as Destination, PublishingGroup as Group,
)
from publishing import MAX_ATTEMPTS, RETRYABLE, _utc, database_now

LEASE = timedelta(minutes=5)
DONE = ("published", "failed", "cancelled")
REVIEW = "reconciliation_required"
log = logging.getLogger(__name__)


class LostLease(Exception):
    pass


@dataclass(frozen=True)
class Claim:
    group: str
    destination: str
    owner: str
    worker: str
    generation: int


def _candidate(now, condition):
    return (select(Group, Destination)
            .join(Destination, and_(Destination.group_id == Group.id,
                                    Destination.owner_user_id == Group.owner_user_id))
            .where(Group.cancelled_at.is_(None), Group.completed_at.is_(None),
                   Group.scheduled_at <= now, Destination.cancelled_at.is_(None), condition)
            .order_by(Group.scheduled_at, Group.id, Destination.platform)
            .limit(1).with_for_update(of=(Group, Destination), skip_locked=True))


def _dispatchable():
    # Keep both destinations on hold until the operator opts into Reel dispatch.
    if os.getenv("PUBLISHING_FACEBOOK_REELS_ENABLED") == "1":
        return True
    fb = aliased(Destination)
    return ~select(fb.id).where(fb.group_id == Group.id, fb.platform == "facebook",
                                fb.media_type == "reel").exists()


def claim_next(factory, worker):
    with factory.begin() as db:
        now = database_now(db)
        due = or_(Destination.status == "pending",
                  and_(Destination.status == "retry_wait", Destination.next_retry_at <= now),
                  and_(Destination.status == "claimed", Destination.lease_expires_at <= now))
        row = db.execute(_candidate(now, and_(due, _dispatchable()))).first()
        if not row:
            return None
        g, d = row
        # Charge the attempt durably, including a crash during preflight.
        if d.attempt_count < MAX_ATTEMPTS:
            d.attempt_count += 1
        else:
            post = _post(db, d)
            d.next_retry_at = None
            if not _result(db, g, d, post, now):
                _finish(db, g, d, post, now, "failed", "publishing_failed")
            return None
        d.status = "claimed"
        d.claim_generation += 1
        d.lease_owner = worker
        d.claimed_at = d.updated_at = g.updated_at = now
        d.lease_expires_at = now + LEASE
        d.next_retry_at = None
        return Claim(g.id, d.id, g.owner_user_id, worker, d.claim_generation)


def _lock(db, claim):
    g = db.scalar(select(Group).filter_by(id=claim.group, owner_user_id=claim.owner).where(_dispatchable())
                  .with_for_update().execution_options(populate_existing=True))
    d = db.scalar(select(Destination).filter_by(
        id=claim.destination, group_id=claim.group, owner_user_id=claim.owner,
        status="claimed", lease_owner=claim.worker, claim_generation=claim.generation,
    ).with_for_update().execution_options(populate_existing=True))
    now = database_now(db)
    if (not g or not d or g.cancelled_at or g.completed_at or d.cancelled_at
            or _utc(g.scheduled_at) > now or _utc(d.lease_expires_at) <= now):
        raise LostLease()
    return g, d, now


def _post(db, d):
    return db.scalars(select(Post).filter_by(
        id=d.post_id, owner_user_id=d.owner_user_id, media_type=d.media_type,
        media_asset_id=d.media_asset_id, platform=d.platform,
        facebook_page_id=d.facebook_page_id, instagram_account_id=d.instagram_account_id,
    ).with_for_update()).one()


def _state(post, value):
    post.status = value
    setattr(post, post.platform + "_status", value)


def _finish(db, g, d, post, now, status, code=None):
    d.lease_owner = d.lease_expires_at = None
    d.status, d.error_code = status, code
    d.updated_at = g.updated_at = now
    if status == "retry_wait":
        d.next_retry_at = now + timedelta(seconds=30 * 2 ** (d.attempt_count - 1))
        _state(post, "scheduled")
    elif status == "submitted":
        d.submitted_at = now
    elif status == REVIEW:
        _state(post, REVIEW)
    elif status in DONE:
        _state(post, status)
        d.completed_at = now
        if not db.scalar(select(Destination.id).where(
            Destination.group_id == g.id, Destination.id != d.id,
            Destination.status.not_in(DONE)).limit(1)):
            g.completed_at = now


def _result(db, g, d, post, now):
    """Durable evidence takes precedence over exceptions, including lost replies."""
    started = getattr(post, d.platform + "_publish_started_at")
    remote = post.instagram_media_id if d.platform == "instagram" else post.facebook_post_id
    if started:
        d.submitted_at = started
    if remote and post.published_at and getattr(post, d.platform + "_status") == "published":
        _finish(db, g, d, post, now, "published")
    elif started or d.submitted_at or remote or post.facebook_video_id or post.published_at or post.status == REVIEW:
        _finish(db, g, d, post, now, REVIEW, "publish_outcome_unknown")
    else:
        return False
    return True


def _queue_reel(db, post, job, now):
    if job is None:
        job = FacebookReelJob(post_id=post.id, owner_user_id=post.owner_user_id,
                              facebook_page_id=post.facebook_page_id, media_asset_id=post.media_asset_id)
        db.add(job)
    elif (job.state != "failed" or job.publish_started_at or job.published_at
          or job.upload_attempts >= MAX_ATTEMPTS or job.error_code not in RETRYABLE):
        raise HTTPException(409, "Reel cannot be reopened.")
    job.credential_binding = job.error_code = job.deadline_at = None
    job.state = "uploading" if job.remote_reel_id else "queued"
    job.due_at, job.attempt_count = now, 0
    _state(post, "queued")


def _submit(db, claim):
    g, d, now = _lock(db, claim)
    previous = None
    if d.platform == "facebook" and d.media_type == "reel":
        previous = db.scalar(select(FacebookReelJob).filter_by(
            post_id=d.post_id, owner_user_id=claim.owner).with_for_update())
    if d.platform == "instagram" and d.media_type != "image":
        previous = db.scalar(select(InstagramVideoJob).filter_by(
            post_id=d.post_id, owner_user_id=claim.owner).with_for_update())
    post = _post(db, d)
    if _result(db, g, d, post, now):
        db.commit()
        return
    if not instagram_sync_dispatch.authorized(db, g, post, now):
        _finish(db, g, d, post, now, "failed", "auto_sync_not_authorized")
        db.commit()
        return
    if (post.status not in ("scheduled", "publishing", "failed", "pending")
            or (post.status != "scheduled" and d.attempt_count == 1)
            or post.caption != g.caption):
        _finish(db, g, d, post, now, "failed", "publishing_failed")
        db.commit()
        return
    d.error_code = None
    asset = db.scalar(select(MediaAsset).filter_by(
        id=d.media_asset_id, owner_user_id=d.owner_user_id, media_type=d.media_type))
    if (not asset or engines.public_media_url(asset.storage_key) != post.media_url
            or (d.platform == "instagram" and d.media_type == "image" and asset.mime_type != "image/jpeg")):
        _finish(db, g, d, post, now, "failed", "invalid_media")
        db.commit()
        return
    _state(post, "pending")
    if d.media_type != "image":
        if d.platform == "instagram":
            if previous:
                _state(post, "failed")
            instagram_video.prepare_job(db, post, claim.owner, previous)
        elif d.media_type == "reel":
            _queue_reel(db, post, previous, now)
        else:
            db.add(engines._prepare_facebook_video_job(db, post, claim.owner))
        if database_now(db) >= _utc(d.lease_expires_at):
            raise LostLease()
        _finish(db, g, d, post, now, "submitted")
        db.commit()
        return

    # Persist the attempt with the photo engine's first claim. Its conditional
    # UPDATE must see the pending child (or a saved, owner-verified container).
    if post.instagram_container_id:
        _state(post, "failed")
    db.flush()

    @event.listens_for(db, "before_commit")
    def fence(session):
        # This dedicated session spans several short engine transactions.
        # A stale generation must roll back even an already-flushed UPDATE.
        group, current, stamp = _lock(session, claim)
        # Facebook photos commit a claim before recording their request marker.
        # Check consent again for the marker, never for saving a remote result.
        if (current.platform == "facebook"
                and any(inspect(post).attrs.facebook_publish_started_at.history.added)
                and not instagram_sync_dispatch.authorized(session, group, post, stamp)):
            raise HTTPException(409, "Auto sync authorization changed before submission.")
        current.lease_expires_at = stamp + LEASE

    service = (engines._publish_facebook_photo if d.platform == "facebook"
               else engines._publish_instagram_photo)
    service(db, post, claim.owner)


def execute(factory, claim):
    code = "publishing_failed"
    retry = False
    try:
        with factory() as db:
            _submit(db, claim)
    except LostLease:
        return
    except HTTPException as exc:
        provider = exc.detail.get("api_http_status") if isinstance(exc.detail, dict) else None
        if provider == 429 or exc.status_code == 429:
            retry, code = True, "rate_limited"
        elif exc.status_code in (401, 403, 404, 503) or provider in (401, 403):
            code = "authorization_required"
        elif exc.status_code == 422:
            code = "invalid_media"
        elif exc.status_code in (502, 504) and (provider is None or provider >= 500):
            retry, code = True, "provider_unavailable"
    except instagram_video.VideoError as exc:
        code = "invalid_media" if str(exc) == "invalid_video_asset" else "authorization_required"
    except SQLAlchemyError:
        retry, code = True, "provider_unavailable"
    except Exception:
        log.error("Publishing service failed for destination %s", claim.destination)

    # Re-read after closing the engine session. Never repeat a marked attempt.
    try:
        with factory.begin() as db:
            g, d, now = _lock(db, claim)
            post = _post(db, d)
            if _result(db, g, d, post, now):
                return
            status = "retry_wait" if retry and d.attempt_count < MAX_ATTEMPTS else "failed"
            _finish(db, g, d, post, now, status, code)
    except LostLease:
        return


def _sync_reel(db, g, d, post, job, now):
    if (job and job.state == "published" and job.remote_reel_id and job.publish_started_at
            and job.published_at and post.facebook_status == "published"
            and _utc(post.published_at) == _utc(job.published_at)):
        _finish(db, g, d, post, now, "published")
    elif (job and job.state == "failed" and not job.publish_started_at
          and not post.facebook_publish_started_at and not post.published_at):
        d.submitted_at = None
        _finish(db, g, d, post, now, "failed", job.error_code or "publishing_failed")
    else:
        _finish(db, g, d, post, now, REVIEW, "publish_outcome_unknown")


def sync_one(factory):
    """Only select terminal jobs or reconciled posts, avoiding active queue starvation."""
    resolved = select(Post.id).where(
        Post.id == Destination.post_id, Post.owner_user_id == Destination.owner_user_id,
        Post.status == "published", Post.published_at.is_not(None),
        or_(and_(Destination.platform == "facebook", Post.facebook_status == "published",
                 Post.facebook_post_id.is_not(None)),
            and_(Destination.platform == "instagram", Post.instagram_status == "published",
                 Post.instagram_media_id.is_not(None)))).exists()
    terminal = or_(*(select(job.post_id).where(
        job.post_id == Destination.post_id, job.owner_user_id == Destination.owner_user_id,
        job.state.in_((*DONE, REVIEW))).exists() for job in (FacebookVideoJob, InstagramVideoJob)))
    if os.getenv("PUBLISHING_FACEBOOK_REELS_ENABLED") == "1":
        reel = select(FacebookReelJob.post_id).where(
            FacebookReelJob.post_id == Destination.post_id,
            FacebookReelJob.owner_user_id == Destination.owner_user_id)
        terminal = or_(terminal, reel.where(FacebookReelJob.state.in_((*DONE, REVIEW))).exists())
        resolved = or_(resolved, reel.where(FacebookReelJob.state == "published").exists())
    ready = or_(and_(Destination.status == "submitted", terminal),
                and_(Destination.status.in_(("submitted", REVIEW)), resolved))
    with factory.begin() as db:
        now = database_now(db)
        row = db.execute(_candidate(now, ready)).first()
        if not row:
            return False
        g, d = row
        model = FacebookVideoJob if d.platform == "facebook" else InstagramVideoJob
        if d.platform == "facebook" and d.media_type == "reel":
            model = FacebookReelJob
        job = db.scalar(select(model).filter_by(post_id=d.post_id, owner_user_id=d.owner_user_id)
                        .with_for_update())
        post = _post(db, d)
        if model is FacebookReelJob:
            _sync_reel(db, g, d, post, job, now)
        elif post.status == "published" and post.published_at:
            _result(db, g, d, post, now)
        else:
            if (not job or post.instagram_publish_started_at or post.facebook_publish_started_at
                    or post.facebook_post_id or post.instagram_media_id or post.facebook_video_id
                    or getattr(job, "external_request_started_at", None)):
                _finish(db, g, d, post, now, REVIEW, "publish_outcome_unknown")
            elif (isinstance(job, InstagramVideoJob) and job.state == "failed"
                  and instagram_video.matches(job, post) and job.error_code in (
                      "creation_unavailable", "creation_lease_expired", "instagram_credentials_unavailable",
                      "instagram_binding_changed", "instagram_credentials_changed")):
                # The queue accepted this job, but no media_publish was attempted.
                d.submitted_at = None
                transient = job.error_code in ("creation_unavailable", "creation_lease_expired")
                status = "retry_wait" if transient and d.attempt_count < MAX_ATTEMPTS else "failed"
                _finish(db, g, d, post, now, status,
                        "provider_unavailable" if transient else "authorization_required")
            elif job.state in ("failed", "cancelled"):
                _finish(db, g, d, post, now, "failed", "publishing_failed")
            else:
                _finish(db, g, d, post, now, REVIEW, "publish_outcome_unknown")
        return True


def process_facebook_video(factory, worker):
    """Opt in separately to targeted submission and polling of managed jobs only."""
    if not facebook_worker.is_worker_enabled() or os.getenv("PUBLISHING_FACEBOOK_VIDEO_ENABLED") != "1":
        return False
    if (not facebook_worker.meta_video_submission_enabled()
            and not facebook_worker.meta_video_polling_enabled()):
        return False
    with factory() as db:
        now = database_now(db)
        job = db.scalar(facebook_worker._claim_candidate_statement(now)
                        .join(Destination, Destination.post_id == FacebookVideoJob.post_id)
                        .join(Group, Group.id == Destination.group_id)
                        .where(Destination.status == "submitted", Destination.platform == "facebook",
                               Destination.owner_user_id == FacebookVideoJob.owner_user_id,
                               Destination.facebook_page_id == FacebookVideoJob.facebook_page_id,
                               Group.cancelled_at.is_(None), Group.scheduled_at <= now,
                               Group.completed_at.is_(None)))
        if not job:
            return False
        authorization = facebook_worker.authorize_targeted_execution(
            post_id=job.post_id, owner_user_id=job.owner_user_id, facebook_page_id=job.facebook_page_id,
            worker_id=worker,
            allow_meta_submission=(job.external_request_started_at is None
                                   and facebook_worker.meta_video_submission_enabled()),
            allow_meta_polling=facebook_worker.meta_video_polling_enabled())
    facebook_worker.run_authorized_job_once(factory, authorization)
    return True


def run_batch(factory, worker, limit=10, stop=None):
    if not 1 <= limit <= 100:
        raise ValueError("Invalid batch size")
    count = 0
    for _ in range(limit):
        if stop and stop.is_set():
            break
        synced = sync_one(factory)
        if stop and stop.is_set():
            break
        claim = claim_next(factory, worker)
        if claim:
            execute(factory, claim)
            count += 1
        if stop and stop.is_set():
            break
        video = process_facebook_video(factory, worker)
        if not claim and not synced and not video:
            break
    return count


def run():
    if os.getenv("PUBLISHING_SCHEDULER_ENABLED", "").lower() not in ("true", "1"):
        log.warning("Scheduler disabled. Set PUBLISHING_SCHEDULER_ENABLED=1 in the launching shell.")
        return
    interval = float(os.getenv("PUBLISHING_SCHEDULER_POLL_SECONDS", "5"))
    limit = int(os.getenv("PUBLISHING_SCHEDULER_BATCH_SIZE", "10"))
    if not 0.1 <= interval <= 3600 or not 1 <= limit <= 100:
        raise ValueError("Invalid scheduler settings")
    stop = Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    worker = uuid4().hex
    while not stop.is_set():
        try:
            run_batch(SessionLocal, worker, limit, stop)
        except (SQLAlchemyError, facebook_worker.WorkerDatabaseError):
            log.error("Scheduler database operation failed. Outstanding leases will expire.")
        stop.wait(interval)


if __name__ == "__main__":
    run()
