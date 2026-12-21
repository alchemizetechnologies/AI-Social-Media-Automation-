import http.client
import json
import logging
import re
import threading
import time
from dataclasses import dataclass, field
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from facebook_credentials import (
    FacebookCredentialError,
    get_facebook_page_access_token,
)
from facebook_publishing import (
    FacebookConfigurationError,
    GRAPH_VIDEO_API_BASE_URL,
    REQUEST_TIMEOUT_SECONDS,
    SUPPORTED_GRAPH_API_VERSIONS,
    get_facebook_graph_api_version,
)
from facebook_video_delivery import (
    FACEBOOK_VIDEO_DELIVERY_PATH,
    FacebookVideoDeliveryConfigurationError,
    InvalidFacebookVideoCapability,
    create_facebook_video_delivery_url,
    resolve_facebook_video_delivery_asset,
)
from media_storage import MediaStorageConfigurationError, _public_media_base_url
from models import FacebookVideoJob, Post


_AUTHORIZATION_ISSUER = object()
_CAPABILITY_PATTERN = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\Z")
_MAX_RESPONSE_BYTES = 64 * 1024
log = logging.getLogger(__name__)


def _transport_category(exc: BaseException) -> str:
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, URLError):
        reason = getattr(exc, "reason", None)
        if isinstance(reason, TimeoutError):
            return "timeout"
        return "url_error"
    if isinstance(exc, http.client.HTTPException):
        return "http_protocol"
    if isinstance(exc, OSError):
        return "os_error"
    return "transport_error"


class FacebookVideoSubmissionAuthorizationError(RuntimeError):
    pass


class FacebookVideoSubmissionError(RuntimeError):
    def __init__(self, code: str, *, uncertain: bool):
        self.code = code
        self.uncertain = uncertain
        if uncertain:
            message = "The Facebook video submission outcome requires reconciliation."
        else:
            message = "Facebook rejected the video submission."
        super().__init__(message)


@dataclass(frozen=True)
class FacebookVideoSubmissionResult:
    video_id: str


@dataclass
class _AuthorizationUseState:
    lock: threading.Lock = field(default_factory=threading.Lock)
    consumed: bool = False


@dataclass(frozen=True)
class CommittedExternalRequestAuthorization:
    post_id: int
    owner_user_id: str
    facebook_page_id: str
    media_asset_id: str
    worker_id: str
    lease_generation: int
    _issuer: object = field(repr=False, compare=False)
    _use_state: _AuthorizationUseState = field(
        default_factory=_AuthorizationUseState,
        repr=False,
        compare=False,
    )

    def consume(self) -> bool:
        with self._use_state.lock:
            if (
                self._issuer is not _AUTHORIZATION_ISSUER
                or self._use_state.consumed
            ):
                return False
            self._use_state.consumed = True
            return True


def _issue_committed_external_request_authorization(
    *,
    post_id: int,
    owner_user_id: str,
    facebook_page_id: str,
    media_asset_id: str,
    worker_id: str,
    lease_generation: int,
) -> CommittedExternalRequestAuthorization:
    return CommittedExternalRequestAuthorization(
        post_id=post_id,
        owner_user_id=owner_user_id,
        facebook_page_id=facebook_page_id,
        media_asset_id=media_asset_id,
        worker_id=worker_id,
        lease_generation=lease_generation,
        _issuer=_AUTHORIZATION_ISSUER,
    )


class _RejectRedirects(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, new_url):
        return None


def _internal_delivery_capability(delivery_url: str) -> str:
    try:
        base_url = urlsplit(_public_media_base_url())
        parsed_url = urlsplit(delivery_url)
        base_port = base_url.port or 443
        delivery_port = parsed_url.port or 443
    except (MediaStorageConfigurationError, ValueError):
        raise FacebookVideoSubmissionError(
            "delivery_url_invalid",
            uncertain=True,
        ) from None

    expected_path = "{}{}".format(
        base_url.path.rstrip("/"),
        FACEBOOK_VIDEO_DELIVERY_PATH,
    )
    if (
        parsed_url.scheme.casefold() != "https"
        or parsed_url.username is not None
        or parsed_url.password is not None
        or parsed_url.fragment
        or parsed_url.hostname is None
        or base_url.hostname is None
        or parsed_url.hostname.rstrip(".").casefold()
        != base_url.hostname.rstrip(".").casefold()
        or delivery_port != base_port
        or parsed_url.path != expected_path
    ):
        raise FacebookVideoSubmissionError(
            "delivery_url_invalid",
            uncertain=True,
        )

    try:
        query = parse_qsl(
            parsed_url.query,
            keep_blank_values=True,
            strict_parsing=True,
        )
    except ValueError:
        raise FacebookVideoSubmissionError(
            "delivery_url_invalid",
            uncertain=True,
        ) from None
    if (
        len(query) != 1
        or query[0][0] != "cap"
        or _CAPABILITY_PATTERN.fullmatch(query[0][1]) is None
    ):
        raise FacebookVideoSubmissionError(
            "delivery_url_invalid",
            uncertain=True,
        )
    return query[0][1]


def _submit_request(
    *,
    page_id: str,
    access_token: str,
    delivery_url: str,
    description: str,
    graph_api_version: str,
) -> FacebookVideoSubmissionResult:
    if graph_api_version not in SUPPORTED_GRAPH_API_VERSIONS:
        raise FacebookVideoSubmissionError(
            "graph_api_version_unsupported",
            uncertain=True,
        )

    endpoint = "{}/{}/{}".format(
        GRAPH_VIDEO_API_BASE_URL,
        graph_api_version,
        quote(page_id, safe=""),
    ) + "/videos"
    body = urlencode(
        {
            "access_token": access_token,
            "file_url": delivery_url,
            "description": description,
            "published": "true",
        }
    ).encode("utf-8")
    request = Request(
        endpoint,
        data=body,
        headers={
            "Accept": "application/json",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        method="POST",
    )
    opener = build_opener(_RejectRedirects())
    started = time.monotonic()
    try:
        with opener.open(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            status = response.status
            response_body = response.read(_MAX_RESPONSE_BYTES + 1)
    except HTTPError as exc:
        status = exc.code
        exc.close()
        log.warning(
            "Facebook video submission HTTP failure class=%s category=http_error "
            "host=%s graph_api_version=%s duration_ms=%d status=%s",
            type(exc).__name__, urlsplit(endpoint).hostname or "unknown",
            graph_api_version, round((time.monotonic() - started) * 1000), status,
        )
        raise FacebookVideoSubmissionError(
            "meta_http_rejected" if 400 <= status < 500 else "meta_http_uncertain",
            uncertain=not 400 <= status < 500,
        ) from None
    except (URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
        log.warning(
            "Facebook video submission transport failure class=%s category=%s "
            "host=%s graph_api_version=%s duration_ms=%d status=unavailable",
            type(exc).__name__, _transport_category(exc),
            urlsplit(endpoint).hostname or "unknown", graph_api_version,
            round((time.monotonic() - started) * 1000),
        )
        raise FacebookVideoSubmissionError(
            "meta_transport_uncertain",
            uncertain=True,
        ) from None

    if not 200 <= status < 300 or len(response_body) > _MAX_RESPONSE_BYTES:
        raise FacebookVideoSubmissionError(
            "meta_response_uncertain",
            uncertain=True,
        )
    try:
        payload = json.loads(response_body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise FacebookVideoSubmissionError(
            "meta_response_malformed",
            uncertain=True,
        ) from None

    video_id = payload.get("id") if isinstance(payload, dict) else None
    if (
        isinstance(payload, dict)
        and "error" in payload
    ):
        raise FacebookVideoSubmissionError(
            "meta_response_error",
            uncertain=True,
        )
    from facebook_video_worker import is_valid_facebook_video_id

    if not is_valid_facebook_video_id(video_id):
        raise FacebookVideoSubmissionError(
            "meta_video_id_missing",
            uncertain=True,
        )
    return FacebookVideoSubmissionResult(video_id=video_id)


def submit_authorized_facebook_video(
    session_factory,
    authorization: CommittedExternalRequestAuthorization,
) -> FacebookVideoSubmissionResult:
    if (
        not isinstance(authorization, CommittedExternalRequestAuthorization)
        or not authorization.consume()
    ):
        raise FacebookVideoSubmissionAuthorizationError(
            "A fresh worker submission authorization is required."
        )

    from facebook_video_worker import (
        WorkerDatabaseError,
        _PreflightError,
        _database_clock,
        _validate_preflight,
    )

    with session_factory() as db:
        try:
            job = db.scalar(
                select(FacebookVideoJob)
                .where(
                    FacebookVideoJob.post_id == authorization.post_id,
                    FacebookVideoJob.owner_user_id == authorization.owner_user_id,
                    FacebookVideoJob.facebook_page_id
                    == authorization.facebook_page_id,
                    FacebookVideoJob.media_asset_id == authorization.media_asset_id,
                    FacebookVideoJob.platform == "facebook",
                    FacebookVideoJob.media_type == "video",
                    FacebookVideoJob.state == "processing",
                    FacebookVideoJob.phase == "submitting",
                    FacebookVideoJob.external_request_started_at.is_not(None),
                    FacebookVideoJob.worker_lease_owner == authorization.worker_id,
                    FacebookVideoJob.lease_generation
                    == authorization.lease_generation,
                    FacebookVideoJob.worker_lease_expires_at > _database_clock(db),
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        except SQLAlchemyError:
            raise FacebookVideoSubmissionError(
                "submission_authorization_unavailable",
                uncertain=True,
            ) from None
        if job is None:
            raise FacebookVideoSubmissionAuthorizationError(
                "The committed worker authorization is no longer current."
            )

        try:
            _validate_preflight(db, job)
        except (_PreflightError, WorkerDatabaseError):
            raise FacebookVideoSubmissionError(
                "submission_preflight_invalid",
                uncertain=True,
            ) from None

        try:
            post = db.scalar(
                select(Post)
                .where(Post.id == authorization.post_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            delivery_url = create_facebook_video_delivery_url(
                db,
                authorization.post_id,
            )
            capability = _internal_delivery_capability(delivery_url)
            asset = resolve_facebook_video_delivery_asset(db, capability)
            if (
                post is None
                or asset.id != authorization.media_asset_id
                or asset.owner_user_id != authorization.owner_user_id
            ):
                raise FacebookVideoSubmissionError(
                    "submission_binding_invalid",
                    uncertain=True,
                )
            access_token = get_facebook_page_access_token(
                db,
                authorization.owner_user_id,
                authorization.facebook_page_id,
            )
            graph_api_version = get_facebook_graph_api_version()
        except FacebookVideoSubmissionError:
            raise
        except (
            FacebookCredentialError,
            FacebookConfigurationError,
            FacebookVideoDeliveryConfigurationError,
            InvalidFacebookVideoCapability,
            MediaStorageConfigurationError,
            SQLAlchemyError,
        ):
            raise FacebookVideoSubmissionError(
                "submission_preflight_invalid",
                uncertain=True,
            ) from None

        if not access_token:
            raise FacebookVideoSubmissionError(
                "page_credential_unavailable",
                uncertain=True,
            )
        description = post.caption or ""
        # The external request marker has already been committed. Release
        # the authorization row lock before Meta calls back for delivery.
        db.rollback()
        result = _submit_request(
            page_id=authorization.facebook_page_id,
            access_token=access_token,
            delivery_url=delivery_url,
            description=description,
            graph_api_version=graph_api_version,
        )
        del access_token
        return result
