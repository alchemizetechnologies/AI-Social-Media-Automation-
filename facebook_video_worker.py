import hashlib
import os
import re
import stat
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import BinaryIO, Callable, Iterator

from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from facebook_credentials import (
    FacebookCredentialError,
    get_facebook_page_access_token,
)
from media_storage import (
    MediaUploadError,
    UPLOAD_CHUNK_BYTES,
    _media_type_from_signature,
    get_media_storage_dir,
)
from models import (
    FacebookPageCredential,
    FacebookVideoJob,
    MediaAsset,
    Post,
)


WORKER_ENABLED_ENV = "FACEBOOK_VIDEO_WORKER_ENABLED"
DEFAULT_LEASE_SECONDS = 60
BACKOFF_BASE_SECONDS = 30
BACKOFF_MAX_SECONDS = 1800
RECONCILIATION_WINDOW_SECONDS = 24 * 60 * 60
MEDIA_STORAGE_KEY_PATTERN = re.compile(r"[a-f0-9]{32}\.mp4\Z")
FACEBOOK_VIDEO_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,255}\Z", re.ASCII)

META_VIDEO_SUBMISSION_ENABLED = False
META_VIDEO_POLLING_ENABLED = False


def _feature_enabled(name: str, legacy_default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return legacy_default
    return raw.strip().casefold() in {"1", "true", "yes", "on"}


def meta_video_submission_enabled() -> bool:
    return _feature_enabled("META_VIDEO_SUBMISSION_ENABLED", META_VIDEO_SUBMISSION_ENABLED)


def meta_video_polling_enabled() -> bool:
    return _feature_enabled("META_VIDEO_POLLING_ENABLED", META_VIDEO_POLLING_ENABLED)
_TARGETED_EXECUTION_ISSUER = object()


def is_valid_facebook_video_id(video_id: object) -> bool:
    return (
        isinstance(video_id, str)
        and FACEBOOK_VIDEO_ID_PATTERN.fullmatch(video_id) is not None
    )


class WorkerDatabaseError(RuntimeError):
    pass


class _PreflightError(Exception):
    def __init__(self, code: str, message: str, *, retryable: bool):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


@dataclass(frozen=True)
class JobLease:
    post_id: int
    worker_id: str
    generation: int
    expires_at: datetime


@dataclass(frozen=True)
class WorkerCycleResult:
    outcome: str
    post_id: int | None = None
    remote_video_id: str | None = field(default=None, repr=False)


@dataclass
class _OneShotExecutionUseState:
    lock: threading.Lock = field(default_factory=threading.Lock)
    consumed: bool = False


@dataclass(frozen=True)
class TargetedExecutionAuthorization:
    post_id: int
    owner_user_id: str
    facebook_page_id: str
    worker_id: str
    allow_meta_submission: bool
    allow_meta_polling: bool
    _issuer: object = field(default=None, repr=False, compare=False)
    _use_state: _OneShotExecutionUseState = field(
        default_factory=_OneShotExecutionUseState,
        repr=False,
        compare=False,
    )

    def consume(self) -> bool:
        with self._use_state.lock:
            if (
                self._issuer is not _TARGETED_EXECUTION_ISSUER
                or self._use_state.consumed
            ):
                return False
            self._use_state.consumed = True
            return True

    def was_consumed(self) -> bool:
        with self._use_state.lock:
            return self._use_state.consumed


def is_worker_enabled() -> bool:
    value = os.environ.get(WORKER_ENABLED_ENV, "")
    return value.strip().casefold() in {"1", "true", "yes", "on"}


def backoff_delay_seconds(
    attempt: int,
    *,
    base_seconds: int = BACKOFF_BASE_SECONDS,
    max_seconds: int = BACKOFF_MAX_SECONDS,
) -> int:
    if attempt < 1:
        raise ValueError("attempt must be a positive integer.")
    if base_seconds < 1 or max_seconds < base_seconds:
        raise ValueError("Backoff bounds are invalid.")
    exponent = min(attempt - 1, 30)
    return min(base_seconds * (2**exponent), max_seconds)


def _utc_datetime(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _database_clock(db: Session):
    if db.get_bind().dialect.name == "postgresql":
        return func.clock_timestamp()
    return func.current_timestamp()


def _database_now(db: Session) -> datetime:
    try:
        value = db.scalar(select(_database_clock(db)))
    except SQLAlchemyError:
        _raise_database_error(db, "Could not read the worker database clock.")
    if not isinstance(value, datetime):
        _raise_database_error(db, "The worker database clock returned an invalid value.")
    return _utc_datetime(value)


def _rollback(db: Session, message: str) -> None:
    try:
        db.rollback()
    except SQLAlchemyError:
        raise WorkerDatabaseError(f"{message} Rollback failed.") from None


def _raise_database_error(db: Session, message: str) -> None:
    _rollback(db, message)
    raise WorkerDatabaseError(message) from None


def _commit(db: Session, message: str) -> None:
    try:
        db.commit()
    except SQLAlchemyError:
        _raise_database_error(db, message)


def _validate_worker_id(worker_id: str) -> None:
    if (
        not isinstance(worker_id, str)
        or not worker_id
        or worker_id != worker_id.strip()
        or len(worker_id) > 128
        or any(ord(character) < 32 for character in worker_id)
    ):
        raise ValueError("A valid worker ID is required.")


def _validate_targeted_binding(
    post_id: int,
    owner_user_id: str,
    facebook_page_id: str,
) -> None:
    if isinstance(post_id, bool) or not isinstance(post_id, int) or post_id < 1:
        raise ValueError("A positive target post ID is required.")
    if (
        not isinstance(owner_user_id, str)
        or not owner_user_id
        or owner_user_id != owner_user_id.strip()
        or len(owner_user_id) > 36
        or any(ord(character) < 32 for character in owner_user_id)
    ):
        raise ValueError("A valid target owner ID is required.")
    if (
        not isinstance(facebook_page_id, str)
        or not facebook_page_id
        or facebook_page_id != facebook_page_id.strip()
        or len(facebook_page_id) > 255
        or any(ord(character) < 32 for character in facebook_page_id)
    ):
        raise ValueError("A valid target Facebook Page ID is required.")


def authorize_targeted_execution(
    *,
    post_id: int,
    owner_user_id: str,
    facebook_page_id: str,
    worker_id: str,
    allow_meta_submission: bool,
    allow_meta_polling: bool,
) -> TargetedExecutionAuthorization:
    """Issue a one-use capability for one post and explicit Meta operations."""
    _validate_targeted_binding(post_id, owner_user_id, facebook_page_id)
    _validate_worker_id(worker_id)
    if (
        not isinstance(allow_meta_submission, bool)
        or not isinstance(allow_meta_polling, bool)
        or not (allow_meta_submission or allow_meta_polling)
    ):
        raise ValueError("Explicit submission or polling authorization is required.")
    return TargetedExecutionAuthorization(
        post_id=post_id,
        owner_user_id=owner_user_id,
        facebook_page_id=facebook_page_id,
        worker_id=worker_id,
        allow_meta_submission=allow_meta_submission,
        allow_meta_polling=allow_meta_polling,
        _issuer=_TARGETED_EXECUTION_ISSUER,
    )


def _claim_candidate_statement(
    claimed_at: datetime,
    *,
    target_binding: tuple[int, str, str] | None = None,
):
    persisted_video_id_exists = (
        select(Post.id)
        .where(
            Post.id == FacebookVideoJob.post_id,
            Post.owner_user_id == FacebookVideoJob.owner_user_id,
            Post.facebook_page_id == FacebookVideoJob.facebook_page_id,
            Post.media_asset_id == FacebookVideoJob.media_asset_id,
            Post.platform == "facebook",
            Post.media_type == "video",
            Post.facebook_video_id.is_not(None),
        )
        .exists()
    )
    unresolved_submission_without_video_id = (
        (FacebookVideoJob.state == "processing")
        & FacebookVideoJob.external_request_started_at.is_not(None)
        & ~persisted_video_id_exists
    )
    persisted_video_deadline_expired = (
        (FacebookVideoJob.state == "processing")
        & (
            FacebookVideoJob.external_request_started_at
            <= claimed_at - timedelta(seconds=RECONCILIATION_WINDOW_SECONDS)
        )
        & persisted_video_id_exists
    )
    statement = select(FacebookVideoJob).where(
        FacebookVideoJob.state.in_(("queued", "processing")),
        or_(
            FacebookVideoJob.next_poll_at.is_(None),
            FacebookVideoJob.next_poll_at <= claimed_at,
            unresolved_submission_without_video_id,
            persisted_video_deadline_expired,
        ),
        or_(
            FacebookVideoJob.worker_lease_expires_at.is_(None),
            FacebookVideoJob.worker_lease_expires_at <= claimed_at,
        ),
    )
    if target_binding is not None:
        target_post_id, target_owner_user_id, target_page_id = target_binding
        statement = statement.where(
            FacebookVideoJob.post_id == target_post_id,
            FacebookVideoJob.owner_user_id == target_owner_user_id,
            FacebookVideoJob.facebook_page_id == target_page_id,
        )
    return (
        statement.order_by(FacebookVideoJob.created_at, FacebookVideoJob.post_id)
        .limit(1)
        .with_for_update(skip_locked=True)
    )


def _claim_job(
    db: Session,
    worker_id: str,
    *,
    target_binding: tuple[int, str, str] | None = None,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
    now: datetime | None = None,
) -> JobLease | None:
    _validate_worker_id(worker_id)
    if lease_seconds < 1:
        raise ValueError("lease_seconds must be positive.")
    claimed_at = _utc_datetime(now) if now is not None else _database_now(db)

    try:
        job = db.scalar(
            _claim_candidate_statement(
                claimed_at,
                target_binding=target_binding,
            )
        )
        if job is None:
            _commit(db, "Could not finish the empty worker claim transaction.")
            return None

        post_id = job.post_id
        generation = job.lease_generation + 1
        expires_at = claimed_at + timedelta(seconds=lease_seconds)
        job.worker_lease_owner = worker_id
        job.worker_lease_expires_at = expires_at
        job.lease_generation = generation
        job.claim_count += 1
        job.updated_at = claimed_at
        db.flush()
        _commit(db, "Could not persist the Facebook video worker lease.")
    except SQLAlchemyError:
        _raise_database_error(db, "Could not atomically claim a Facebook video job.")

    return JobLease(post_id, worker_id, generation, expires_at)


def claim_next_job(
    db: Session,
    worker_id: str,
    *,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
    now: datetime | None = None,
) -> JobLease | None:
    return _claim_job(
        db,
        worker_id,
        lease_seconds=lease_seconds,
        now=now,
    )


def _claim_target_job(
    db: Session,
    worker_id: str,
    *,
    post_id: int,
    owner_user_id: str,
    facebook_page_id: str,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
    now: datetime | None = None,
) -> JobLease | None:
    """Claim only the requested post under its expected owner and Page binding."""
    _validate_targeted_binding(post_id, owner_user_id, facebook_page_id)
    return _claim_job(
        db,
        worker_id,
        target_binding=(post_id, owner_user_id, facebook_page_id),
        lease_seconds=lease_seconds,
        now=now,
    )


def _fenced_update(
    db: Session,
    lease: JobLease,
    values: dict[str, object],
    *,
    now: datetime | None = None,
) -> bool:
    checked_at = _utc_datetime(now) if now is not None else _database_now(db)
    lease_expiry_check = (
        FacebookVideoJob.worker_lease_expires_at > checked_at
        if now is not None
        else FacebookVideoJob.worker_lease_expires_at > _database_clock(db)
    )
    update_values = dict(values)
    update_values.setdefault("updated_at", checked_at)
    statement = (
        update(FacebookVideoJob)
        .where(
            FacebookVideoJob.post_id == lease.post_id,
            FacebookVideoJob.worker_lease_owner == lease.worker_id,
            FacebookVideoJob.lease_generation == lease.generation,
            FacebookVideoJob.state.in_(("queued", "processing")),
            lease_expiry_check,
        )
        .values(**update_values)
        .execution_options(synchronize_session=False)
    )
    try:
        result = db.execute(statement)
    except SQLAlchemyError:
        _raise_database_error(db, "Could not persist a fenced worker update.")

    if result.rowcount != 1:
        _rollback(db, "The worker lease was stale.")
        return False
    _commit(db, "Could not commit a fenced worker update.")
    return True


def renew_job_lease(
    db: Session,
    lease: JobLease,
    *,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
    now: datetime | None = None,
) -> bool:
    if lease_seconds < 1:
        raise ValueError("lease_seconds must be positive.")
    renewed_at = _utc_datetime(now) if now is not None else _database_now(db)
    return _fenced_update(
        db,
        lease,
        {
            "worker_lease_expires_at": renewed_at + timedelta(seconds=lease_seconds),
            "updated_at": renewed_at,
        },
        now=now,
    )


def release_job_lease(
    db: Session,
    lease: JobLease,
    *,
    next_poll_at: datetime | None,
    error_code: str | None,
    error_message: str | None,
    last_polled_at: datetime | None = None,
    now: datetime | None = None,
) -> bool:
    checked_at = _utc_datetime(now) if now is not None else _database_now(db)
    values: dict[str, object] = {
        "worker_lease_owner": None,
        "worker_lease_expires_at": None,
        "next_poll_at": (
            _utc_datetime(next_poll_at) if next_poll_at is not None else None
        ),
        "error_code": error_code,
        "error_message": error_message,
        "updated_at": checked_at,
    }
    if last_polled_at is not None:
        values["last_polled_at"] = _utc_datetime(last_polled_at)
    return _fenced_update(
        db,
        lease,
        values,
        now=now,
    )


def _load_claimed_job(
    db: Session,
    lease: JobLease,
    *,
    now: datetime | None,
) -> FacebookVideoJob | None:
    expiry_check = (
        FacebookVideoJob.worker_lease_expires_at > _utc_datetime(now)
        if now is not None
        else FacebookVideoJob.worker_lease_expires_at > _database_clock(db)
    )
    try:
        return db.scalar(
            select(FacebookVideoJob).where(
                FacebookVideoJob.post_id == lease.post_id,
                FacebookVideoJob.worker_lease_owner == lease.worker_id,
                FacebookVideoJob.lease_generation == lease.generation,
                FacebookVideoJob.state.in_(("queued", "processing")),
                expiry_check,
            ).execution_options(populate_existing=True)
        )
    except SQLAlchemyError:
        _raise_database_error(db, "Could not load the claimed Facebook video job.")


def _file_identity_matches(left: os.stat_result, right: os.stat_result) -> bool:
    return left.st_dev == right.st_dev and left.st_ino == right.st_ino


def _open_verified_video_file(asset: MediaAsset) -> BinaryIO:
    file_descriptor: int | None = None
    media_file: BinaryIO | None = None
    returned_file = False
    try:
        storage_root = Path(get_media_storage_dir()).resolve(strict=True)
        media_path = storage_root / asset.storage_key
        initial_stat = media_path.lstat()
        if (
            stat.S_ISLNK(initial_stat.st_mode)
            or not stat.S_ISREG(initial_stat.st_mode)
        ):
            raise _PreflightError(
                "media_file_unsafe",
                "The registered video file path is unsafe.",
                retryable=False,
            )

        open_flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
        open_flags |= getattr(os, "O_NOFOLLOW", 0)
        file_descriptor = os.open(str(media_path), open_flags)
        opened_stat = os.fstat(file_descriptor)
        path_stat = media_path.lstat()
        if (
            stat.S_ISLNK(path_stat.st_mode)
            or not stat.S_ISREG(opened_stat.st_mode)
            or not _file_identity_matches(initial_stat, opened_stat)
            or not _file_identity_matches(opened_stat, path_stat)
        ):
            raise _PreflightError(
                "media_file_unsafe",
                "The registered video file path is unsafe.",
                retryable=False,
            )
        if opened_stat.st_size != asset.file_size:
            raise _PreflightError(
                "media_file_invalid",
                "The registered video file does not match its stored size.",
                retryable=False,
            )

        media_file = os.fdopen(file_descriptor, "rb")
        file_descriptor = None
        try:
            detected_type, extension, mime_type = _media_type_from_signature(
                media_file.read(12)
            )
        except MediaUploadError:
            raise _PreflightError(
                "media_file_invalid",
                "The registered video file is not a supported MP4.",
                retryable=False,
            ) from None
        if (detected_type, extension, mime_type) != (
            "video",
            ".mp4",
            "video/mp4",
        ):
            raise _PreflightError(
                "media_file_invalid",
                "The registered video file is not a supported MP4.",
                retryable=False,
            )

        media_file.seek(0)
        digest = hashlib.sha256()
        bytes_read = 0
        while True:
            chunk = media_file.read(UPLOAD_CHUNK_BYTES)
            if not chunk:
                break
            digest.update(chunk)
            bytes_read += len(chunk)

        final_stat = os.fstat(media_file.fileno())
        final_path_stat = media_path.lstat()
        if (
            bytes_read != asset.file_size
            or final_stat.st_size != opened_stat.st_size
            or final_stat.st_mtime_ns != opened_stat.st_mtime_ns
            or final_stat.st_ctime_ns != opened_stat.st_ctime_ns
            or not _file_identity_matches(opened_stat, final_stat)
            or not _file_identity_matches(final_stat, final_path_stat)
            or stat.S_ISLNK(final_path_stat.st_mode)
        ):
            raise _PreflightError(
                "media_file_unsafe",
                "The registered video file changed during validation.",
                retryable=False,
            )
        if digest.hexdigest() != asset.sha256_hex:
            raise _PreflightError(
                "media_file_invalid",
                "The registered video file does not match its stored integrity metadata.",
                retryable=False,
            )

        media_file.seek(0)
        returned_file = True
        return media_file
    except _PreflightError:
        raise
    except FileNotFoundError:
        raise _PreflightError(
            "media_file_unavailable",
            "The registered Facebook video file is unavailable.",
            retryable=False,
        ) from None
    except OSError:
        raise _PreflightError(
            "media_file_unavailable",
            "The registered Facebook video file could not be checked.",
            retryable=True,
        ) from None
    finally:
        if file_descriptor is not None:
            os.close(file_descriptor)
        if media_file is not None and not returned_file:
            media_file.close()


@contextmanager
def _verified_video_stream(asset: MediaAsset) -> Iterator[BinaryIO]:
    """Future submitters and delivery handlers must serve this stream, not reopen its path."""
    media_file = _open_verified_video_file(asset)
    try:
        yield media_file
    finally:
        media_file.close()


def _validate_preflight(db: Session, job: FacebookVideoJob) -> None:
    post = db.scalar(
        select(Post)
        .where(Post.id == job.post_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if (
        post is None
        or post.owner_user_id != job.owner_user_id
        or post.facebook_page_id != job.facebook_page_id
        or post.media_asset_id != job.media_asset_id
        or post.platform != "facebook"
        or post.media_type != "video"
        or post.status != "pending"
        or post.facebook_video_id is not None
        or post.facebook_post_id is not None
    ):
        raise _PreflightError(
            "post_binding_invalid",
            "The Facebook video post binding is no longer valid.",
            retryable=False,
        )

    asset = db.scalar(
        select(MediaAsset).where(
            MediaAsset.id == job.media_asset_id,
            MediaAsset.owner_user_id == job.owner_user_id,
        ).execution_options(populate_existing=True)
    )
    if (
        asset is None
        or asset.media_type != "video"
        or asset.mime_type != "video/mp4"
        or not MEDIA_STORAGE_KEY_PATTERN.fullmatch(asset.storage_key or "")
    ):
        raise _PreflightError(
            "media_asset_invalid",
            "The registered Facebook video asset is unavailable or invalid.",
            retryable=False,
        )

    from instagram_sync_dispatch import video_authorized
    if not video_authorized(db, post):
        raise _PreflightError("auto_sync_not_authorized", "Auto sync authorization expired.", retryable=False)

    with _verified_video_stream(asset):
        pass

    credential = db.scalar(
        select(FacebookPageCredential)
        .where(
            FacebookPageCredential.internal_user_id == job.owner_user_id,
            FacebookPageCredential.page_id == job.facebook_page_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if (
        credential is None
        or not credential.is_active
        or not credential.encrypted_access_token
    ):
        raise _PreflightError(
            "page_connection_unavailable",
            "The owner-specific Facebook Page connection is unavailable.",
            retryable=True,
        )
    expires_at = credential.token_expires_at
    if expires_at is not None and _utc_datetime(expires_at) <= _database_now(db):
        raise _PreflightError(
            "page_connection_expired",
            "The owner-specific Facebook Page credential has expired.",
            retryable=True,
        )
    try:
        access_token = get_facebook_page_access_token(
            db,
            job.owner_user_id,
            job.facebook_page_id,
        )
    except FacebookCredentialError:
        raise _PreflightError(
            "page_connection_unavailable",
            "The owner-specific Facebook Page credential cannot be used.",
            retryable=True,
        ) from None
    if not access_token:
        raise _PreflightError(
            "page_connection_unavailable",
            "The owner-specific Facebook Page credential cannot be used.",
            retryable=True,
        )
    del access_token


def mark_external_request_started(
    db: Session,
    lease: JobLease,
    *,
    now: datetime | None = None,
) -> bool:
    job = _load_claimed_job(db, lease, now=now)
    if job is None:
        _rollback(db, "The worker lease is no longer current.")
        return False
    if (
        job.state != "queued"
        or job.phase != "preflight"
        or job.external_request_started_at is not None
    ):
        _rollback(db, "The Facebook video job is no longer in preflight.")
        return False

    try:
        _validate_preflight(db, job)
    except SQLAlchemyError:
        _raise_database_error(db, "Could not revalidate the Facebook video preflight.")

    marker_time = _utc_datetime(now) if now is not None else _database_clock(db)
    lease_expiry_check = (
        FacebookVideoJob.worker_lease_expires_at > _utc_datetime(now)
        if now is not None
        else FacebookVideoJob.worker_lease_expires_at > _database_clock(db)
    )
    statement = (
        update(FacebookVideoJob)
        .where(
            FacebookVideoJob.post_id == lease.post_id,
            FacebookVideoJob.owner_user_id == job.owner_user_id,
            FacebookVideoJob.facebook_page_id == job.facebook_page_id,
            FacebookVideoJob.media_asset_id == job.media_asset_id,
            FacebookVideoJob.platform == "facebook",
            FacebookVideoJob.media_type == "video",
            FacebookVideoJob.worker_lease_owner == lease.worker_id,
            FacebookVideoJob.lease_generation == lease.generation,
            FacebookVideoJob.state == "queued",
            FacebookVideoJob.phase == "preflight",
            FacebookVideoJob.external_request_started_at.is_(None),
            lease_expiry_check,
        )
        .values(
            state="processing",
            phase="submitting",
            external_request_started_at=marker_time,
            next_poll_at=None,
            error_code=None,
            error_message=None,
            updated_at=marker_time,
        )
        .execution_options(synchronize_session=False)
    )
    try:
        result = db.execute(statement)
    except SQLAlchemyError:
        _raise_database_error(db, "Could not persist the Facebook video request marker.")
    if result.rowcount != 1:
        _rollback(db, "The worker lease was stale before the request marker.")
        return False

    _commit(db, "Could not commit the Facebook video request marker.")
    return True


def _set_failed(
    db: Session,
    lease: JobLease,
    error_code: str,
    error_message: str,
    *,
    now: datetime | None,
) -> bool:
    failed_at = _utc_datetime(now) if now is not None else _database_now(db)
    return _fenced_update(
        db,
        lease,
        {
            "state": "failed",
            "completed_at": failed_at,
            "error_code": error_code,
            "error_message": error_message,
            "worker_lease_owner": None,
            "worker_lease_expires_at": None,
            "updated_at": failed_at,
        },
        now=now,
    )


def persist_submitted_video_id(
    session_factory: Callable[[], Session],
    lease: JobLease,
    *,
    owner_user_id: str,
    facebook_page_id: str,
    media_asset_id: str,
    video_id: str,
    now: datetime | None = None,
) -> str:
    if not is_valid_facebook_video_id(video_id):
        return "conflict"

    checked_at = _utc_datetime(now) if now is not None else None
    with session_factory() as db:
        expiry_check = (
            FacebookVideoJob.worker_lease_expires_at > checked_at
            if checked_at is not None
            else FacebookVideoJob.worker_lease_expires_at > _database_clock(db)
        )
        try:
            job = db.scalar(
                select(FacebookVideoJob)
                .where(
                    FacebookVideoJob.post_id == lease.post_id,
                    FacebookVideoJob.owner_user_id == owner_user_id,
                    FacebookVideoJob.facebook_page_id == facebook_page_id,
                    FacebookVideoJob.media_asset_id == media_asset_id,
                    FacebookVideoJob.platform == "facebook",
                    FacebookVideoJob.media_type == "video",
                    FacebookVideoJob.state == "processing",
                    FacebookVideoJob.phase == "submitting",
                    FacebookVideoJob.external_request_started_at.is_not(None),
                    FacebookVideoJob.worker_lease_owner == lease.worker_id,
                    FacebookVideoJob.lease_generation == lease.generation,
                    expiry_check,
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if job is None:
                _rollback(db, "The video ID persistence lease is stale.")
                return "stale"

            post = db.scalar(
                select(Post)
                .where(
                    Post.id == lease.post_id,
                    Post.owner_user_id == owner_user_id,
                    Post.facebook_page_id == facebook_page_id,
                    Post.media_asset_id == media_asset_id,
                    Post.platform == "facebook",
                    Post.media_type == "video",
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if post is None:
                _rollback(db, "The video ID persistence binding is invalid.")
                return "conflict"
            if post.facebook_video_id is not None:
                _rollback(db, "The post already has a Facebook video ID.")
                return "conflict"

            persisted_at = checked_at if checked_at is not None else _database_now(db)
            post_update = db.execute(
                update(Post)
                .where(
                    Post.id == lease.post_id,
                    Post.owner_user_id == owner_user_id,
                    Post.facebook_page_id == facebook_page_id,
                    Post.media_asset_id == media_asset_id,
                    Post.platform == "facebook",
                    Post.media_type == "video",
                    Post.facebook_video_id.is_(None),
                )
                .values(facebook_video_id=video_id)
                .execution_options(synchronize_session=False)
            )
            if post_update.rowcount != 1:
                _rollback(db, "The post changed before the video ID was persisted.")
                return "conflict"

            reconciliation_deadline = (
                _utc_datetime(job.external_request_started_at)
                + timedelta(seconds=RECONCILIATION_WINDOW_SECONDS)
            )
            next_poll_at = min(
                persisted_at
                + timedelta(
                    seconds=backoff_delay_seconds(max(1, job.claim_count))
                ),
                reconciliation_deadline,
            )
            job_update = db.execute(
                update(FacebookVideoJob)
                .where(
                    FacebookVideoJob.post_id == lease.post_id,
                    FacebookVideoJob.owner_user_id == owner_user_id,
                    FacebookVideoJob.facebook_page_id == facebook_page_id,
                    FacebookVideoJob.media_asset_id == media_asset_id,
                    FacebookVideoJob.platform == "facebook",
                    FacebookVideoJob.media_type == "video",
                    FacebookVideoJob.state == "processing",
                    FacebookVideoJob.phase == "submitting",
                    FacebookVideoJob.external_request_started_at.is_not(None),
                    FacebookVideoJob.worker_lease_owner == lease.worker_id,
                    FacebookVideoJob.lease_generation == lease.generation,
                    expiry_check,
                )
                .values(
                    phase="processing",
                    next_poll_at=next_poll_at,
                    last_polled_at=None,
                    error_code=None,
                    error_message=None,
                    worker_lease_owner=None,
                    worker_lease_expires_at=None,
                    updated_at=persisted_at,
                )
                .execution_options(synchronize_session=False)
            )
            if job_update.rowcount != 1:
                _rollback(db, "The video ID persistence lease became stale.")
                return "stale"

            try:
                db.commit()
            except IntegrityError:
                _rollback(db, "The Facebook video ID conflicts with another post.")
                return "conflict"
            except SQLAlchemyError:
                _raise_database_error(
                    db,
                    "Could not atomically persist the Facebook video ID.",
                )
        except IntegrityError:
            _rollback(db, "The Facebook video ID conflicts with another post.")
            return "conflict"
        except SQLAlchemyError:
            _raise_database_error(
                db,
                "Could not atomically persist the Facebook video ID.",
            )

    return "persisted"


def _set_reconciliation_required(
    db: Session,
    lease: JobLease,
    *,
    now: datetime | None,
    error_code: str = "submission_outcome_uncertain",
    error_message: str = (
        "A prior Facebook request may have been sent; automatic resubmission "
        "is blocked."
    ),
) -> bool:
    updated_at = _utc_datetime(now) if now is not None else _database_now(db)
    return _fenced_update(
        db,
        lease,
        {
            "state": "reconciliation_required",
            "next_poll_at": None,
            "error_code": error_code,
            "error_message": error_message,
            "worker_lease_owner": None,
            "worker_lease_expires_at": None,
            "updated_at": updated_at,
        },
        now=now,
    )


def _defer_claim(
    db: Session,
    job: FacebookVideoJob,
    lease: JobLease,
    *,
    outcome: str,
    error_code: str,
    error_message: str,
    polled: bool = False,
    now: datetime | None,
) -> WorkerCycleResult:
    deferred_at = _utc_datetime(now) if now is not None else _database_now(db)
    deadline = None
    if job.external_request_started_at is not None:
        deadline = _utc_datetime(job.external_request_started_at) + timedelta(
            seconds=RECONCILIATION_WINDOW_SECONDS
        )
        if deferred_at >= deadline:
            updated = _set_reconciliation_required(
                db,
                lease,
                now=now,
                error_code="reconciliation_deadline_expired",
                error_message=(
                    "Facebook publication could not be verified within 24 hours; "
                    "manual reconciliation is required."
                ),
            )
            return WorkerCycleResult(
                "reconciliation_required" if updated else "stale",
                lease.post_id,
            )
    due_at = deferred_at + timedelta(
        seconds=backoff_delay_seconds(max(1, job.claim_count))
    )
    if deadline is not None:
        due_at = min(due_at, deadline)
    updated = release_job_lease(
        db,
        lease,
        next_poll_at=due_at,
        error_code=error_code,
        error_message=error_message,
        last_polled_at=deferred_at if polled else None,
        now=now,
    )
    return WorkerCycleResult(outcome if updated else "stale", lease.post_id)


def _verification_error_message(outcome: str) -> str:
    messages = {
        "processing": "Facebook video processing or publication is still pending.",
        "transient_error": "Facebook video status could not be checked temporarily.",
        "rate_limited": "Facebook rate-limited the video status check.",
        "permission_error": (
            "The connected Page credential cannot read the Page Feed; reconnect "
            "with the required Facebook Page permissions."
        ),
        "expired_credentials": (
            "The connected Facebook Page credential has expired; reconnect the Page."
        ),
        "credential_unavailable": (
            "The owner-specific Facebook Page credential is unavailable."
        ),
        "uncertain": (
            "Facebook returned uncertain publication evidence; automatic "
            "resubmission is blocked."
        ),
    }
    return messages.get(
        outcome,
        "Facebook publication could not be verified; automatic resubmission is blocked.",
    )


def _persist_verified_publication(
    session_factory: Callable[[], Session],
    lease: JobLease,
    *,
    owner_user_id: str,
    facebook_page_id: str,
    media_asset_id: str,
    video_id: str,
    facebook_post_id: str,
    permalink: str,
    now: datetime | None,
) -> str:
    if not is_valid_facebook_video_id(video_id):
        return "conflict"
    checked_at = _utc_datetime(now) if now is not None else None
    with session_factory() as db:
        expiry_check = (
            FacebookVideoJob.worker_lease_expires_at > checked_at
            if checked_at is not None
            else FacebookVideoJob.worker_lease_expires_at > _database_clock(db)
        )
        try:
            job = db.scalar(
                select(FacebookVideoJob)
                .where(
                    FacebookVideoJob.post_id == lease.post_id,
                    FacebookVideoJob.owner_user_id == owner_user_id,
                    FacebookVideoJob.facebook_page_id == facebook_page_id,
                    FacebookVideoJob.media_asset_id == media_asset_id,
                    FacebookVideoJob.platform == "facebook",
                    FacebookVideoJob.media_type == "video",
                    FacebookVideoJob.state == "processing",
                    FacebookVideoJob.phase.in_(("processing", "publishing")),
                    FacebookVideoJob.external_request_started_at.is_not(None),
                    FacebookVideoJob.worker_lease_owner == lease.worker_id,
                    FacebookVideoJob.lease_generation == lease.generation,
                    expiry_check,
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if job is None:
                _rollback(db, "The publication verification lease is stale.")
                return "stale"

            post = db.scalar(
                select(Post)
                .where(
                    Post.id == lease.post_id,
                    Post.owner_user_id == owner_user_id,
                    Post.facebook_page_id == facebook_page_id,
                    Post.media_asset_id == media_asset_id,
                    Post.platform == "facebook",
                    Post.media_type == "video",
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if post is None or post.facebook_video_id != video_id:
                _rollback(db, "The verified Facebook video binding is invalid.")
                return "conflict"
            if (
                post.facebook_post_id not in {None, facebook_post_id}
                or post.facebook_permalink not in {None, permalink}
                or post.status not in {"pending", "publishing", "published"}
                or post.facebook_status
                not in {None, "pending", "publishing", "published"}
            ):
                _rollback(db, "The verified Facebook post conflicts with stored state.")
                return "conflict"

            verified_at = checked_at if checked_at is not None else _database_now(db)
            post.status = "published"
            post.facebook_status = "published"
            post.facebook_post_id = facebook_post_id
            post.facebook_permalink = permalink
            if post.published_at is None:
                post.published_at = verified_at

            result = db.execute(
                update(FacebookVideoJob)
                .where(
                    FacebookVideoJob.post_id == lease.post_id,
                    FacebookVideoJob.owner_user_id == owner_user_id,
                    FacebookVideoJob.facebook_page_id == facebook_page_id,
                    FacebookVideoJob.media_asset_id == media_asset_id,
                    FacebookVideoJob.platform == "facebook",
                    FacebookVideoJob.media_type == "video",
                    FacebookVideoJob.state == "processing",
                    FacebookVideoJob.phase.in_(("processing", "publishing")),
                    FacebookVideoJob.external_request_started_at.is_not(None),
                    FacebookVideoJob.worker_lease_owner == lease.worker_id,
                    FacebookVideoJob.lease_generation == lease.generation,
                    expiry_check,
                )
                .values(
                    state="published",
                    phase="complete",
                    last_polled_at=verified_at,
                    next_poll_at=None,
                    completed_at=verified_at,
                    meta_publish_verified_at=verified_at,
                    error_code=None,
                    error_message=None,
                    worker_lease_owner=None,
                    worker_lease_expires_at=None,
                    updated_at=verified_at,
                )
                .execution_options(synchronize_session=False)
            )
            if result.rowcount != 1:
                _rollback(db, "The publication verification lease became stale.")
                return "stale"
            try:
                db.commit()
            except IntegrityError:
                _rollback(db, "The verified Facebook publication conflicts with stored data.")
                return "conflict"
            except SQLAlchemyError:
                _raise_database_error(
                    db,
                    "Could not atomically persist Facebook publication verification.",
                )
        except IntegrityError:
            _rollback(db, "The verified Facebook publication conflicts with stored data.")
            return "conflict"
        except SQLAlchemyError:
            _raise_database_error(
                db,
                "Could not atomically persist Facebook publication verification.",
            )
    return "published"


def _preflight_failure_result(
    db: Session,
    job: FacebookVideoJob,
    lease: JobLease,
    error: _PreflightError,
    *,
    now: datetime | None,
) -> WorkerCycleResult:
    from publishing import MAX_ATTEMPTS, is_managed
    if error.retryable and not (job.claim_count >= MAX_ATTEMPTS and is_managed(db, job.post_id)):
        return _defer_claim(
            db,
            job,
            lease,
            outcome="preflight_deferred",
            error_code=error.code,
            error_message=error.message,
            now=now,
        )
    updated = _set_failed(
        db,
        lease,
        error.code,
        error.message,
        now=now,
    )
    return WorkerCycleResult("failed" if updated else "stale", lease.post_id)


def _has_safely_persisted_video_id(
    job: FacebookVideoJob,
    post: Post | None,
) -> bool:
    return (
        post is not None
        and post.owner_user_id == job.owner_user_id
        and post.facebook_page_id == job.facebook_page_id
        and post.media_asset_id == job.media_asset_id
        and post.platform == "facebook"
        and post.media_type == "video"
        and is_valid_facebook_video_id(post.facebook_video_id)
    )


def process_claimed_job(
    session_factory: Callable[[], Session],
    lease: JobLease,
    *,
    authorization: TargetedExecutionAuthorization | None = None,
    now: datetime | None = None,
) -> WorkerCycleResult:
    if authorization is not None and (
        authorization._issuer is not _TARGETED_EXECUTION_ISSUER
        or not authorization.was_consumed()
        or authorization.post_id != lease.post_id
        or authorization.worker_id != lease.worker_id
    ):
        return WorkerCycleResult("unauthorized", lease.post_id)

    allow_meta_submission = (
        meta_video_submission_enabled()
        if authorization is None
        else authorization.allow_meta_submission
    )
    allow_meta_polling = (
        meta_video_polling_enabled()
        if authorization is None
        else authorization.allow_meta_polling
    )

    with session_factory() as db:
        job = _load_claimed_job(db, lease, now=now)
        if job is None:
            _rollback(db, "The worker lease is no longer current.")
            return WorkerCycleResult("stale", lease.post_id)
        if authorization is not None and (
            job.owner_user_id != authorization.owner_user_id
            or job.facebook_page_id != authorization.facebook_page_id
        ):
            _rollback(db, "The targeted job binding did not match its authorization.")
            return WorkerCycleResult("unauthorized", lease.post_id)

        try:
            post = db.scalar(select(Post).where(Post.id == job.post_id))
        except SQLAlchemyError:
            _raise_database_error(db, "Could not load the claimed Facebook video post.")
        if job.external_request_started_at is not None:
            if post is None:
                updated = _set_reconciliation_required(
                    db,
                    lease,
                    now=now,
                    error_code="post_binding_invalid",
                    error_message=(
                        "The Facebook post binding is unavailable; manual "
                        "reconciliation is required."
                    ),
                )
                return WorkerCycleResult(
                    "reconciliation_required" if updated else "stale",
                    lease.post_id,
                )
            if not _has_safely_persisted_video_id(job, post):
                video_id_is_missing = post.facebook_video_id is None
                updated = _set_reconciliation_required(
                    db,
                    lease,
                    now=now,
                    error_code=(
                        "submitted_video_id_unavailable"
                        if video_id_is_missing
                        else "video_id_binding_invalid"
                    ),
                    error_message=(
                        "A Facebook request may have been sent without a safely "
                        "persisted video ID; manual reconciliation is required."
                    ),
                )
                return WorkerCycleResult(
                    "reconciliation_required" if updated else "stale",
                    lease.post_id,
                )

            reconciliation_deadline = (
                _utc_datetime(job.external_request_started_at)
                + timedelta(seconds=RECONCILIATION_WINDOW_SECONDS)
            )
            checked_at = _utc_datetime(now) if now is not None else _database_now(db)
            if checked_at >= reconciliation_deadline:
                updated = _set_reconciliation_required(
                    db,
                    lease,
                    now=now,
                    error_code="reconciliation_deadline_expired",
                    error_message=(
                        "Facebook publication could not be verified within 24 hours; "
                        "manual reconciliation is required."
                    ),
                )
                return WorkerCycleResult(
                    "reconciliation_required" if updated else "stale",
                    lease.post_id,
                )
            if post is not None and post.facebook_video_id:
                if not allow_meta_polling:
                    return _defer_claim(
                        db,
                        job,
                        lease,
                        outcome="polling_disabled",
                        error_code="meta_video_polling_disabled",
                        error_message=(
                            "Facebook video polling is disabled; automatic "
                            "resubmission remains blocked."
                        ),
                        now=now,
                    )

                from facebook_video_verification import (
                    verify_authorized_facebook_video,
                )

                _rollback(db, "Could not release the video polling transaction.")
                verification = verify_authorized_facebook_video(
                    session_factory,
                    lease,
                    now=now,
                )
                if verification.outcome == "stale":
                    return WorkerCycleResult("stale", lease.post_id)
                if verification.outcome == "published":
                    if not verification.facebook_post_id or not verification.permalink:
                        verification_outcome = "uncertain"
                        verification_error = "verified_post_evidence_missing"
                    else:
                        try:
                            persistence = _persist_verified_publication(
                                session_factory,
                                lease,
                                owner_user_id=job.owner_user_id,
                                facebook_page_id=job.facebook_page_id,
                                media_asset_id=job.media_asset_id,
                                video_id=post.facebook_video_id,
                                facebook_post_id=verification.facebook_post_id,
                                permalink=verification.permalink,
                                now=now,
                            )
                        except WorkerDatabaseError:
                            persistence = "uncertain"
                        if persistence == "published":
                            return WorkerCycleResult(
                                "published",
                                lease.post_id,
                                post.facebook_video_id,
                            )
                        if persistence == "stale":
                            return WorkerCycleResult("stale", lease.post_id)
                        if persistence == "conflict":
                            with session_factory() as result_db:
                                updated = _set_reconciliation_required(
                                    result_db,
                                    lease,
                                    now=now,
                                    error_code="publication_binding_conflict",
                                    error_message=(
                                        "Facebook returned conflicting publication "
                                        "evidence; manual reconciliation is required."
                                    ),
                                )
                            return WorkerCycleResult(
                                "reconciliation_required" if updated else "stale",
                                lease.post_id,
                            )
                        verification_outcome = "uncertain"
                        verification_error = "publication_persistence_uncertain"
                else:
                    verification_outcome = verification.outcome
                    verification_error = (
                        verification.error_code or verification.outcome
                    )

                return _defer_claim(
                    db,
                    job,
                    lease,
                    outcome="verification_" + verification_outcome,
                    error_code=verification_error,
                    error_message=_verification_error_message(
                        verification_outcome
                    ),
                    polled=True,
                    now=now,
                )

        if post is not None and post.facebook_video_id:
            updated = _set_failed(
                db,
                lease,
                "video_id_without_request_marker",
                "A Facebook video ID exists without a request marker; submission is blocked.",
                now=now,
            )
            return WorkerCycleResult("failed" if updated else "stale", lease.post_id)

        if allow_meta_submission:
            binding = (
                job.owner_user_id,
                job.facebook_page_id,
                job.media_asset_id,
            )
            try:
                marker_committed = mark_external_request_started(
                    db,
                    lease,
                    now=now,
                )
            except _PreflightError as exc:
                return _preflight_failure_result(
                    db,
                    job,
                    lease,
                    exc,
                    now=now,
                )
            if not marker_committed:
                return WorkerCycleResult("stale", lease.post_id)
            job = _load_claimed_job(db, lease, now=now)
            if job is None:
                _rollback(db, "The worker lease changed after the request marker.")
                return WorkerCycleResult("stale", lease.post_id)
            from facebook_video_submission import (
                FacebookVideoSubmissionAuthorizationError,
                FacebookVideoSubmissionError,
                _issue_committed_external_request_authorization,
                submit_authorized_facebook_video,
            )

            authorization = _issue_committed_external_request_authorization(
                post_id=lease.post_id,
                owner_user_id=binding[0],
                facebook_page_id=binding[1],
                media_asset_id=binding[2],
                worker_id=lease.worker_id,
                lease_generation=lease.generation,
            )
            try:
                _rollback(db, "Could not release the video submission transaction.")
                submission = submit_authorized_facebook_video(
                    session_factory,
                    authorization,
                )
            except FacebookVideoSubmissionAuthorizationError:
                with session_factory() as result_db:
                    updated = _set_reconciliation_required(
                        result_db,
                        lease,
                        now=now,
                        error_code="submission_authorization_unavailable",
                        error_message=(
                            "A Facebook request may have been sent without a "
                            "persisted video ID; manual reconciliation is required."
                        ),
                    )
                return WorkerCycleResult(
                    "reconciliation_required" if updated else "stale",
                    lease.post_id,
                )
            except FacebookVideoSubmissionError as exc:
                with session_factory() as result_db:
                    if exc.uncertain:
                        updated = _set_reconciliation_required(
                            result_db,
                            lease,
                            now=now,
                            error_code=exc.code,
                            error_message=(
                                "A Facebook request may have been sent without a "
                                "persisted video ID; manual reconciliation is "
                                "required."
                            ),
                        )
                        outcome = "reconciliation_required"
                    else:
                        updated = _set_failed(
                            result_db,
                            lease,
                            exc.code,
                            "Facebook rejected the video submission.",
                            now=now,
                        )
                        outcome = "failed"
                return WorkerCycleResult(
                    outcome if updated else "stale",
                    lease.post_id,
                )
            try:
                persistence = persist_submitted_video_id(
                    session_factory,
                    lease,
                    owner_user_id=binding[0],
                    facebook_page_id=binding[1],
                    media_asset_id=binding[2],
                    video_id=submission.video_id,
                    now=now,
                )
            except WorkerDatabaseError:
                persistence = "uncertain"

            if persistence == "persisted":
                return WorkerCycleResult(
                    "video_id_persisted",
                    lease.post_id,
                    submission.video_id,
                )
            if persistence == "stale":
                return WorkerCycleResult("stale", lease.post_id)

            with session_factory() as result_db:
                if persistence == "conflict":
                    updated = _set_reconciliation_required(
                        result_db,
                        lease,
                        now=now,
                        error_code="video_id_conflict",
                        error_message=(
                            "The Facebook video ID conflicts with existing publication "
                            "data; manual reconciliation is required."
                        ),
                    )
                    outcome = "reconciliation_required"
                else:
                    current_job = _load_claimed_job(result_db, lease, now=now)
                    if current_job is None:
                        return WorkerCycleResult("stale", lease.post_id)
                    updated = _set_reconciliation_required(
                        result_db,
                        lease,
                        now=now,
                        error_code="video_id_persistence_uncertain",
                        error_message=(
                            "The Facebook request may have been sent without a "
                            "safely persisted video ID; manual reconciliation is "
                            "required."
                        ),
                    )
                    outcome = "reconciliation_required"
            return WorkerCycleResult(
                outcome if updated else "stale",
                lease.post_id,
            )

        try:
            _validate_preflight(db, job)
        except _PreflightError as exc:
            return _preflight_failure_result(
                db,
                job,
                lease,
                exc,
                now=now,
            )
        except SQLAlchemyError:
            _raise_database_error(db, "Could not validate the Facebook video preflight.")

        return _defer_claim(
            db,
            job,
            lease,
            outcome="submission_disabled",
            error_code="meta_video_submission_unverified",
            error_message=(
                "Facebook video submission remains disabled pending API verification."
            ),
            now=now,
        )


def run_once(
    session_factory: Callable[[], Session],
    worker_id: str,
    *,
    enabled: bool | None = None,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
    now: datetime | None = None,
) -> WorkerCycleResult:
    if enabled is None:
        enabled = is_worker_enabled()
    if not enabled:
        return WorkerCycleResult("disabled")

    with session_factory() as db:
        lease = claim_next_job(
            db,
            worker_id,
            lease_seconds=lease_seconds,
            now=now,
        )
    if lease is None:
        return WorkerCycleResult("idle")
    return process_claimed_job(session_factory, lease, now=now)


def run_authorized_job_once(
    session_factory: Callable[[], Session],
    authorization: TargetedExecutionAuthorization,
    *,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
    now: datetime | None = None,
) -> WorkerCycleResult:
    """Run one consumed authorization without scanning or falling back to other jobs."""
    if (
        not isinstance(authorization, TargetedExecutionAuthorization)
        or not authorization.consume()
    ):
        return WorkerCycleResult("unauthorized")

    with session_factory() as db:
        lease = _claim_target_job(
            db,
            authorization.worker_id,
            post_id=authorization.post_id,
            owner_user_id=authorization.owner_user_id,
            facebook_page_id=authorization.facebook_page_id,
            lease_seconds=lease_seconds,
            now=now,
        )
    if lease is None:
        return WorkerCycleResult("target_unavailable", authorization.post_id)
    return process_claimed_job(
        session_factory,
        lease,
        authorization=authorization,
        now=now,
    )
