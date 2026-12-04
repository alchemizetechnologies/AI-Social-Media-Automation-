import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import tempfile
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import BinaryIO
from urllib.parse import parse_qsl, urlencode

from sqlalchemy import select
from sqlalchemy.orm import Session

from facebook_video_worker import _PreflightError, _open_verified_video_file
from media_storage import (
    MAX_REEL_BYTES,
    MAX_VIDEO_BYTES,
    UPLOAD_CHUNK_BYTES,
    _public_media_base_url,
)
from models import FacebookPageCredential, FacebookVideoJob, MediaAsset, Post


FACEBOOK_VIDEO_MEDIA_SIGNING_SECRET_ENV = "FACEBOOK_VIDEO_MEDIA_SIGNING_SECRET"
BACKEND_SESSION_SIGNING_SECRET_ENV = "BACKEND_SESSION_SIGNING_KEY"
FACEBOOK_VIDEO_DELIVERY_MAX_SNAPSHOTS_ENV = (
    "FACEBOOK_VIDEO_DELIVERY_MAX_CONCURRENT_SNAPSHOTS"
)
FACEBOOK_VIDEO_DELIVERY_PATH = "/media/facebook-video/deliver"
FACEBOOK_VIDEO_DELIVERY_PURPOSE = "facebook-video-media-delivery"
FACEBOOK_VIDEO_DELIVERY_TTL_SECONDS = 900
DEFAULT_MAX_CONCURRENT_SNAPSHOTS = 2
MAX_CONCURRENT_SNAPSHOTS = 4
_TOKEN_VERSION = 1
_TOKEN_DOMAIN = b"facebook-video-media-delivery:v1:"
_TOKEN_PART_PATTERN = re.compile(r"[A-Za-z0-9_-]+\Z")


class FacebookVideoDeliveryConfigurationError(RuntimeError):
    pass


class InvalidFacebookVideoCapability(ValueError):
    pass


class FacebookVideoDeliveryFileError(RuntimeError):
    pass


class VideoSnapshotCapacityError(RuntimeError):
    pass


class _VideoSnapshotLease:
    def __init__(self, gate: "VideoSnapshotCapacityGate") -> None:
        self._gate = gate
        self._lock = threading.Lock()
        self._released = False

    def release(self) -> None:
        with self._lock:
            if self._released:
                return
            self._released = True
        self._gate._release()


class VideoSnapshotCapacityGate:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._semaphore: threading.BoundedSemaphore | None = None
        self._capacity: int | None = None
        self._active_slots = 0

    @property
    def active_slots(self) -> int:
        with self._lock:
            return self._active_slots

    def acquire(self) -> _VideoSnapshotLease:
        raw_capacity = os.environ.get(
            FACEBOOK_VIDEO_DELIVERY_MAX_SNAPSHOTS_ENV,
            str(DEFAULT_MAX_CONCURRENT_SNAPSHOTS),
        )
        try:
            requested_capacity = int(raw_capacity)
        except (TypeError, ValueError):
            raise FacebookVideoDeliveryConfigurationError(
                "Facebook video media delivery is not configured."
            ) from None
        if not 1 <= requested_capacity <= MAX_CONCURRENT_SNAPSHOTS:
            raise FacebookVideoDeliveryConfigurationError(
                "Facebook video media delivery is not configured."
            )

        with self._lock:
            if self._semaphore is None:
                self._semaphore = threading.BoundedSemaphore(requested_capacity)
                self._capacity = requested_capacity
            elif self._capacity != requested_capacity:
                raise FacebookVideoDeliveryConfigurationError(
                    "Facebook video media delivery is not configured."
                )
            if not self._semaphore.acquire(blocking=False):
                raise VideoSnapshotCapacityError()
            self._active_slots += 1
        return _VideoSnapshotLease(self)

    def _release(self) -> None:
        with self._lock:
            if self._semaphore is None or self._active_slots < 1:
                raise RuntimeError("Video snapshot capacity lease is unbalanced.")
            self._active_slots -= 1
            self._semaphore.release()


class VerifiedVideoSnapshot:
    def __init__(
        self,
        stream: BinaryIO,
        lease: _VideoSnapshotLease,
    ) -> None:
        self.stream = stream
        self._lease = lease
        self._lock = threading.Lock()
        self._closed = False

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        try:
            self.stream.close()
        finally:
            self._lease.release()


@dataclass(frozen=True)
class FacebookVideoMediaCapability:
    post_id: int
    owner_user_id: str
    facebook_page_id: str
    media_asset_id: str
    expires_at: int


def _signing_secret() -> bytes:
    value = os.environ.get(FACEBOOK_VIDEO_MEDIA_SIGNING_SECRET_ENV, "")
    secret = value.encode("utf-8")
    if len(secret) < 32:
        raise FacebookVideoDeliveryConfigurationError(
            "Facebook video media delivery is not configured."
        )

    session_secret = os.environ.get(BACKEND_SESSION_SIGNING_SECRET_ENV, "")
    if session_secret and hmac.compare_digest(
        secret,
        session_secret.encode("utf-8"),
    ):
        raise FacebookVideoDeliveryConfigurationError(
            "Facebook video media delivery is not configured."
        )
    return secret


def _base64url_encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _base64url_decode(value: str) -> bytes:
    if not value or _TOKEN_PART_PATTERN.fullmatch(value) is None:
        raise InvalidFacebookVideoCapability()
    padding = "=" * (-len(value) % 4)
    try:
        return base64.urlsafe_b64decode(value + padding)
    except (ValueError, TypeError):
        raise InvalidFacebookVideoCapability() from None


def _job_binding_is_valid(
    job: FacebookVideoJob | None,
    post: Post | None,
    asset: MediaAsset | None,
) -> bool:
    if job is None or post is None or asset is None:
        return False
    return (
        job.platform == "facebook"
        and job.media_type == "video"
        and post.id == job.post_id
        and post.owner_user_id == job.owner_user_id
        and post.facebook_page_id == job.facebook_page_id
        and post.media_asset_id == job.media_asset_id
        and post.platform == "facebook"
        and post.media_type == "video"
        and asset.id == job.media_asset_id
        and asset.owner_user_id == job.owner_user_id
        and asset.media_type == "video"
        and asset.mime_type == "video/mp4"
        and 0 < asset.file_size <= MAX_VIDEO_BYTES
    )


def _load_job_binding(
    db: Session,
    *,
    post_id: int,
    owner_user_id: str,
    facebook_page_id: str,
    media_asset_id: str,
) -> tuple[FacebookVideoJob, Post, MediaAsset] | None:
    job = db.scalar(
        select(FacebookVideoJob).where(
            FacebookVideoJob.post_id == post_id,
            FacebookVideoJob.owner_user_id == owner_user_id,
            FacebookVideoJob.facebook_page_id == facebook_page_id,
            FacebookVideoJob.media_asset_id == media_asset_id,
        )
    )
    post = db.scalar(select(Post).where(Post.id == post_id))
    asset = db.scalar(
        select(MediaAsset).where(
            MediaAsset.id == media_asset_id,
            MediaAsset.owner_user_id == owner_user_id,
        )
    )
    if (
        not _job_binding_is_valid(job, post, asset)
        or job is None
        or post is None
        or asset is None
    ):
        return None
    return job, post, asset


def _create_capability_token(
    *,
    post_id: int,
    owner_user_id: str,
    facebook_page_id: str,
    media_asset_id: str,
    expires_at: int,
) -> str:
    payload = {
        "v": _TOKEN_VERSION,
        "purpose": FACEBOOK_VIDEO_DELIVERY_PURPOSE,
        "post_id": post_id,
        "owner_user_id": owner_user_id,
        "facebook_page_id": facebook_page_id,
        "media_asset_id": media_asset_id,
        "expires_at": expires_at,
        "nonce": secrets.token_urlsafe(16),
    }
    encoded_payload = _base64url_encode(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    )
    signature = hmac.new(
        _signing_secret(),
        _TOKEN_DOMAIN + encoded_payload.encode("ascii"),
        hashlib.sha256,
    ).digest()
    return "{}.{}".format(encoded_payload, _base64url_encode(signature))


def create_facebook_video_delivery_url(
    db: Session,
    post_id: int,
    *,
    now: datetime | None = None,
) -> str:
    job = db.scalar(
        select(FacebookVideoJob).where(FacebookVideoJob.post_id == post_id)
    )
    if job is None:
        raise InvalidFacebookVideoCapability()
    binding = _load_job_binding(
        db,
        post_id=job.post_id,
        owner_user_id=job.owner_user_id,
        facebook_page_id=job.facebook_page_id,
        media_asset_id=job.media_asset_id,
    )
    if binding is None:
        raise InvalidFacebookVideoCapability()
    job, _post, _asset = binding
    if job.state not in {"queued", "processing"}:
        raise InvalidFacebookVideoCapability()

    issued_at = now or datetime.now(timezone.utc)
    if issued_at.tzinfo is None:
        issued_at = issued_at.replace(tzinfo=timezone.utc)
    expires_at = int(issued_at.timestamp()) + FACEBOOK_VIDEO_DELIVERY_TTL_SECONDS
    capability = _create_capability_token(
        post_id=job.post_id,
        owner_user_id=job.owner_user_id,
        facebook_page_id=job.facebook_page_id,
        media_asset_id=job.media_asset_id,
        expires_at=expires_at,
    )
    return "{}/{}?{}".format(
        _public_media_base_url(),
        FACEBOOK_VIDEO_DELIVERY_PATH.lstrip("/"),
        urlencode({"cap": capability}),
    )


def _decode_and_verify_capability(
    capability: str,
    *,
    now: datetime | None = None,
) -> FacebookVideoMediaCapability:
    if not isinstance(capability, str) or len(capability) > 4096:
        raise InvalidFacebookVideoCapability()
    parts = capability.split(".")
    if len(parts) != 2:
        raise InvalidFacebookVideoCapability()
    encoded_payload, encoded_signature = parts
    if _TOKEN_PART_PATTERN.fullmatch(encoded_payload) is None:
        raise InvalidFacebookVideoCapability()
    supplied_signature = _base64url_decode(encoded_signature)
    expected_signature = hmac.new(
        _signing_secret(),
        _TOKEN_DOMAIN + encoded_payload.encode("ascii"),
        hashlib.sha256,
    ).digest()
    if not hmac.compare_digest(supplied_signature, expected_signature):
        raise InvalidFacebookVideoCapability()

    try:
        payload = json.loads(_base64url_decode(encoded_payload))
    except (UnicodeDecodeError, ValueError, TypeError):
        raise InvalidFacebookVideoCapability() from None
    expected_fields = {
        "v",
        "purpose",
        "post_id",
        "owner_user_id",
        "facebook_page_id",
        "media_asset_id",
        "expires_at",
        "nonce",
    }
    if not isinstance(payload, dict) or set(payload) != expected_fields:
        raise InvalidFacebookVideoCapability()
    version = payload["v"]
    purpose = payload["purpose"]
    post_id = payload["post_id"]
    owner_user_id = payload["owner_user_id"]
    facebook_page_id = payload["facebook_page_id"]
    media_asset_id = payload["media_asset_id"]
    expires_at = payload["expires_at"]
    nonce = payload["nonce"]
    if (
        isinstance(version, bool)
        or version != _TOKEN_VERSION
        or purpose != FACEBOOK_VIDEO_DELIVERY_PURPOSE
        or isinstance(post_id, bool)
        or not isinstance(post_id, int)
        or post_id < 1
        or not isinstance(owner_user_id, str)
        or not owner_user_id
        or not isinstance(facebook_page_id, str)
        or not facebook_page_id
        or not isinstance(media_asset_id, str)
        or not media_asset_id
        or not isinstance(nonce, str)
        or len(nonce) < 20
        or isinstance(expires_at, bool)
        or not isinstance(expires_at, int)
    ):
        raise InvalidFacebookVideoCapability()

    current_time = now or datetime.now(timezone.utc)
    if current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=timezone.utc)
    current_timestamp = int(current_time.timestamp())
    if (
        expires_at <= current_timestamp
        or expires_at > current_timestamp + FACEBOOK_VIDEO_DELIVERY_TTL_SECONDS
    ):
        raise InvalidFacebookVideoCapability()
    return FacebookVideoMediaCapability(
        post_id=post_id,
        owner_user_id=owner_user_id,
        facebook_page_id=facebook_page_id,
        media_asset_id=media_asset_id,
        expires_at=expires_at,
    )


def resolve_facebook_video_delivery_asset(
    db: Session,
    capability: str,
    *,
    now: datetime | None = None,
) -> MediaAsset:
    payload = _decode_and_verify_capability(capability, now=now)
    binding = _load_job_binding(
        db,
        post_id=payload.post_id,
        owner_user_id=payload.owner_user_id,
        facebook_page_id=payload.facebook_page_id,
        media_asset_id=payload.media_asset_id,
    )
    if binding is None:
        raise InvalidFacebookVideoCapability()
    job = binding[0]
    if job.state not in {"queued", "processing"}:
        raise InvalidFacebookVideoCapability()
    if job.external_request_started_at is None:
        raise InvalidFacebookVideoCapability()

    credential = db.scalar(
        select(FacebookPageCredential).where(
            FacebookPageCredential.internal_user_id == payload.owner_user_id,
            FacebookPageCredential.page_id == payload.facebook_page_id,
        )
    )
    if (
        credential is None
        or not credential.is_active
        or not credential.encrypted_access_token
    ):
        raise InvalidFacebookVideoCapability()
    expires_at = credential.token_expires_at
    if expires_at is not None:
        current_time = now or datetime.now(timezone.utc)
        if current_time.tzinfo is None:
            current_time = current_time.replace(tzinfo=timezone.utc)
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        else:
            expires_at = expires_at.astimezone(timezone.utc)
        if expires_at <= current_time.astimezone(timezone.utc):
            raise InvalidFacebookVideoCapability()
    return binding[2]


def open_verified_video_snapshot(
    asset: MediaAsset,
    *,
    capacity_gate: VideoSnapshotCapacityGate | None = None,
) -> VerifiedVideoSnapshot:
    if (
        asset.media_type not in {"video", "reel"}
        or asset.mime_type != "video/mp4"
    ):
        raise FacebookVideoDeliveryFileError(
            "The registered video file is unavailable."
        )
    size_limit = (
        MAX_REEL_BYTES if asset.media_type == "reel" else MAX_VIDEO_BYTES
    )
    if asset.file_size < 1 or asset.file_size > size_limit:
        raise FacebookVideoDeliveryFileError(
            "The registered video file has an unsupported size."
        )

    lease = (capacity_gate or _VIDEO_SNAPSHOT_CAPACITY_GATE).acquire()
    source: BinaryIO | None = None
    snapshot: BinaryIO | None = None
    succeeded = False
    try:
        try:
            source = _open_verified_video_file(asset)
        except _PreflightError:
            raise FacebookVideoDeliveryFileError(
                "The registered video file is unavailable."
            ) from None
        snapshot = tempfile.TemporaryFile(mode="w+b")
        digest = hashlib.sha256()
        bytes_copied = 0
        while True:
            chunk = source.read(UPLOAD_CHUNK_BYTES)
            if not chunk:
                break
            if snapshot.write(chunk) != len(chunk):
                raise OSError("Temporary video snapshot write was incomplete.")
            digest.update(chunk)
            bytes_copied += len(chunk)
        if (
            bytes_copied != asset.file_size
            or digest.hexdigest() != asset.sha256_hex
        ):
            raise FacebookVideoDeliveryFileError(
                "The registered video file failed integrity validation."
            )
        snapshot.flush()
        snapshot.seek(0)
        source.close()
        source = None
        verified_snapshot = VerifiedVideoSnapshot(snapshot, lease)
        succeeded = True
        return verified_snapshot
    except OSError:
        raise FacebookVideoDeliveryFileError(
            "The registered video file is unavailable."
        ) from None
    finally:
        try:
            if source is not None:
                source.close()
        finally:
            if not succeeded:
                try:
                    if snapshot is not None:
                        snapshot.close()
                finally:
                    lease.release()


class FacebookVideoCapabilityLogRedactionMiddleware:
    def __init__(self, app):
        self.app = app
        install_facebook_video_access_log_filter()

    async def __call__(self, scope, receive, send):
        if (
            scope.get("type") == "http"
            and scope.get("path", "").rstrip("/")
            == FACEBOOK_VIDEO_DELIVERY_PATH
        ):
            query_string = scope.get("query_string", b"")
            try:
                query = query_string.decode("ascii")
            except UnicodeDecodeError:
                query = ""
            capabilities = [
                item.partition("=")[2]
                for item in query.split("&")
                if item.partition("=")[0] == "cap"
            ]
            state = scope.setdefault("state", {})
            state["facebook_video_capability"] = (
                capabilities[0] if len(capabilities) == 1 else None
            )
            scope["path"] = FACEBOOK_VIDEO_DELIVERY_PATH
            scope["query_string"] = b""
            scope["raw_path"] = FACEBOOK_VIDEO_DELIVERY_PATH.encode("ascii")
        await self.app(scope, receive, send)


OAUTH_CALLBACK_PATHS = frozenset(
    {
        "/auth/facebook/callback",
        "/integrations/facebook/callback",
        "/integrations/instagram/callback",
    }
)
SENSITIVE_OAUTH_QUERY_KEYS = frozenset(
    {
        "access_token",
        "authorization_code",
        "client_secret",
        "code",
        "code_verifier",
        "error_description",
        "error_reason",
        "id_token",
        "oauth_token",
        "oauth_verifier",
        "session_state",
        "state",
    }
)


class SensitiveRequestTargetAccessLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        arguments = record.args
        if not isinstance(arguments, tuple) or len(arguments) < 3:
            return True
        request_target = arguments[2]
        if not isinstance(request_target, str):
            return True

        path, separator, query = request_target.partition("?")
        normalized_path = path.rstrip("/")
        oauth_callback = normalized_path in OAUTH_CALLBACK_PATHS
        has_oauth_secret = separator and any(
            parameter[0].casefold() in SENSITIVE_OAUTH_QUERY_KEYS
            for parameter in parse_qsl(query, keep_blank_values=True)
        )
        delivery_path = path.rstrip("/").endswith(FACEBOOK_VIDEO_DELIVERY_PATH)
        has_capability = separator and any(
            parameter[0].casefold() == "cap"
            for parameter in parse_qsl(query, keep_blank_values=True)
        )
        if oauth_callback or has_oauth_secret or delivery_path or has_capability:
            redacted_arguments = list(arguments)
            redacted_arguments[2] = path
            record.args = tuple(redacted_arguments)
        return True


FacebookVideoCapabilityAccessLogFilter = SensitiveRequestTargetAccessLogFilter


def install_sensitive_access_log_filter() -> None:
    access_logger = logging.getLogger("uvicorn.access")
    if not any(
        isinstance(item, SensitiveRequestTargetAccessLogFilter)
        for item in access_logger.filters
    ):
        access_logger.addFilter(SensitiveRequestTargetAccessLogFilter())


def install_facebook_video_access_log_filter() -> None:
    install_sensitive_access_log_filter()


_VIDEO_SNAPSHOT_CAPACITY_GATE = VideoSnapshotCapacityGate()
install_sensitive_access_log_filter()
