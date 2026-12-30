"""Opt-in scheduler. Run separately with python -m publishing_scheduler.

Video submission transfers ownership to the existing platform workers. Photo
services commit their own attempt markers before making irreversible calls.
"""
import logging
import os
import signal
import traceback
import re
import json
from pathlib import Path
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
import facebook_story_publishing
import instagram_story_publishing
import instagram_publishing
from facebook_page_eligibility import ensure_facebook_page_eligibility, FacebookEligibilityError
from story_validation import validate_story_asset, validate_story_facebook_target, validate_story_instagram_target
from media_storage import get_media_storage_dir
from story_lifecycle import expire_stories, preserve_uncertain_outcome, record_confirmed_publication, STORY_EXPIRY
from database import SessionLocal
from models import (
    FacebookReelJob, FacebookVideoJob, InstagramVideoJob, MediaAsset, Post,
    PublishingDestination as Destination, PublishingGroup as Group,
    FacebookPageCredential, FacebookStoryEligibilityEvidence,
)
from publishing import MAX_ATTEMPTS, RETRYABLE, _utc, database_now

LEASE = timedelta(minutes=5)
DONE = ("published", "failed", "cancelled")
REVIEW = "reconciliation_required"
UNRESOLVED_STORY_INTENTS = (
    "intent_persisted", "photo_upload_started", "photo_uploaded",
    "story_publish_started", "provider_acknowledged", "uncertain",
)

def _safe_facebook_story_metadata(value):
    if not isinstance(value, (list, tuple)):
        return []
    safe = []
    for item in value[:8]:
        if not isinstance(item, dict):
            continue
        observation = {}
        status = item.get("http_status")
        if isinstance(status, int) and not isinstance(status, bool):
            observation["http_status"] = status
        fields = item.get("fields")
        if isinstance(fields, (list, tuple)):
            clean = [x for x in fields if isinstance(x, str) and len(x) <= 64 and not re.search(r"(?i)(token|secret|authorization|cookie|header|signature|url)", x)]
            observation["fields"] = sorted(set(clean))[:64]
        identifiers = item.get("identifiers")
        if isinstance(identifiers, dict):
            ids = {k: str(identifiers[k]) for k in ("id", "story_id", "post_id", "photo_id", "video_id") if isinstance(identifiers.get(k), (str, int)) and not isinstance(identifiers.get(k), bool) and len(str(identifiers[k])) <= 255}
            if ids:
                observation["identifiers"] = ids
        if isinstance(item.get("success"), bool):
            observation["success"] = item["success"]
        if observation:
            safe.append(observation)
    try:
        if len(json.dumps(safe, separators=(",", ":"), ensure_ascii=True)) > 1536:
            return []
    except (TypeError, ValueError):
        return []
    return safe

def _facebook_ack_metadata(value):
    observations = _safe_facebook_story_metadata(value)
    merged = {}
    for item in observations:
        for key in ("http_status", "fields", "identifiers", "success"):
            if key in item:
                merged[key] = item[key]
    return merged
log = logging.getLogger(__name__)


class LostLease(Exception):
    pass


@dataclass
class Claim:
    group: str
    destination: str
    owner: str
    worker: str
    generation: int
    story_remote_id: str | None = None
    story_container_id: str | None = None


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


def _controlled_destination_filter():
    """Fail closed for explicitly controlled scheduler runs."""
    if os.getenv("PUBLISHING_SCHEDULER_CONTROLLED", "0").casefold() not in {"1", "true", "yes"}:
        return True
    raw = [value.strip() for value in os.getenv("PUBLISHING_SCHEDULER_DESTINATIONS", "").split(",") if value.strip()]
    return Destination.id.in_(raw) if raw else False


def claim_next(factory, worker):
    with factory.begin() as db:
        now = database_now(db)
        due = or_(Destination.status == "pending",
                  and_(Destination.status == "retry_wait", Destination.next_retry_at <= now),
                  and_(Destination.status == "claimed", Destination.lease_expires_at <= now))
        row = db.execute(_candidate(now, and_(due, _dispatchable(), _controlled_destination_filter()))).first()
        if not row:
            return None
        g, d = row
        if d.platform == "facebook" and d.facebook_page_id:
            try:
                ensure_facebook_page_eligibility(db, g.owner_user_id, d.facebook_page_id)
            except FacebookEligibilityError:
                return None
        if (d.platform == "facebook" and d.content_intent == "story"
                and d.story_external_state in UNRESOLVED_STORY_INTENTS):
            # An expired lease is not evidence that an irreversible provider
            # operation did not start. Quarantine it without re-submitting.
            post = _post(db, d)
            preserve_uncertain_outcome(d, "publish_outcome_unknown",
                                       "Unresolved Facebook Story intent survived lease expiration.")
            _finish(db, g, d, post, now, REVIEW, "publish_outcome_unknown")
            return None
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

def claim_specific(factory, worker, destination_id):
    """Atomically claim exactly one destination for controlled execution."""
    with factory.begin() as db:
        now = database_now(db)
        row = db.execute(select(Group, Destination).join(
            Destination, and_(Destination.group_id == Group.id,
                              Destination.owner_user_id == Group.owner_user_id)
        ).where(Destination.id == destination_id,
                Group.cancelled_at.is_(None), Group.completed_at.is_(None),
                Group.scheduled_at <= now, Destination.status == "pending",
                Destination.content_intent == "story",
                or_(Destination.platform != "facebook",
                    Destination.story_external_state.is_(None)),
                Destination.attempt_count < MAX_ATTEMPTS)
        .with_for_update(of=(Group, Destination))).first()
        if not row:
            return None
        g, d = row
        if d.platform == "facebook":
            story_enabled = os.getenv("FACEBOOK_STORY_EXPERIMENTAL_ENABLED", "0").casefold() in {"1", "true", "yes"}
            video_enabled = os.getenv("FACEBOOK_VIDEO_STORY_ENABLED", "0").casefold() in {"1", "true", "yes"}
            image_target = d.media_type == "image" and d.story_media_kind == "image"
            video_target = d.media_type == "video" and d.story_media_kind == "video"
            if (not story_enabled or not (image_target or (video_target and video_enabled))):
                return None
            try:
                ensure_facebook_page_eligibility(db, g.owner_user_id, d.facebook_page_id)
            except FacebookEligibilityError:
                return None
        d.attempt_count = min(d.attempt_count + 1, MAX_ATTEMPTS)
        d.status = "claimed"; d.claim_generation += 1; d.lease_owner = worker
        d.claimed_at = d.updated_at = g.updated_at = now
        d.lease_expires_at = now + LEASE; d.next_retry_at = None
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
    if d.content_intent == "story":
        _submit_story(db, g, d, post, now, claim)
        return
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
    if d.platform == "facebook" and d.media_type == "text":
        page_id, token = engines._get_facebook_credentials_for_post(db, post)
        graph_version = engines.get_facebook_graph_api_version()
        post.facebook_publish_started_at = now
        _state(post, "publishing")
        db.flush()
        db.commit()
        try:
            remote_id = facebook_publishing.publish_page_text(token, page_id, post.caption, graph_version)
            permalink = facebook_publishing.get_facebook_permalink(token, remote_id, graph_version)
            post.facebook_post_id = remote_id
            post.facebook_permalink = permalink
            post.published_at = now
            _state(post, "published")
            _finish(db, g, d, post, now, "published")
            db.commit()
        except Exception:
            db.rollback()
            _finish(db, g, d, post, now, "reconciliation_required", "publish_outcome_unknown")
            db.commit()
        return
    d.error_code = None
    asset_types = ("video", "reel") if d.media_type == "reel" else (d.media_type,)
    asset = db.scalar(select(MediaAsset).where(
        MediaAsset.id == d.media_asset_id,
        MediaAsset.owner_user_id == d.owner_user_id,
        MediaAsset.media_type.in_(asset_types),
    ))
    computed_media_url = None
    if asset is not None:
        computed_media_url = engines.public_media_url(asset.storage_key)
    invalid_asset = asset is None
    invalid_url = computed_media_url != post.media_url
    invalid_instagram_jpeg = (d.platform == "instagram" and d.media_type == "image" and asset is not None and asset.mime_type != "image/jpeg")
    if invalid_asset or invalid_url or invalid_instagram_jpeg:
        if os.getenv("FACEBOOK_VIDEO_TEST_MODE") == "1":
            log.warning("isolated invalid_media diagnostics asset_found=%s asset_owner=%s post_owner=%s asset_type=%s destination_platform=%s destination_media_type=%s public_base=%s computed_url=%s post_url=%s predicates={asset_missing:%s,url_mismatch:%s,instagram_jpeg:%s}",
                        asset is not None, getattr(asset, "owner_user_id", None), getattr(post, "owner_user_id", None),
                        getattr(asset, "media_type", None), d.platform, d.media_type,
                        os.getenv("PUBLIC_MEDIA_BASE_URL"), computed_media_url, post.media_url,
                        invalid_asset, invalid_url, invalid_instagram_jpeg)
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


def _submit_story(db, group, destination, post, now, claim):
    """Dispatch Story destinations only through Story adapters."""
    asset = validate_story_asset(db, destination.owner_user_id, destination.media_asset_id, destination.media_type)
    if destination.platform == "facebook":
        credential = engines.validate_facebook_page_target(db, destination.owner_user_id, destination.facebook_page_id)
        validate_story_facebook_target(credential)
        token = engines.get_facebook_page_access_token(db, destination.owner_user_id, destination.facebook_page_id)
        if not token: raise HTTPException(409, "Facebook Story publishing is unavailable.")
        if destination.media_type == "video" and destination.story_media_kind == "video":
            if os.getenv("FACEBOOK_VIDEO_STORY_ENABLED", "0") != "1":
                raise HTTPException(409, "Facebook Video Story publishing is disabled.")
            _persist_facebook_story_intent(db, claim)
            response_observations = []
            path = get_media_storage_dir() / Path(asset.storage_key).name
            try:
                result = facebook_story_publishing.publish_video_story(
                    token, destination.facebook_page_id, path.read_bytes(),
                    engines.get_facebook_graph_api_version(),
                    on_response_metadata=response_observations.append)
                verified = facebook_story_publishing.verify_video_story(
                    token, destination.facebook_page_id, result["video_id"],
                    result["provider_post_id"], engines.get_facebook_graph_api_version())
                if verified is None:
                    raise facebook_story_publishing.FacebookStoryUncertainOutcome(
                        "Facebook Video Story publication could not be verified.")
                _, current, stamp = _lock(db, claim)
                current.story_container_id = result["video_id"]
                current.story_provider_post_id = result["provider_post_id"]
                current.story_ack_metadata = _facebook_ack_metadata(response_observations)
                current.story_ack_metadata["verification"] = verified
                current.story_acknowledged_at = stamp
                current.story_external_state = "confirmed"
                current.story_status = "published"
                current.story_last_checked_at = stamp
                current.story_published_at = stamp
                current.story_expires_at = stamp + STORY_EXPIRY
                current.status = "published"
                current.lease_owner = current.lease_expires_at = None
                current.completed_at = stamp
                current.error_code = current.story_error_code = current.story_error_detail = None
                db.commit()
                post = _post(db, current); post.status = post.facebook_status = "published"
                group.completed_at = stamp; group.updated_at = stamp; db.commit()
                return
            except Exception as exc:
                setattr(exc, "response_metadata", tuple(response_observations)); raise
        if destination.media_type != "image" or destination.story_media_kind != "image":
            raise HTTPException(422, "Unsupported Facebook Story media type.")
        _persist_facebook_story_intent(db, claim)
        # The intent commit is deliberately complete before any provider call.
        def persist_photo(photo_id):
            _, current, stamp = _lock(db, claim)
            current.story_container_id = photo_id
            current.story_status = "publishing"
            current.story_last_checked_at = stamp
            db.flush()
            db.commit()
        def persist_stage(stage, provider_id, _unused):
            _, current, stamp = _lock(db, claim)
            current.story_external_state = stage
            if stage == "photo_uploaded":
                current.story_container_id = provider_id
            elif stage == "provider_acknowledged":
                current.story_provider_post_id = provider_id
                current.story_ack_metadata = _facebook_ack_metadata(response_observations)
                current.story_acknowledged_at = stamp
            current.story_last_checked_at = stamp
            current.updated_at = stamp
            db.flush()
            db.commit()
        response_observations = []
        try:
            result = facebook_story_publishing.publish_photo_story(
                token, destination.facebook_page_id, post.media_url, post.caption,
                engines.get_facebook_graph_api_version(), on_photo_uploaded=persist_photo,
                on_response_metadata=response_observations.append, on_stage=persist_stage)
        except facebook_story_publishing.FacebookStoryAcknowledgedOutcome as exc:
            verified = facebook_story_publishing.verify_photo_story(
                token, destination.facebook_page_id, exc.provider_post_id,
                destination.story_container_id, engines.get_facebook_graph_api_version())
            if verified is None:
                raise
            _, current, stamp = _lock(db, claim)
            current.story_ack_metadata = _facebook_ack_metadata(response_observations)
            current.story_ack_metadata.setdefault("verification", verified)
            current.story_external_state = "confirmed"
            current.story_last_checked_at = stamp
            current.status = "published"
            current.story_status = "published"
            current.story_published_at = stamp
            current.story_expires_at = stamp + STORY_EXPIRY
            current.lease_owner = current.lease_expires_at = None
            current.completed_at = stamp
            current.error_code = current.story_error_code = current.story_error_detail = None
            db.commit()
            post = _post(db, current)
            post.status = "published"; post.facebook_status = "published"
            group.completed_at = stamp; group.updated_at = stamp
            db.commit()
            return
        except Exception as exc:
            # Keep only sanitized transport metadata available to the outer
            # quarantine path; never retain raw provider responses or secrets.
            setattr(exc, "response_metadata", tuple(response_observations))
            raise
    elif destination.platform == "instagram":
        validate_story_instagram_target(db, destination.owner_user_id, destination.instagram_account_id)
        token = engines.get_instagram_publishing_token(db, destination.owner_user_id, destination.instagram_account_id)
        if not token: raise HTTPException(409, "Instagram Story publishing is unavailable.")
        def persist_container(container_id):
            _, current, stamp = _lock(db, claim)
            current.story_container_id = container_id
            # Migration 026 permits ``publishing`` as the in-flight Story
            # state; ``processing`` is not a valid database lifecycle value.
            current.story_status = "publishing"
            current.story_last_checked_at = stamp
            db.flush()
        result = instagram_story_publishing.publish_story(token, destination.instagram_account_id, post.media_url, destination.media_type, engines.get_instagram_graph_api_version(), post.caption, on_container_created=persist_container)
    else:
        raise HTTPException(422, "Unsupported Story platform.")
    destination.story_container_id = result.get("container_id") or result.get("photo_id")
    # Retain confirmed provider evidence outside the database transaction so a
    # commit failure cannot turn a confirmed remote publication into retry_wait.
    claim.story_remote_id = result.get("story_id") or result.get("remote_id")
    claim.story_container_id = destination.story_container_id
    if destination.platform == "facebook":
        destination.story_external_state = "confirmed"
    record_confirmed_publication(
        destination,
        result.get("story_id") or result.get("remote_id"),
        now,
        now + STORY_EXPIRY,
    )
    _finish(db, group, destination, post, now, "published")


def _persist_facebook_story_intent(db, claim):
    """Fence and durably commit the irreversible Facebook Story intent."""
    group, destination, stamp = _lock(db, claim)
    if (destination.platform != "facebook" or destination.content_intent != "story"
            or destination.story_external_state not in (None,)):
        raise LostLease()
    destination.story_intent_at = stamp
    destination.story_intent_generation = destination.claim_generation
    destination.story_external_state = "intent_persisted"
    destination.story_status = "publishing"
    destination.updated_at = group.updated_at = stamp
    db.commit()


def execute(factory, claim):
    code = "publishing_failed"
    retry = False
    uncertain = False
    story_detail = None
    story_container_id = None
    try:
        with factory() as db:
            _submit(db, claim)
            db.commit()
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
    except instagram_story_publishing.InstagramStoryUncertainOutcome as exc:
        uncertain, code = True, "publish_outcome_unknown"
        story_detail = str({k: getattr(exc, k, None) for k in ("operation", "http_status", "meta_error_code", "meta_error_subcode", "message")})[:2048]
    except instagram_story_publishing.InstagramStoryProcessingFailure as exc:
        story_container_id = exc.container_id
        uncertain = exc.uncertain
        code = "publish_outcome_unknown" if uncertain else "container_processing"
        story_detail = str({k: getattr(exc, k, None) for k in ("operation", "container_status_code", "container_status", "message")})[:2048]
    except facebook_story_publishing.FacebookStoryUncertainOutcome as exc:
        uncertain, code = True, "publish_outcome_unknown"
        detail = {
            "operation": getattr(exc, "operation", "facebook_story_publish"),
            "http_status": getattr(exc, "http_status", None),
            "meta_error_code": getattr(exc, "error_code", None),
            "meta_error_subcode": getattr(exc, "error_subcode", None),
            "message": str(exc),
            "provider_post_id": getattr(exc, "provider_post_id", None),
            "response_metadata": _safe_facebook_story_metadata(getattr(exc, "response_metadata", ())),
        }
        story_detail = json.dumps(detail, separators=(",", ":"), ensure_ascii=True)[:2048]
    except facebook_story_publishing.FacebookGraphAPIError as exc:
        uncertain = not (400 <= exc.http_status < 500 and exc.http_status not in (408, 429))
        code = "publish_outcome_unknown" if uncertain else "authorization_required"
        story_detail = str({
            "operation": "facebook_story_publish",
            "http_status": exc.http_status,
            "meta_error_code": exc.error_code,
            "meta_error_subcode": exc.error_subcode,
            "message": str(exc),
            "response_metadata": getattr(exc, "response_metadata", ()),
        })[:2048]
    except instagram_publishing.InstagramGraphAPIError as exc:
        if exc.http_status in (401, 403, 404) or 400 <= exc.http_status < 500 and exc.http_status not in (408, 429):
            code = "authorization_required"
            story_detail = str({"operation": exc.operation, "http_status": exc.http_status, "meta_error_code": exc.error_code, "meta_error_subcode": exc.error_subcode, "message": str(exc)})[:2048]
        else:
            uncertain, code = True, "publish_outcome_unknown"
            story_detail = str({"operation": exc.operation, "http_status": exc.http_status, "meta_error_code": exc.error_code, "meta_error_subcode": exc.error_subcode, "message": str(exc)})[:2048]
    except instagram_publishing.InstagramTransportError as exc:
        uncertain, code = True, "publish_outcome_unknown"
        story_detail = str({"operation": exc.operation, "message": str(exc)})[:2048]
    except SQLAlchemyError:
        if claim.story_remote_id or claim.story_container_id:
            uncertain, code = True, "publish_outcome_unknown"
            story_detail = json.dumps({
                "operation": "facebook_story_acknowledgement_persistence",
                "story_id": claim.story_remote_id,
                "container_id": claim.story_container_id,
                "message": "Confirmed Story publication could not be durably acknowledged.",
            }, separators=(",", ":"), ensure_ascii=True)[:2048]
        else:
            retry, code = True, "provider_unavailable"
    except Exception:
        is_story = False
        try:
            with factory() as diagnostic_db:
                is_story = diagnostic_db.scalar(select(Destination.content_intent).where(Destination.id == claim.destination)) == "story"
        except Exception:
            pass
        if is_story:
            uncertain, code = True, "publish_outcome_unknown"
            raw = traceback.format_exc()
            story_detail = re.sub(r"(?i)bearer\s+\S+", "Bearer [REDACTED]", raw)
            story_detail = re.sub(r"https?://[^\s'\"]+", "[REDACTED_URL]", story_detail)[:2048]
        log.exception("Publishing service failed for destination %s", claim.destination)

    # Re-read after closing the engine session. Never repeat a marked attempt.
    try:
        with factory.begin() as db:
            g, d, now = _lock(db, claim)
            post = _post(db, d)
            if _result(db, g, d, post, now):
                return
            # A database error after the intent transaction may have rolled
            # back only the current write, not the already-committed external
            # operation marker. Re-read durable state and quarantine any
            # unresolved Facebook Story operation instead of attempting the
            # ordinary retry path.
            if (d.platform == "facebook" and d.content_intent == "story"
                    and d.story_external_state in UNRESOLVED_STORY_INTENTS):
                uncertain = True
                code = "publish_outcome_unknown"
            if uncertain:
                if story_container_id:
                    d.story_container_id = story_container_id
                preserve_uncertain_outcome(d, code, story_detail)
                _finish(db, g, d, post, now, REVIEW, code)
            else:
                if story_container_id:
                    d.story_container_id = story_container_id
                status = "retry_wait" if retry and d.attempt_count < MAX_ATTEMPTS else "failed"
                if d.content_intent == "story":
                    d.story_status = "failed"
                _finish(db, g, d, post, now, status, code)
    except LostLease:
        return


def _sync_reel(db, g, d, post, job, now):
    # A freshly submitted Reel is owned by the downstream worker.  The
    # scheduler may observe it again in the same polling batch before that
    # worker has claimed the child job; active states are not evidence of an
    # uncertain provider outcome and must remain queued for discovery.
    if job is None or job.state in {"queued", "initializing", "uploading", "publishing", "verifying"}:
        log.info("Reel sync deferred post=%s destination=%s state=%s created=%s now=%s", post.id, d.id, getattr(job, "state", None), getattr(job, "created_at", None), now)
        return
    if (job and job.state == "published" and job.remote_reel_id and job.publish_started_at
            and job.published_at and post.facebook_status == "published"
            and post.published_at):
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
    # Reel reconciliation must never be selected by the generic video/story
    # terminal predicates.  Require the Reel child itself to be terminal.
    reel_terminal = select(FacebookReelJob.post_id).where(
        FacebookReelJob.post_id == Destination.post_id,
        FacebookReelJob.owner_user_id == Destination.owner_user_id,
        FacebookReelJob.state.in_((*DONE, REVIEW)),
    ).exists()
    if os.getenv("PUBLISHING_FACEBOOK_REELS_ENABLED") == "1":
        ready = or_(and_(Destination.platform == "facebook", Destination.media_type == "reel", reel_terminal,
                         Destination.status.in_(("submitted", REVIEW))),
                    and_(~and_(Destination.platform == "facebook", Destination.media_type == "reel"), ready))
    with factory.begin() as db:
        now = database_now(db)
        statement = _candidate(now, ready).where(_controlled_destination_filter())
        row = db.execute(statement).first()
        if not row:
            log.warning("sync_one selected no row now=%s flags=%s controlled=%s destinations=%s sql=%s params=%s",
                        now, os.getenv("PUBLISHING_FACEBOOK_REELS_ENABLED"),
                        os.getenv("PUBLISHING_SCHEDULER_CONTROLLED"),
                        os.getenv("PUBLISHING_SCHEDULER_DESTINATIONS"),
                        statement.compile(compile_kwargs={"literal_binds": False}),
                        statement.compile().params)
            return False
        g, d = row
        log.info("sync_one selected destination=%s status=%s platform=%s media_type=%s now=%s",
                 d.id, d.status, d.platform, d.media_type, now)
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
                       _controlled_destination_filter(),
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
    with factory.begin() as db:
        expire_stories(db)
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
            log.exception("Scheduler database operation failed. Outstanding leases will expire.")
        stop.wait(interval)


if __name__ == "__main__":
    run()
