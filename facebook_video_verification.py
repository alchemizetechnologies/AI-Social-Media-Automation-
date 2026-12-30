import http.client
import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError

from facebook_credentials import (
    FacebookCredentialError,
    get_facebook_page_access_token,
)
from facebook_publishing import (
    FacebookConfigurationError,
    GRAPH_API_BASE_URL,
    SUPPORTED_GRAPH_API_VERSIONS,
    get_facebook_graph_api_version,
)
from models import FacebookPageCredential, FacebookVideoJob, Post


MAX_GRAPH_RESPONSE_BYTES = 1024 * 1024
MAX_PAGE_FEED_PAGES = 4
PAGE_FEED_PAGE_SIZE = 100
FACEBOOK_VIDEO_VERIFICATION_TIMEOUT_SECONDS = 8
FACEBOOK_VIDEO_READ_FIELDS = "id,created_time,description,permalink_url,status"
FACEBOOK_PAGE_FEED_FIELDS = (
    "id,from,is_published,permalink_url,created_time,"
    "attachments{media_type,target}"
)
VIDEO_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,255}\Z", re.ASCII)

def _video_graph_base() -> str:
    override = os.getenv("FACEBOOK_VIDEO_TEST_BASE_URL", "").strip()
    if not override:
        return GRAPH_API_BASE_URL
    if os.getenv("FACEBOOK_VIDEO_TEST_MODE") != "1":
        raise _GraphRequestError("uncertain", "test_transport_disabled")
    parsed = urlsplit(override)
    if parsed.scheme not in {"http", "https"} or parsed.hostname not in {"127.0.0.1", "localhost", "::1"} or parsed.path not in ("", "/"):
        raise _GraphRequestError("uncertain", "invalid_test_transport")
    return override.rstrip("/")
CURSOR_PATTERN = re.compile(r"[^\x00-\x20\x7f]{1,4096}\Z")

VerificationOutcome = Literal[
    "published",
    "processing",
    "transient_error",
    "rate_limited",
    "permission_error",
    "expired_credentials",
    "credential_unavailable",
    "uncertain",
    "stale",
]


@dataclass(frozen=True)
class FacebookVideoVerificationResult:
    outcome: VerificationOutcome
    facebook_post_id: str | None = None
    permalink: str | None = None
    error_code: str | None = None


@dataclass(frozen=True)
class _PagePostEvidence:
    post_id: str
    permalink: str


@dataclass(frozen=True)
class _DirectStatus:
    state: Literal["published", "processing", "failed", "unknown"]
    contradictory: bool = False


class _RejectRedirects(HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


class _GraphRequestError(Exception):
    def __init__(
        self,
        outcome: VerificationOutcome,
        error_code: str,
        *,
        unsupported_fields: bool = False,
    ) -> None:
        self.outcome = outcome
        self.error_code = error_code
        self.unsupported_fields = unsupported_fields
        super().__init__(error_code)


def _utc_datetime(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _graph_error_details(body: bytes) -> tuple[int | None, str, bool]:
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None, "", False

    error = payload.get("error") if isinstance(payload, dict) else None
    if not isinstance(error, dict):
        return None, "", False
    code = error.get("code")
    if isinstance(code, bool) or not isinstance(code, int):
        code = None
    message = error.get("message")
    safe_message = message.casefold() if isinstance(message, str) else ""
    unsupported_fields = (
        code == 100
        and "field" in safe_message
        and any(
            phrase in safe_message
            for phrase in ("nonexisting", "not valid", "unknown field")
        )
    )
    return code, safe_message, bool(error.get("is_transient")) is True


def _classify_graph_error(
    *,
    http_status: int,
    body: bytes,
    direct_status_request: bool,
) -> _GraphRequestError:
    code, message, transient = _graph_error_details(body)
    unsupported_fields = (
        direct_status_request
        and code == 100
        and "field" in message
        and any(
            phrase in message
            for phrase in ("nonexisting", "not valid", "unknown field")
        )
    )
    if unsupported_fields:
        return _GraphRequestError(
            "uncertain",
            "direct_status_fields_unsupported",
            unsupported_fields=True,
        )
    if http_status == 429 or code in {4, 17, 32, 613}:
        return _GraphRequestError("rate_limited", "meta_rate_limited")
    if http_status == 401 or code == 190:
        return _GraphRequestError("expired_credentials", "meta_token_expired")
    if http_status == 403 or code in {10, 200}:
        return _GraphRequestError("permission_error", "meta_permission_denied")
    if http_status >= 500 or code in {1, 2} or transient:
        return _GraphRequestError("transient_error", "meta_transient_error")
    return _GraphRequestError("uncertain", "meta_response_uncertain")


def _read_graph_json(
    *,
    graph_api_version: str,
    path: str,
    parameters: dict[str, str],
    access_token: str,
    direct_status_request: bool = False,
) -> dict[str, object]:
    query = urlencode(parameters)
    endpoint = "{}/{}/{}?{}".format(
        _video_graph_base(),
        graph_api_version,
        path,
        query,
    )
    request = Request(
        endpoint,
        headers={
            "Accept": "application/json",
            "Authorization": "Bearer " + access_token,
        },
        method="GET",
    )
    opener = build_opener(_RejectRedirects())
    try:
        with opener.open(
            request,
            timeout=FACEBOOK_VIDEO_VERIFICATION_TIMEOUT_SECONDS,
        ) as response:
            status = response.status
            body = response.read(MAX_GRAPH_RESPONSE_BYTES + 1)
    except HTTPError as exc:
        status = exc.code
        try:
            body = exc.read(MAX_GRAPH_RESPONSE_BYTES + 1)
        except (OSError, http.client.HTTPException):
            body = b""
        finally:
            exc.close()
        raise _classify_graph_error(
            http_status=status,
            body=body,
            direct_status_request=direct_status_request,
        ) from None
    except (URLError, TimeoutError, OSError, http.client.HTTPException):
        raise _GraphRequestError(
            "transient_error",
            "meta_transport_error",
        ) from None

    if not 200 <= status < 300 or len(body) > MAX_GRAPH_RESPONSE_BYTES:
        raise _GraphRequestError("uncertain", "meta_response_invalid")
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise _GraphRequestError("uncertain", "meta_response_malformed") from None
    if not isinstance(payload, dict):
        raise _GraphRequestError("uncertain", "meta_response_malformed")
    if "error" in payload:
        code, _message, _transient = _graph_error_details(body)
        error_status = 400 if code is not None else status
        raise _classify_graph_error(
            http_status=error_status,
            body=body,
            direct_status_request=direct_status_request,
        )
    return payload


def _load_verification_context(
    session_factory,
    lease,
    *,
    now: datetime | None,
) -> tuple[str, str, str, str] | FacebookVideoVerificationResult:
    checked_at = _utc_datetime(now) if now is not None else None
    try:
        with session_factory() as db:
            if checked_at is None:
                database_clock = (
                    func.clock_timestamp()
                    if db.get_bind().dialect.name == "postgresql"
                    else func.current_timestamp()
                )
                database_now = db.scalar(select(database_clock))
                if not isinstance(database_now, datetime):
                    return FacebookVideoVerificationResult(
                        "transient_error",
                        error_code="verification_database_clock_unavailable",
                    )
                checked_at = _utc_datetime(database_now)
            job = db.scalar(
                select(FacebookVideoJob).where(
                    FacebookVideoJob.post_id == lease.post_id,
                    FacebookVideoJob.state == "processing",
                    FacebookVideoJob.phase.in_(("processing", "publishing")),
                    FacebookVideoJob.external_request_started_at.is_not(None),
                    FacebookVideoJob.worker_lease_owner == lease.worker_id,
                    FacebookVideoJob.lease_generation == lease.generation,
                    FacebookVideoJob.worker_lease_expires_at > checked_at,
                )
            )
            if job is None:
                return FacebookVideoVerificationResult(
                    "stale",
                    error_code="worker_lease_stale",
                )
            post = db.scalar(
                select(Post).where(
                    Post.id == job.post_id,
                    Post.owner_user_id == job.owner_user_id,
                    Post.facebook_page_id == job.facebook_page_id,
                    Post.media_asset_id == job.media_asset_id,
                    Post.platform == "facebook",
                    Post.media_type == "video",
                )
            )
            video_id = post.facebook_video_id if post is not None else None
            if (
                post is None
                or not isinstance(video_id, str)
                or VIDEO_ID_PATTERN.fullmatch(video_id) is None
            ):
                return FacebookVideoVerificationResult(
                    "uncertain",
                    error_code="persisted_video_binding_invalid",
                )
            credential = db.scalar(
                select(FacebookPageCredential).where(
                    FacebookPageCredential.internal_user_id == job.owner_user_id,
                    FacebookPageCredential.page_id == job.facebook_page_id,
                )
            )
            if (
                credential is None
                or not credential.is_active
                or not credential.encrypted_access_token
            ):
                return FacebookVideoVerificationResult(
                    "credential_unavailable",
                    error_code="page_credential_unavailable",
                )
            expires_at = credential.token_expires_at
            if expires_at is not None and _utc_datetime(expires_at) <= checked_at:
                return FacebookVideoVerificationResult(
                    "expired_credentials",
                    error_code="page_credential_expired",
                )
            try:
                access_token = get_facebook_page_access_token(
                    db,
                    job.owner_user_id,
                    job.facebook_page_id,
                )
            except FacebookCredentialError:
                return FacebookVideoVerificationResult(
                    "credential_unavailable",
                    error_code="page_credential_unavailable",
                )
            if not access_token:
                return FacebookVideoVerificationResult(
                    "credential_unavailable",
                    error_code="page_credential_unavailable",
                )
            page_id = job.facebook_page_id
    except SQLAlchemyError:
        return FacebookVideoVerificationResult(
            "transient_error",
            error_code="verification_database_unavailable",
        )

    try:
        graph_api_version = get_facebook_graph_api_version()
    except FacebookConfigurationError:
        del access_token
        return FacebookVideoVerificationResult(
            "uncertain",
            error_code="graph_api_configuration_unavailable",
        )
    if graph_api_version not in SUPPORTED_GRAPH_API_VERSIONS:
        del access_token
        return FacebookVideoVerificationResult(
            "uncertain",
            error_code="graph_api_version_unsupported",
        )
    return access_token, graph_api_version, page_id, video_id


def _direct_status(payload: dict[str, object], video_id: str) -> _DirectStatus:
    returned_id = payload.get("id")
    if not isinstance(returned_id, str) or returned_id != video_id:
        return _DirectStatus("unknown", contradictory=True)

    status = payload.get("status")
    if not isinstance(status, dict):
        return _DirectStatus("unknown")

    observed: list[str] = []
    for key in ("video_status", "publish_status"):
        value = status.get(key)
        if isinstance(value, str):
            observed.append(value.casefold())
    for key in ("uploading_phase", "processing_phase", "publishing_phase"):
        phase = status.get(key)
        value = phase.get("status") if isinstance(phase, dict) else None
        if isinstance(value, str):
            observed.append(value.casefold())
        elif phase is not None:
            return _DirectStatus("unknown", contradictory=True)

    if not observed:
        return _DirectStatus("unknown")
    if any(value in {"failed", "failure", "error", "unpublished"} for value in observed):
        return _DirectStatus("failed", contradictory=True)
    if any(value in {"processing", "in_progress", "started", "uploading"} for value in observed):
        return _DirectStatus("processing")
    if (
        "published" in observed
        and isinstance(status.get("publishing_phase"), dict)
        and isinstance(
            status["publishing_phase"].get("status"),
            str,
        )
        and status["publishing_phase"]["status"].casefold() == "complete"
    ):
        return _DirectStatus("published")
    return _DirectStatus("unknown")


def _valid_post_id(post_id: object, page_id: str) -> bool:
    return (
        isinstance(post_id, str)
        and re.fullmatch(re.escape(page_id) + r"_[0-9]+", post_id, flags=re.ASCII)
        is not None
    )


def _valid_permalink(permalink: object) -> bool:
    if not isinstance(permalink, str) or len(permalink) > 2048:
        return False
    try:
        parsed = urlsplit(permalink)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        return False
    if (
        parsed.scheme.casefold() != "https"
        or not hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
        or port not in (None, 443)
        or not (
            hostname.casefold() == "facebook.com"
            or hostname.casefold().endswith(".facebook.com")
        )
    ):
        return False
    query = parse_qsl(parsed.query, keep_blank_values=True)
    return not any(
        name.casefold() in {"access_token", "authorization", "token", "cap"}
        for name, _value in query
    )


def _feed_post_evidence(
    payload: dict[str, object],
    *,
    page_id: str,
    video_id: str,
) -> tuple[_PagePostEvidence | None, bool, bool]:
    data = payload.get("data")
    if not isinstance(data, list):
        raise _GraphRequestError("uncertain", "page_feed_response_malformed")

    matches: list[tuple[dict[str, object], dict[str, object]]] = []
    for post in data:
        if not isinstance(post, dict):
            raise _GraphRequestError("uncertain", "page_feed_post_malformed")
        attachments = post.get("attachments")
        if not isinstance(attachments, dict):
            continue
        attachment_data = attachments.get("data")
        if attachment_data is None:
            attachment_data = [attachments]
        if not isinstance(attachment_data, list):
            raise _GraphRequestError("uncertain", "page_feed_attachments_malformed")
        for attachment in attachment_data:
            if not isinstance(attachment, dict):
                raise _GraphRequestError("uncertain", "page_feed_attachment_malformed")
            target = attachment.get("target")
            target_id = target.get("id") if isinstance(target, dict) else None
            if target_id == video_id:
                matches.append((post, attachment))

    if not matches:
        return None, False, False

    evidence: list[_PagePostEvidence] = []
    unpublished_match = False
    for post, attachment in matches:
        source = post.get("from")
        post_id = post.get("id")
        permalink = post.get("permalink_url")
        if (
            not isinstance(source, dict)
            or source.get("id") != page_id
            or attachment.get("media_type") != "video"
            or post.get("is_published") is not True
            or not isinstance(post_id, str)
            or not isinstance(permalink, str)
            or not _valid_post_id(post_id, page_id)
            or not _valid_permalink(permalink)
        ):
            if (
                post.get("is_published") is False
                and isinstance(source, dict)
                and source.get("id") == page_id
                and attachment.get("media_type") == "video"
            ):
                unpublished_match = True
                continue
            raise _GraphRequestError("uncertain", "page_feed_evidence_invalid")
        evidence.append(_PagePostEvidence(post_id, permalink))

    if unpublished_match and not evidence:
        return None, True, True
    unique_evidence = {(item.post_id, item.permalink) for item in evidence}
    if len(unique_evidence) > 1:
        raise _GraphRequestError("uncertain", "page_feed_duplicate_publications")
    if not unique_evidence:
        return None, False, True
    post_id, permalink = next(iter(unique_evidence))
    return _PagePostEvidence(post_id, permalink), False, True


def _find_page_feed_evidence(
    *,
    graph_api_version: str,
    page_id: str,
    video_id: str,
    access_token: str,
) -> tuple[_PagePostEvidence | None, bool, bool]:
    cursor: str | None = None
    saw_unpublished = False
    saw_candidate = False
    for _ in range(MAX_PAGE_FEED_PAGES):
        parameters = {
            "fields": FACEBOOK_PAGE_FEED_FIELDS,
            "limit": str(PAGE_FEED_PAGE_SIZE),
        }
        if cursor is not None:
            parameters["after"] = cursor
        payload = _read_graph_json(
            graph_api_version=graph_api_version,
            path="{}/feed".format(quote(page_id, safe="")),
            parameters=parameters,
            access_token=access_token,
        )
        evidence, unpublished, candidate = _feed_post_evidence(
            payload,
            page_id=page_id,
            video_id=video_id,
        )
        saw_unpublished = saw_unpublished or unpublished
        saw_candidate = saw_candidate or candidate
        if evidence is not None:
            return evidence, saw_unpublished, saw_candidate

        paging = payload.get("paging")
        if paging is None:
            return None, saw_unpublished, saw_candidate
        if not isinstance(paging, dict):
            raise _GraphRequestError("uncertain", "page_feed_paging_malformed")
        next_page = paging.get("next")
        if next_page is None:
            return None, saw_unpublished, saw_candidate
        cursors = paging.get("cursors")
        next_cursor = cursors.get("after") if isinstance(cursors, dict) else None
        if (
            not isinstance(next_page, str)
            or not isinstance(next_cursor, str)
            or CURSOR_PATTERN.fullmatch(next_cursor) is None
        ):
            raise _GraphRequestError("uncertain", "page_feed_paging_malformed")
        cursor = next_cursor
    return None, saw_unpublished, saw_candidate


def verify_authorized_facebook_video(
    session_factory,
    lease,
    *,
    now: datetime | None = None,
) -> FacebookVideoVerificationResult:
    context = _load_verification_context(session_factory, lease, now=now)
    if isinstance(context, FacebookVideoVerificationResult):
        return context
    access_token, graph_api_version, page_id, video_id = context
    try:
        try:
            direct_payload = _read_graph_json(
                graph_api_version=graph_api_version,
                path=quote(video_id, safe=""),
                parameters={"fields": FACEBOOK_VIDEO_READ_FIELDS},
                access_token=access_token,
                direct_status_request=True,
            )
        except _GraphRequestError as exc:
            if not exc.unsupported_fields:
                return FacebookVideoVerificationResult(
                    exc.outcome,
                    error_code=exc.error_code,
                )
            direct_status = _DirectStatus("unknown")
        else:
            direct_status = _direct_status(direct_payload, video_id)
            if direct_status.contradictory and direct_status.state == "unknown":
                return FacebookVideoVerificationResult(
                    "uncertain",
                    error_code="direct_video_status_contradictory",
                )

        try:
            evidence, unpublished, candidate = _find_page_feed_evidence(
                graph_api_version=graph_api_version,
                page_id=page_id,
                video_id=video_id,
                access_token=access_token,
            )
        except _GraphRequestError as exc:
            return FacebookVideoVerificationResult(
                exc.outcome,
                error_code=exc.error_code,
            )

        if evidence is not None:
            if (
                unpublished
                or direct_status.state in {"processing", "failed"}
            ):
                return FacebookVideoVerificationResult(
                    "uncertain",
                    error_code="direct_status_conflicts_with_page_feed",
                )
            return FacebookVideoVerificationResult(
                "published",
                facebook_post_id=evidence.post_id,
                permalink=evidence.permalink,
            )
        if unpublished:
            if direct_status.state == "published":
                return FacebookVideoVerificationResult(
                    "uncertain",
                    error_code="direct_status_conflicts_with_unpublished_feed_post",
                )
            return FacebookVideoVerificationResult(
                "processing",
                error_code="page_feed_post_not_published",
            )
        if direct_status.state == "failed" or direct_status.contradictory:
            return FacebookVideoVerificationResult(
                "uncertain",
                error_code="direct_video_status_contradictory",
            )
        if direct_status.state == "published" or candidate:
            return FacebookVideoVerificationResult(
                "uncertain",
                error_code="page_feed_publication_evidence_incomplete",
            )
        return FacebookVideoVerificationResult(
            "processing",
            error_code=(
                "page_feed_evidence_not_found"
                if direct_status.state != "processing"
                else "video_still_processing"
            ),
        )
    finally:
        del access_token
