
import hmac
import logging
import os
import re
import stat
import threading
from contextlib import contextmanager, asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4
from urllib.parse import urlparse
from fastapi.middleware.cors import CORSMiddleware

from fastapi import (
    FastAPI,
    Depends,
    File,
    Form,
    Header,
    HTTPException,
    Query,
    Request,
    UploadFile,
)
from fastapi.openapi.docs import (
    get_swagger_ui_html,
    get_swagger_ui_oauth2_redirect_html,
)
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.responses import Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, StrictStr, field_validator
from sqlalchemy import and_, exists, or_, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from authentication import AuthenticatedUser, get_current_user
from database import SessionLocal
import instagram_video as ig_video
import publishing
from calendar_routes import router as calendar_router
from ai_routes import router as ai_router
import instagram_auto_sync as auto_sync
from facebook_credentials import (
    FacebookCredentialError,
    disconnect_facebook_page_credential,
    get_facebook_page_access_token,
    store_facebook_page_credential,
    store_facebook_user_credential,
)
from facebook_connection_state import (
    FACEBOOK_CONNECTION_STATE_TTL_SECONDS,
    FacebookConnectionStateError,
    cleanup_facebook_connection_flows,
    consume_facebook_connection_state,
    consume_pending_facebook_connection,
    create_facebook_connection_state,
    discard_pending_facebook_connection,
    get_pending_facebook_user_access_token,
    is_facebook_connection_state_pending,
    lock_active_facebook_connection_session,
    store_pending_facebook_connection,
)
from facebook_oauth import get_facebook_user_identity
from instagram_connection_state import (
    INSTAGRAM_CONNECTION_STATE_TTL_SECONDS,
    InstagramConnectionStateError,
    cleanup_instagram_connection_states,
    consume_instagram_connection_state,
    create_instagram_connection_state,
    is_instagram_connection_state_pending,
)
from instagram_credentials import (
    InstagramCredentialError,
    disconnect_instagram_account_credential,
)
from instagram_business_credentials import (
    InstagramBusinessAccount,
    InstagramBusinessConnectionConcurrencyError,
    InstagramBusinessConnectionConflict,
    InstagramBusinessCredentialError,
    disconnect_instagram_business_account,
    disconnect_instagram_business_connection,
    get_instagram_publishing_token,
    instagram_publishing_binding,
    store_instagram_business_connection,
)
from facebook_video_delivery import (
    FACEBOOK_VIDEO_DELIVERY_PATH,
    FacebookVideoCapabilityLogRedactionMiddleware,
    FacebookVideoDeliveryConfigurationError,
    FacebookVideoDeliveryFileError,
    InvalidFacebookVideoCapability,
    VideoSnapshotCapacityError,
    VerifiedVideoSnapshot,
    open_verified_video_snapshot,
    resolve_facebook_video_delivery_asset,
)
from identity_resolution import IdentityResolutionError, resolve_internal_user_id
from facebook_publishing import (
    FacebookConfigurationError,
    FacebookGraphAPIError,
    FacebookInputError,
    FacebookPublishingError,
    FacebookTransportError,
    get_facebook_graph_api_version,
    get_facebook_permalink,
    get_facebook_publish_api_key,
    publish_page_photo,
    validate_facebook_image_url,
    validate_facebook_video_url,
)
from facebook_oauth import (
    BACKEND_CSRF_COOKIE,
    BACKEND_SESSION_COOKIE,
    BACKEND_SESSION_TTL_SECONDS,
    FACEBOOK_PAGE_CONNECTION_STATE_COOKIE,
    OAUTH_STATE_COOKIE,
    OAUTH_STATE_COOKIE_PATH,
    OAUTH_STATE_TTL_SECONDS,
    FacebookOAuthError,
    InvalidBackendSession,
    begin_facebook_page_connection,
    begin_facebook_login,
    backend_session_id_hash,
    complete_facebook_login,
    create_backend_session,
    decode_backend_session,
    exchange_facebook_page_connection_code,
    exchange_facebook_page_connection_code_with_metadata,
    get_facebook_page_connection_settings,
    facebook_page_connection_diagnostics_enabled,
    get_facebook_page_connection_diagnostics,
    get_facebook_pages_for_connection,
)
from instagram_publishing import (
    InstagramConfigurationError,
    InstagramContainerStatusError,
    InstagramGraphAPIError,
    InstagramInputError,
    InstagramPublishingError,
    InstagramTransportError,
    create_image_container,
    get_instagram_graph_api_version,
    get_instagram_publish_api_key,
    get_media_permalink,
    publish_container,
    validate_public_image_url,
    validate_public_video_url,
    verify_saved_container_owner,
    wait_for_container,
)
from instagram_oauth import (
    INSTAGRAM_CONNECTION_STATE_COOKIE,
    INSTAGRAM_REQUIRED_PERMISSIONS,
    InstagramOAuthError,
    begin_instagram_login,
    complete_instagram_unified_login,
    get_instagram_oauth_settings,
)
from media_storage import (
    MAX_IMAGE_BYTES,
    MediaStorageConfigurationError,
    MediaUploadError,
    _media_type_from_signature,
    delete_uploaded_media,
    get_media_storage_dir,
    is_managed_media_url,
    public_media_url,
    save_uploaded_media,
)
from media_quota import enforce_media_storage_quota, lock_media_owner
from media_resource_limits import media_inspection_slot
from story_validation import (
    validate_story_asset,
    validate_story_facebook_target,
    validate_story_instagram_target,
)
from rate_limiting import client_limit, user_limit
from request_security import RequestBodyLimitMiddleware
from models import (
    BackendSessionRecord,
    FacebookPageCredential,
    FacebookStoryEligibilityEvidence,
    FacebookReelJob,
    FacebookVideoJob,
    AIGenerationMedia,
    InstagramAccountCredential,
    InstagramBusinessConnection,
    InstagramBusinessConnectionPermission,
    MediaAsset,
    Post,
)
from schma import (
    AutoSyncHistory,
    AutoSyncEnableRequest,
    AutoSyncSettingsRequest,
    AutoSyncSettingsResponse,
    FacebookPageTargetUpdate,
    InstagramAccountConnectionResponse,
    InstagramConnectionStartResponse,
    InstagramConnectionsResponse,
    PostCreate,
    PublishingRequest,
    PublishingRetry,
    PublishingSchedule,
    InstagramStoryEligibilityConfirmation,
)
from meta_lead_routes import router as meta_lead_router
from instagram_story_eligibility import confirm_business_account, is_authorized_operator
from campaign_routes import router as campaign_router
from lead_routes import router as lead_router
from social_monitoring_routes import router as monitoring_router
from analytics_dashboard_routes import router as analytics_router
from onboarding_routes import router as onboarding_router

@asynccontextmanager
async def _lifespan(_app):
    worker = None
    if os.getenv("FACEBOOK_STORY_RECONCILIATION_ENABLED", "0").lower() in {"1", "true", "yes"}:
        from facebook_story_reconciliation_worker import start
        worker = start()
    try: yield
    finally:
        if worker: worker[0].set(); worker[1].join(timeout=5)

app = FastAPI(docs_url=None, lifespan=_lifespan)
app.include_router(campaign_router)
app.include_router(lead_router)
app.include_router(meta_lead_router)
app.include_router(monitoring_router)
app.include_router(analytics_router)
app.include_router(onboarding_router)
app.include_router(calendar_router)
app.include_router(ai_router)
app.add_middleware(FacebookVideoCapabilityLogRedactionMiddleware)
app.add_middleware(RequestBodyLimitMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",
        "http://127.0.0.1:5173",
    ],
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=[
        "Content-Type",
        "Authorization",
        "X-CSRF-Token",
        "Idempotency-Key",
        "ngrok-skip-browser-warning",
    ],
    expose_headers=["X-CSRF-Token"],
)
logger = logging.getLogger(__name__)


def _frontend_oauth_redirect(name: str) -> str:
    value = os.getenv(name, "").strip()
    allowed = {item.strip() for item in os.getenv("FRONTEND_OAUTH_ALLOWED_REDIRECT_URLS", "").split(",") if item.strip()}
    parsed = urlparse(value)
    if not value or value not in allowed or parsed.fragment or parsed.username or parsed.password:
        raise HTTPException(status_code=503, detail="Frontend OAuth redirect is not safely configured.")
    if parsed.scheme not in {"https", "http"} or not parsed.netloc:
        raise HTTPException(status_code=503, detail="Frontend OAuth redirect is not safely configured.")
    if parsed.scheme == "http" and parsed.hostname not in {"localhost", "127.0.0.1"}:
        raise HTTPException(status_code=503, detail="Frontend OAuth redirect is not safely configured.")
    return value


class FacebookPageSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    page_ids: list[StrictStr] = Field(min_length=1, max_length=100)

    @field_validator("page_ids")
    @classmethod
    def validate_page_ids(cls, page_ids: list[str]) -> list[str]:
        if len(set(page_ids)) != len(page_ids):
            raise ValueError("Page IDs must be unique.")
        if any(
            not page_id
            or len(page_id) > 255
            or page_id != page_id.strip()
            or any(ord(character) < 32 for character in page_id)
            for page_id in page_ids
        ):
            raise ValueError("Page IDs are invalid.")
        return page_ids


class FacebookConnectionStartResponse(BaseModel):
    continuation_url: Literal["/integrations/facebook/continue"]


class FacebookPagePermissionDiagnostics(BaseModel):
    pages_show_list: Literal["granted", "declined", "not_returned"]
    pages_read_engagement: Literal["granted", "declined", "not_returned"]
    pages_manage_posts: Literal["granted", "declined", "not_returned"]
    pages_read_user_content: Literal["granted", "declined", "not_returned"]
    read_insights: Literal["granted", "declined", "not_returned"] = "not_returned"


class FacebookPageConnectionDiagnosticsResponse(BaseModel):
    permissions: FacebookPagePermissionDiagnostics
    total_raw_pages: int = Field(ge=0)
    pages_with_valid_tasks: int = Field(ge=0)
    pages_with_publish_tasks: int = Field(ge=0)
    pages_excluded_by_eligibility: int = Field(ge=0)


def _require_backend_session(user: AuthenticatedUser) -> tuple[str, str]:
    internal_user_id = _require_internal_user_id(user)
    if not user.session_id:
        raise HTTPException(
            status_code=401,
            detail="An authenticated backend session is required.",
        )
    return internal_user_id, user.session_id


def _facebook_connection_response(
    payload: dict[str, object],
    status_code: int = 200,
    clear_state_cookie: bool = False,
) -> JSONResponse:
    response = JSONResponse(payload, status_code=status_code)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Content-Type-Options"] = "nosniff"
    if clear_state_cookie:
        response.delete_cookie(
            FACEBOOK_PAGE_CONNECTION_STATE_COOKIE,
            path="/",
            secure=True,
            httponly=True,
            samesite="lax",
        )
    return response


def _instagram_connection_response(
    payload: dict[str, object],
    status_code: int = 200,
    clear_state_cookie: bool = False,
) -> JSONResponse:
    response = JSONResponse(payload, status_code=status_code)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Content-Type-Options"] = "nosniff"
    if clear_state_cookie:
        response.delete_cookie(
            INSTAGRAM_CONNECTION_STATE_COOKIE,
            path="/",
            secure=True,
            httponly=True,
            samesite="lax",
        )
    return response


def _cleanup_facebook_connection_flows(db: Session) -> None:
    try:
        cleanup_facebook_connection_flows(db)
    except SQLAlchemyError:
        try:
            db.rollback()
        except SQLAlchemyError:
            raise HTTPException(
                status_code=503,
                detail="Facebook connection flows could not be verified.",
            ) from None
        raise HTTPException(
            status_code=503,
            detail="Facebook connection flows could not be verified.",
        ) from None


@app.get("/docs", include_in_schema=False)
def swagger_ui_html():
    response = get_swagger_ui_html(
        openapi_url=app.openapi_url or "",
        title="FastAPI - Swagger UI",
        oauth2_redirect_url="/docs/oauth2-redirect",
    )
    html = response.body.decode("utf-8")
    bundle_marker = "const ui = SwaggerUIBundle({"
    if html.count(bundle_marker) != 1:
        raise RuntimeError("Could not configure the Swagger UI request interceptor.")

    interceptor = """requestInterceptor: function(request) {
        const method = (request.method || "GET").toUpperCase();
        if (!["POST", "PUT", "PATCH", "DELETE"].includes(method)) {
            return request;
        }

        let requestUrl;
        try {
            requestUrl = new URL(request.url, window.location.href);
        } catch (_error) {
            return request;
        }
        if (requestUrl.origin !== window.location.origin) {
            return request;
        }

        const cookiePrefix = "__Host-backend_csrf=";
        const csrfCookie = document.cookie
            .split(";")
            .map((cookie) => cookie.trim())
            .find((cookie) => cookie.startsWith(cookiePrefix));
        if (!csrfCookie) {
            return request;
        }

        const csrfToken = csrfCookie.slice(cookiePrefix.length);
        request.headers = request.headers || {};
        request.headers["X-CSRF-Token"] = csrfToken;
        return request;
    },"""
    html = html.replace(
        bundle_marker,
        "{}\n    {}".format(bundle_marker, interceptor),
        1,
    )
    return HTMLResponse(content=html)


@app.get("/docs/oauth2-redirect", include_in_schema=False)
def swagger_ui_oauth2_redirect():
    return get_swagger_ui_oauth2_redirect_html()


def _video_asset_preview_url(media_asset_id: str) -> str:
    return "/media/assets/{}/content".format(media_asset_id)


def _media_url(post: Post) -> str | None:
    if post.media_asset_id and post.media_type in {"video", "reel"}:
        return _video_asset_preview_url(str(post.media_asset_id))
    return post.media_url or post.image_url


def _required_media_url(post: Post) -> str:
    media_url = _media_url(post)
    if not media_url:
        raise HTTPException(status_code=422, detail="A media URL is required.")
    return media_url


def _require_image_publishing_supported(post: Post) -> None:
    media_type = (post.media_type or "unknown").casefold()
    if media_type == "unknown":
        raise HTTPException(
            status_code=409,
            detail="The post media type is unknown and must be verified before publishing.",
        )
    if media_type != "image":
        if media_type in {"video", "reel"}:
            raise HTTPException(
                status_code=501,
                detail="Video and Reel publishing are not enabled.",
            )
        raise HTTPException(
            status_code=409,
            detail="The post has an unsupported media type.",
        )


def _utc_isoformat(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    else:
        value = value.astimezone(timezone.utc)
    return value.isoformat()


def _post_response(post: Post, facebook_reel_id: str | None = None) -> dict[str, object]:
    media_url = _media_url(post)
    return {
        "post_id": post.id,
        "media_asset_id": post.media_asset_id,
        "user_id": post.user_id,
        "user_name": post.user_name,
        "media_type": post.media_type or "unknown",
        "media_url": media_url,
        "caption": post.caption,
        "platform": post.platform,
        "status": post.status,
        "created_at": _utc_isoformat(post.created_at),
        "published_at": _utc_isoformat(post.published_at),
        "instagram_media_id": post.instagram_media_id,
        "instagram_permalink": post.instagram_permalink,
        "facebook_post_id": post.facebook_post_id,
        "facebook_reel_id": facebook_reel_id,
        "facebook_permalink": post.facebook_permalink,
        "facebook_page_id": post.facebook_page_id,
        "instagram_account_id": post.instagram_account_id,
        "instagram_status": post.instagram_status,
        "facebook_status": post.facebook_status,
        "image_url": media_url,
    }


def _facebook_video_job_response(
    job: FacebookVideoJob,
    post: Post,
) -> dict[str, object]:
    return {
        "post_id": job.post_id,
        "state": job.state,
        "phase": job.phase,
        "facebook_video_id": post.facebook_video_id,
        "facebook_post_id": post.facebook_post_id,
        "facebook_permalink": post.facebook_permalink,
        "created_at": _utc_isoformat(job.created_at),
        "updated_at": _utc_isoformat(job.updated_at),
        "last_polled_at": _utc_isoformat(job.last_polled_at),
        "next_poll_at": _utc_isoformat(job.next_poll_at),
        "completed_at": _utc_isoformat(job.completed_at),
        "meta_publish_verified_at": _utc_isoformat(
            job.meta_publish_verified_at
        ),
        "status_url": f"/posts/{job.post_id}/publish/facebook/video",
    }


def _media_asset_response(asset: MediaAsset) -> dict[str, object]:
    if asset.media_type in {"video", "reel"}:
        media_url = _video_asset_preview_url(str(asset.id))
    else:
        try:
            media_url = public_media_url(asset.storage_key)
        except MediaStorageConfigurationError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from None
        except MediaUploadError:
            raise HTTPException(
                status_code=503,
                detail="The media asset has an invalid storage key.",
            ) from None
    return {
        "media_asset_id": str(asset.id),
        "media_type": asset.media_type,
        "mime_type": asset.mime_type,
        "file_size": asset.file_size,
        "sha256_hex": asset.sha256_hex,
        "created_at": _utc_isoformat(asset.created_at),
        "media_url": media_url,
    }


def _require_post_owner(post: Post, user: AuthenticatedUser) -> None:
    if not user.internal_user_id or post.owner_user_id != user.internal_user_id:
        raise HTTPException(status_code=404, detail="Post not found.")


def _require_manual_post(db: Session, post: Post, user: AuthenticatedUser) -> None:
    _require_post_owner(post, user)
    if publishing.is_managed(db, post.id):
        raise HTTPException(status_code=409, detail="Manage this post through its publishing group.")


def _require_internal_user_id(user: AuthenticatedUser) -> str:
    if not user.internal_user_id:
        raise HTTPException(
            status_code=401,
            detail="An internally resolved identity is required.",
        )
    return user.internal_user_id


def validate_instagram_account_target(
    db: Session,
    internal_user_id: str,
    account_id: str,
) -> None:
    account = InstagramAccountCredential
    connection = InstagramBusinessConnection
    try:
        # Lock both rows through post creation without loading credential material.
        target = db.execute(
            select(account.is_active, connection.connection_status)
            .join_from(
                account,
                connection,
                (connection.id == account.business_connection_id)
                & (connection.internal_user_id == account.internal_user_id),
            )
            .where(
                account.internal_user_id == internal_user_id,
                account.instagram_user_id == account_id,
            )
            .with_for_update()
        ).one_or_none()
    except SQLAlchemyError:
        try:
            db.rollback()
        except SQLAlchemyError:
            raise HTTPException(
                status_code=503,
                detail="Instagram connection validation failed; inspect database state.",
            ) from None
        raise HTTPException(
            status_code=503, detail="Instagram connection could not be validated."
        ) from None

    if target is None:
        raise HTTPException(status_code=404, detail="Instagram connection not found.")
    if not target.is_active or target.connection_status != "active":
        raise HTTPException(
            status_code=409, detail="Instagram connection is inactive or unavailable."
        )


def validate_facebook_page_target(
    db: Session,
    internal_user_id: str,
    page_id: str,
) -> FacebookPageCredential:
    if (
        not isinstance(page_id, str)
        or not page_id
        or page_id != page_id.strip()
        or len(page_id) > 255
        or any(ord(character) < 32 for character in page_id)
    ):
        raise HTTPException(status_code=422, detail="A valid Facebook Page ID is required.")

    try:
        credential = db.scalar(
            select(FacebookPageCredential)
            .where(
                FacebookPageCredential.internal_user_id == internal_user_id,
                FacebookPageCredential.page_id == page_id,
            )
            .with_for_update()
        )
    except SQLAlchemyError:
        try:
            db.rollback()
        except SQLAlchemyError:
            raise HTTPException(
                status_code=503,
                detail="Facebook Page connection validation failed; inspect database state.",
            ) from None
        raise HTTPException(
            status_code=503,
            detail="Facebook Page connection could not be validated.",
        ) from None

    if credential is None:
        raise HTTPException(status_code=404, detail="Facebook Page connection not found.")
    if not credential.is_active or not credential.encrypted_access_token:
        raise HTTPException(
            status_code=409,
            detail="Facebook Page connection is inactive or unavailable.",
        )
    return credential


def _get_facebook_credentials_for_post(
    db: Session,
    post: Post,
) -> tuple[str, str]:
    owner_user_id = post.owner_user_id
    page_id = post.facebook_page_id
    if not owner_user_id or not page_id:
        raise FacebookConfigurationError(
            "The post has no verified owner-specific Facebook Page target."
        )

    try:
        credential = db.scalar(
            select(FacebookPageCredential).where(
                FacebookPageCredential.internal_user_id == owner_user_id,
                FacebookPageCredential.page_id == page_id,
            ).execution_options(populate_existing=True)
        )
    except SQLAlchemyError:
        try:
            db.rollback()
        except SQLAlchemyError:
            raise FacebookConfigurationError(
                "Facebook Page credentials are unavailable."
            ) from None
        raise FacebookConfigurationError(
            "Facebook Page credentials are unavailable."
        ) from None

    if (
        credential is None
        or not credential.is_active
        or not credential.encrypted_access_token
    ):
        raise FacebookConfigurationError(
            "The selected Facebook Page is not actively connected."
        )

    expires_at = credential.token_expires_at
    if expires_at is not None:
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        else:
            expires_at = expires_at.astimezone(timezone.utc)
        if expires_at <= datetime.now(timezone.utc):
            raise FacebookConfigurationError(
                "The selected Facebook Page credential has expired."
            )

    try:
        access_token = get_facebook_page_access_token(
            db,
            owner_user_id,
            page_id,
        )
    except FacebookCredentialError:
        raise FacebookConfigurationError(
            "The selected Facebook Page credential cannot be used."
        ) from None
    except SQLAlchemyError:
        try:
            db.rollback()
        except SQLAlchemyError:
            raise FacebookConfigurationError(
                "Facebook Page credentials are unavailable."
            ) from None
        raise FacebookConfigurationError(
            "Facebook Page credentials are unavailable."
        ) from None
    if access_token is None:
        raise FacebookConfigurationError(
            "The selected Facebook Page is not actively connected."
        )
    return page_id, access_token


def _active_facebook_page_connection_exists(
    internal_user_id: str,
    page_id: str,
    checked_at: datetime,
):
    return exists(
        select(1).where(
            FacebookPageCredential.internal_user_id == internal_user_id,
            FacebookPageCredential.page_id == page_id,
            FacebookPageCredential.is_active.is_(True),
            FacebookPageCredential.encrypted_access_token.is_not(None),
            or_(
                FacebookPageCredential.token_expires_at.is_(None),
                FacebookPageCredential.token_expires_at > checked_at,
            ),
        )
    )


def _get_instagram_credentials_for_owner(
    db: Session,
    internal_user_id: str,
    instagram_account_id: str,
) -> tuple[str, str]:
    if instagram_account_id is not None:
        try:
            token = get_instagram_publishing_token(db, internal_user_id, instagram_account_id)
        except (SQLAlchemyError, InstagramCredentialError, InstagramBusinessCredentialError):
            raise InstagramConfigurationError(
                "Instagram publishing credentials are unavailable."
            ) from None
        if token:
            return token, instagram_account_id
    raise InstagramConfigurationError(
        "Instagram publishing credentials are unavailable."
    )


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _commit_or_raise(db: Session, detail: object) -> None:
    try:
        db.commit()
    except SQLAlchemyError:
        try:
            db.rollback()
        except SQLAlchemyError:
            raise HTTPException(status_code=503, detail=detail) from None
        raise HTTPException(status_code=503, detail=detail) from None


def _graph_error_detail(error: InstagramGraphAPIError) -> dict:
    detail = {
        "message": error.message,
        "api_http_status": error.http_status,
    }
    if error.error_type is not None:
        detail["error_type"] = error.error_type
    if error.error_code is not None:
        detail["error_code"] = error.error_code
    if error.error_subcode is not None:
        detail["error_subcode"] = error.error_subcode
    return detail


def _instagram_publishing_error_detail(error: InstagramPublishingError) -> dict:
    if isinstance(error, InstagramGraphAPIError):
        return _graph_error_detail(error)

    detail = {"message": error.message}
    if isinstance(error, InstagramTransportError):
        detail["operation"] = error.operation
    if isinstance(error, InstagramContainerStatusError):
        if error.container_status_code is not None:
            detail["container_status_code"] = error.container_status_code
        if error.container_status is not None:
            detail["container_status"] = error.container_status
    return detail


@app.get("/")
def home():
    return {"message": "Social Media Backend Running"}


@app.get("/auth/facebook/login", dependencies=[Depends(client_limit("oauth"))])
def facebook_login():
    try:
        authorization_url, state = begin_facebook_login()
    except FacebookOAuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from None

    response = RedirectResponse(authorization_url, status_code=302)
    response.headers["Cache-Control"] = "no-store"
    response.set_cookie(
        OAUTH_STATE_COOKIE,
        state,
        max_age=OAUTH_STATE_TTL_SECONDS,
        path=OAUTH_STATE_COOKIE_PATH,
        secure=True,
        httponly=True,
        samesite="lax",
    )
    return response


@app.get("/auth/facebook/callback", dependencies=[Depends(client_limit("oauth"))])
def facebook_callback(request: Request, db: Session = Depends(get_db)):
    try:
        profile = complete_facebook_login(
            request.query_params.get("code"),
            request.query_params.get("state"),
            request.cookies.get(OAUTH_STATE_COOKIE),
        )
        internal_user_id = resolve_internal_user_id(
            db,
            provider="facebook",
            authority=profile.authority,
            subject=profile.subject,
        )
        success_url = _frontend_oauth_redirect("FRONTEND_OAUTH_SUCCESS_URL")
        session_token, csrf_token, session_id, expires_at = create_backend_session(
            profile,
            internal_user_id,
        )
        db.add(
            BackendSessionRecord(
                session_id_hash=backend_session_id_hash(session_id),
                user_id=profile.user_id,
                internal_user_id=internal_user_id,
                expires_at=datetime.fromtimestamp(expires_at, timezone.utc),
            )
        )
        _commit_or_raise(
            db,
            "The authenticated session could not be stored.",
        )
        response = RedirectResponse(success_url, status_code=303)
        response.headers["Cache-Control"] = "no-store"
        response.set_cookie(
            BACKEND_SESSION_COOKIE,
            session_token,
            max_age=BACKEND_SESSION_TTL_SECONDS,
            path="/",
            secure=True,
            httponly=True,
            samesite="lax",
        )
        response.set_cookie(
            BACKEND_CSRF_COOKIE,
            csrf_token,
            max_age=BACKEND_SESSION_TTL_SECONDS,
            path="/",
            secure=True,
            httponly=False,
            samesite="lax",
        )
    except FacebookOAuthError as exc:
        try:
            response = RedirectResponse(_frontend_oauth_redirect("FRONTEND_OAUTH_ERROR_URL"), status_code=303)
        except HTTPException:
            response = JSONResponse({"detail": exc.message}, status_code=exc.status_code)
    except (HTTPException, IdentityResolutionError):
        try:
            response = RedirectResponse(_frontend_oauth_redirect("FRONTEND_OAUTH_ERROR_URL"), status_code=303)
        except HTTPException:
            response = JSONResponse({"detail": "The authenticated session could not be stored."}, status_code=503)

    response.headers["Cache-Control"] = "no-store"
    response.delete_cookie(
        OAUTH_STATE_COOKIE,
        path=OAUTH_STATE_COOKIE_PATH,
        secure=True,
        httponly=True,
        samesite="lax",
    )
    return response


@app.get("/auth/csrf")
def csrf_token(request: Request, current_user: AuthenticatedUser = Depends(get_current_user)):
    token = request.cookies.get(BACKEND_CSRF_COOKIE, "")
    if not token or not current_user.session_id:
        raise HTTPException(status_code=401, detail="An authenticated backend session is required.")
    response = JSONResponse({"csrf_token": token})
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-CSRF-Token"] = token
    return response


@app.post("/auth/logout", dependencies=[Depends(user_limit("oauth"))])
def logout(
    request: Request,
    db: Session = Depends(get_db),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    session_id = current_user.session_id
    if session_id is None:
        cookie_token = request.cookies.get(BACKEND_SESSION_COOKIE)
        if cookie_token:
            try:
                cookie_session = decode_backend_session(cookie_token)
            except (FacebookOAuthError, InvalidBackendSession):
                cookie_session = None
            if (
                cookie_session is not None
                and current_user.internal_user_id
                and cookie_session.internal_user_id == current_user.internal_user_id
            ):
                session_id = cookie_session.session_id

    if session_id is not None:
        try:
            session_record = db.get(
                BackendSessionRecord,
                backend_session_id_hash(session_id),
            )
        except SQLAlchemyError:
            try:
                db.rollback()
            except SQLAlchemyError:
                raise HTTPException(
                    status_code=503,
                    detail="Backend session revocation could not be confirmed.",
                ) from None
            raise HTTPException(
                status_code=503,
                detail="Backend session revocation could not be confirmed.",
            ) from None
        if (
            session_record is not None
            and current_user.internal_user_id
            and session_record.internal_user_id == current_user.internal_user_id
            and session_record.revoked_at is None
        ):
            session_record.revoked_at = datetime.now(timezone.utc)
            _commit_or_raise(
                db,
                "Backend session revocation could not be confirmed.",
            )

    response = JSONResponse({"logged_out": True})
    response.headers["Cache-Control"] = "no-store"
    response.delete_cookie(
        BACKEND_SESSION_COOKIE,
        path="/",
        secure=True,
        httponly=True,
        samesite="lax",
    )
    response.delete_cookie(
        BACKEND_CSRF_COOKIE,
        path="/",
        secure=True,
        httponly=False,
        samesite="lax",
    )
    return response


@app.post(
    "/integrations/facebook/connect",
    response_model=FacebookConnectionStartResponse,
    dependencies=[Depends(user_limit("oauth"))],
)
def start_facebook_page_connection(
    db: Session = Depends(get_db),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    internal_user_id, session_id = _require_backend_session(current_user)
    try:
        get_facebook_page_connection_settings()
    except FacebookOAuthError as exc:
        return _facebook_connection_response(
            {"detail": exc.message},
            exc.status_code,
        )

    _cleanup_facebook_connection_flows(db)
    try:
        state, _record = create_facebook_connection_state(
            db,
            internal_user_id,
            session_id,
        )
    except (FacebookConnectionStateError, FacebookOAuthError) as exc:
        db.rollback()
        status_code = (
            exc.status_code if isinstance(exc, FacebookOAuthError) else 401
        )
        message = (
            exc.message
            if isinstance(exc, FacebookOAuthError)
            else "An active backend session is required."
        )
        return _facebook_connection_response({"detail": message}, status_code)
    except SQLAlchemyError:
        import traceback
        traceback.print_exc()
        db.rollback()
        return _facebook_connection_response(
            {"detail": "Facebook connection could not be started."},
            503,
        )

    _commit_or_raise(db, "Facebook connection could not be started.")
    start_response = FacebookConnectionStartResponse(
        continuation_url="/integrations/facebook/continue"
    )
    response = _facebook_connection_response(
        start_response.model_dump()
    )
    response.set_cookie(
        FACEBOOK_PAGE_CONNECTION_STATE_COOKIE,
        state,
        max_age=FACEBOOK_CONNECTION_STATE_TTL_SECONDS,
        path="/",
        secure=True,
        httponly=True,
        samesite="lax",
    )
    return response


@app.get(
    "/integrations/facebook/continue",
    status_code=302,
    response_class=RedirectResponse,
    responses={
        302: {"description": "Redirect to the Meta OAuth authorization page."},
        400: {"description": "The connection flow cookie is missing."},
        410: {"description": "The connection flow is expired or unavailable."},
        503: {"description": "The connection flow could not be verified."},
    },
    dependencies=[Depends(user_limit("oauth"))],
)
def continue_facebook_page_connection(
    request: Request,
    db: Session = Depends(get_db),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    internal_user_id, session_id = _require_backend_session(current_user)
    state = request.cookies.get(FACEBOOK_PAGE_CONNECTION_STATE_COOKIE)
    if not state:
        return _facebook_connection_response(
            {"detail": "An active Facebook connection flow is required."},
            400,
            clear_state_cookie=True,
        )

    try:
        state_is_pending = is_facebook_connection_state_pending(
            db,
            state,
            internal_user_id,
            session_id,
        )
    except SQLAlchemyError as exc:
        import logging
        logging.getLogger(__name__).exception("publishing storage failure type=%s", type(exc).__name__)
        db.rollback()
        return _facebook_connection_response(
            {"detail": "Facebook connection state could not be verified."},
            503,
        )
    if not state_is_pending:
        return _facebook_connection_response(
            {"detail": "Facebook connection state is expired or unavailable."},
            410,
            clear_state_cookie=True,
        )

    try:
        authorization_url = begin_facebook_page_connection(state)
    except FacebookOAuthError as exc:
        return _facebook_connection_response(
            {"detail": exc.message},
            exc.status_code,
        )

    response = RedirectResponse(authorization_url, status_code=302)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.get("/integrations/facebook/callback", dependencies=[Depends(user_limit("oauth"))])
def facebook_page_connection_callback(
    request: Request,
    db: Session = Depends(get_db),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    query = request.query_params
    code = query.get("code")
    state = query.get("state")
    oauth_error = query.get("error")
    request.scope["query_string"] = b""

    internal_user_id, session_id = _require_backend_session(current_user)
    state_cookie = request.cookies.get(FACEBOOK_PAGE_CONNECTION_STATE_COOKIE)
    if (
        not state
        or not state_cookie
        or not hmac.compare_digest(
            state.encode("utf-8"),
            state_cookie.encode("utf-8"),
        )
    ):
        return _facebook_connection_response(
            {"detail": "Facebook connection state is invalid or expired."},
            400,
            clear_state_cookie=True,
        )

    _cleanup_facebook_connection_flows(db)
    try:
        consumed = consume_facebook_connection_state(
            db,
            state,
            internal_user_id,
            session_id,
        )
    except SQLAlchemyError:
        db.rollback()
        return _facebook_connection_response(
            {"detail": "Facebook connection state could not be verified."},
            503,
            clear_state_cookie=True,
        )
    if not consumed:
        db.rollback()
        return _facebook_connection_response(
            {"detail": "Facebook connection state is invalid or expired."},
            400,
            clear_state_cookie=True,
        )
    _commit_or_raise(db, "Facebook connection state could not be verified.")

    if oauth_error or not code:
        return _facebook_connection_response(
            {"detail": "Facebook Page authorization was not completed."},
            400,
            clear_state_cookie=True,
        )

    try:
        user_access_token = exchange_facebook_page_connection_code(code)
        token_metadata = getattr(user_access_token, "metadata", {})
        if not lock_active_facebook_connection_session(
            db,
            internal_user_id,
            session_id,
        ):
            db.rollback()
            return _facebook_connection_response(
                {"detail": "The authenticated backend session is no longer active."},
                401,
                clear_state_cookie=True,
            )
        store_pending_facebook_connection(
            db,
            state,
            internal_user_id,
            session_id,
            user_access_token,
        )
        if os.getenv("FACEBOOK_INSIGHTS_REAUTH_REQUIRED", "0") != "1":
            provider_user_id = get_facebook_user_identity(user_access_token)
            now = datetime.now(timezone.utc)
            expires_in = token_metadata.get("expires_in")
            token_expires_at = now + __import__("datetime").timedelta(seconds=expires_in) if isinstance(expires_in, (int, float)) and expires_in > 0 else None
            data_expiry = token_metadata.get("data_access_expiration_time", token_metadata.get("data_access_expires_at"))
            data_access_expires_at = datetime.fromtimestamp(data_expiry, timezone.utc) if isinstance(data_expiry, (int, float)) and data_expiry > 0 else None
            store_facebook_user_credential(db, internal_user_id, provider_user_id, user_access_token, token_expires_at, data_access_expires_at)
            _commit_or_raise(db, "Facebook Page authorization could not be stored.")
        # Insights reauthorization keeps the replacement staged in the
        # encrypted pending-flow record until Page validation completes.
    except FacebookOAuthError as exc:
        db.rollback()
        return _facebook_connection_response(
            {"detail": exc.message},
            exc.status_code,
            clear_state_cookie=True,
        )
    except (FacebookCredentialError, FacebookConnectionStateError):
        db.rollback()
        return _facebook_connection_response(
            {"detail": "Facebook Page authorization could not be stored."},
            503,
            clear_state_cookie=True,
        )
    except HTTPException as exc:
        return _facebook_connection_response(
            {"detail": exc.detail},
            exc.status_code,
            clear_state_cookie=True,
        )
    except SQLAlchemyError:
        db.rollback()
        return _facebook_connection_response(
            {"detail": "Facebook Page authorization could not be stored."},
            503,
            clear_state_cookie=True,
        )

    return _facebook_connection_response(
        {
            "authorized": True,
            "next": "/integrations/facebook/pages/available",
        }
    )


@app.get("/integrations/facebook/pages/available", dependencies=[Depends(user_limit("oauth"))])
def get_available_facebook_pages(
    request: Request,
    db: Session = Depends(get_db),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    internal_user_id, session_id = _require_backend_session(current_user)
    state = request.cookies.get(FACEBOOK_PAGE_CONNECTION_STATE_COOKIE)
    if not state:
        return _facebook_connection_response(
            {"detail": "An active Facebook connection flow is required."},
            400,
        )

    _cleanup_facebook_connection_flows(db)
    _commit_or_raise(db, "Facebook connection flows could not be cleaned up.")
    try:
        user_access_token = get_pending_facebook_user_access_token(
            db,
            state,
            internal_user_id,
            session_id,
        )
    except FacebookCredentialError:
        return _facebook_connection_response(
            {"detail": "Facebook Page authorization is unavailable."},
            503,
            clear_state_cookie=True,
        )
    if user_access_token is None:
        return _facebook_connection_response(
            {"detail": "Facebook Page authorization is expired or unavailable."},
            410,
            clear_state_cookie=True,
        )

    try:
        pages = get_facebook_pages_for_connection(user_access_token)
    except FacebookOAuthError as exc:
        if exc.status_code in {401, 403}:
            discarded = discard_pending_facebook_connection(
                db,
                state,
                internal_user_id,
                session_id,
            )
            if discarded:
                _commit_or_raise(
                    db,
                    "Expired Facebook Page authorization could not be removed.",
                )
        return _facebook_connection_response(
            {"detail": exc.message},
            exc.status_code,
            clear_state_cookie=exc.status_code in {401, 403},
        )

    return _facebook_connection_response(
        {
            "pages": [
                {"page_id": page.page_id, "page_name": page.page_name}
                for page in pages
            ]
        }
    )


@app.post(
    "/integrations/facebook/pages/diagnostics",
    response_model=FacebookPageConnectionDiagnosticsResponse,
    dependencies=[Depends(user_limit("oauth"))],
)
def diagnose_facebook_page_connection(
    request: Request,
    db: Session = Depends(get_db),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    if not facebook_page_connection_diagnostics_enabled():
        raise HTTPException(status_code=404, detail="Not found.")

    internal_user_id, session_id = _require_backend_session(current_user)
    state = request.cookies.get(FACEBOOK_PAGE_CONNECTION_STATE_COOKIE)
    if not state:
        return _facebook_connection_response(
            {"detail": "An active Facebook connection flow is required."},
            400,
            clear_state_cookie=True,
        )

    try:
        user_access_token = get_pending_facebook_user_access_token(
            db,
            state,
            internal_user_id,
            session_id,
        )
    except FacebookCredentialError:
        return _facebook_connection_response(
            {"detail": "Facebook Page authorization is unavailable."},
            503,
            clear_state_cookie=True,
        )
    if user_access_token is None:
        return _facebook_connection_response(
            {"detail": "Facebook Page authorization is expired or unavailable."},
            410,
            clear_state_cookie=True,
        )

    try:
        diagnostics = get_facebook_page_connection_diagnostics(
            user_access_token
        )
    except FacebookOAuthError as exc:
        return _facebook_connection_response(
            {"detail": exc.message},
            exc.status_code,
        )

    credentials = list(db.scalars(select(FacebookPageCredential).where(
        FacebookPageCredential.internal_user_id == internal_user_id,
        FacebookPageCredential.is_active.is_(True),
    )))
    credential = credentials[0] if len(credentials) == 1 and diagnostics.total_raw_pages == 1 else None
    if credential is not None:
        # Persist only sanitized, provider-returned diagnostics and bind them
        # to the exact active credential identity/version.
        evidence = db.scalar(select(FacebookStoryEligibilityEvidence).where(
            FacebookStoryEligibilityEvidence.page_credential_id == credential.id,
        ))
        now = datetime.now(timezone.utc)
        values = dict(
            internal_user_id=internal_user_id, page_credential_id=credential.id,
            page_id=credential.page_id, credential_key_version=credential.encryption_key_version,
            pages_show_list=diagnostics.pages_show_list,
            pages_read_engagement=diagnostics.pages_read_engagement,
            pages_manage_posts=diagnostics.pages_manage_posts,
            pages_read_user_content=diagnostics.pages_read_user_content,
            read_insights=diagnostics.read_insights,
            verified_tasks=",".join(diagnostics.verified_tasks),
            verified_at=now, expires_at=now + __import__("datetime").timedelta(hours=1),
            provenance="facebook_oauth_diagnostics",
        )
        if evidence is None:
            db.add(FacebookStoryEligibilityEvidence(**values))
        else:
            for key, value in values.items(): setattr(evidence, key, value)
        _commit_or_raise(db, "Facebook Story eligibility evidence could not be saved.")

    response_model = FacebookPageConnectionDiagnosticsResponse(
        permissions=FacebookPagePermissionDiagnostics(
            pages_show_list=diagnostics.pages_show_list,
            pages_read_engagement=diagnostics.pages_read_engagement,
            pages_manage_posts=diagnostics.pages_manage_posts,
            pages_read_user_content=diagnostics.pages_read_user_content,
        ),
        total_raw_pages=diagnostics.total_raw_pages,
        pages_with_valid_tasks=diagnostics.pages_with_valid_tasks,
        pages_with_publish_tasks=diagnostics.pages_with_publish_tasks,
        pages_excluded_by_eligibility=diagnostics.pages_excluded_by_eligibility,
    )
    return _facebook_connection_response(response_model.model_dump())


@app.post("/integrations/facebook/connections", dependencies=[Depends(user_limit("oauth"))])
def connect_facebook_pages(
    selection: FacebookPageSelection,
    request: Request,
    db: Session = Depends(get_db),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    internal_user_id, session_id = _require_backend_session(current_user)
    state = request.cookies.get(FACEBOOK_PAGE_CONNECTION_STATE_COOKIE)
    if not state:
        return _facebook_connection_response(
            {"detail": "An active Facebook connection flow is required."},
            400,
        )

    _cleanup_facebook_connection_flows(db)
    _commit_or_raise(db, "Facebook connection flows could not be cleaned up.")
    try:
        user_access_token = consume_pending_facebook_connection(
            db,
            state,
            internal_user_id,
            session_id,
        )
    except FacebookCredentialError:
        _commit_or_raise(
            db,
            "Facebook Page authorization could not be removed.",
        )
        return _facebook_connection_response(
            {"detail": "Facebook Page authorization is unavailable."},
            503,
            clear_state_cookie=True,
        )
    except SQLAlchemyError:
        db.rollback()
        return _facebook_connection_response(
            {"detail": "Facebook Page authorization could not be consumed."},
            503,
            clear_state_cookie=True,
        )
    if user_access_token is None:
        db.rollback()
        return _facebook_connection_response(
            {"detail": "Facebook Page authorization is expired or already used."},
            410,
            clear_state_cookie=True,
        )
    _commit_or_raise(db, "Facebook Page authorization could not be consumed.")

    try:
        authorized_pages = get_facebook_pages_for_connection(user_access_token)
    except FacebookOAuthError as exc:
        return _facebook_connection_response(
            {"detail": exc.message},
            exc.status_code,
            clear_state_cookie=True,
        )

    pages_by_id = {page.page_id: page for page in authorized_pages}
    if any(page_id not in pages_by_id for page_id in selection.page_ids):
        return _facebook_connection_response(
            {
                "detail": (
                    "One or more selected Pages are not available for publishing."
                )
            },
            403,
            clear_state_cookie=True,
        )

    try:
        diagnostics = get_facebook_page_connection_diagnostics(user_access_token) if os.getenv("FACEBOOK_INSIGHTS_REAUTH_REQUIRED", "0") == "1" else None
    except FacebookOAuthError as exc:
        return _facebook_connection_response({"detail": exc.message}, exc.status_code, clear_state_cookie=True)
    required_publish_permissions = (
        diagnostics.pages_show_list, diagnostics.pages_read_engagement,
        diagnostics.pages_manage_posts, diagnostics.pages_read_user_content,
    ) if diagnostics is not None else ()
    if diagnostics is not None and any(status != "granted" for status in required_publish_permissions):
        return _facebook_connection_response({"detail": "Facebook Page publishing permissions could not be verified."}, 403, clear_state_cookie=True)
    if diagnostics is not None and diagnostics.pages_with_publish_tasks < 1:
        return _facebook_connection_response({"detail": "Facebook Page publishing tasks could not be verified."}, 403, clear_state_cookie=True)
    if os.getenv("FACEBOOK_INSIGHTS_REAUTH_REQUIRED", "0") == "1" and (diagnostics is None or diagnostics.read_insights != "granted"):
        return _facebook_connection_response({"detail": "Facebook read_insights permission is required for this reauthorization."}, 403, clear_state_cookie=True)

    try:
        session_active = lock_active_facebook_connection_session(
            db,
            internal_user_id,
            session_id,
        )
    except SQLAlchemyError:
        db.rollback()
        return _facebook_connection_response(
            {"detail": "The authenticated backend session could not be verified."},
            503,
            clear_state_cookie=True,
        )
    if not session_active:
        db.rollback()
        return _facebook_connection_response(
            {"detail": "The authenticated backend session is no longer active."},
            401,
            clear_state_cookie=True,
        )

    try:
        connected_pages = [
            pages_by_id[page_id] for page_id in selection.page_ids
        ]
        for page in connected_pages:
            store_facebook_page_credential(
                db,
                internal_user_id,
                page.page_id,
                page.page_access_token,
                page_name=page.page_name,
            )
        if os.getenv("FACEBOOK_INSIGHTS_REAUTH_REQUIRED", "0") == "1":
            provider_user_id = get_facebook_user_identity(user_access_token)
            store_facebook_user_credential(db, internal_user_id, provider_user_id, user_access_token)
        _commit_or_raise(db, "Facebook Page connections could not be saved.")
    except FacebookCredentialError:
        db.rollback()
        return _facebook_connection_response(
            {"detail": "Facebook Page connections could not be saved."},
            503,
            clear_state_cookie=True,
        )
    except HTTPException as exc:
        return _facebook_connection_response(
            {"detail": exc.detail},
            exc.status_code,
            clear_state_cookie=True,
        )
    except SQLAlchemyError:
        db.rollback()
        return _facebook_connection_response(
            {"detail": "Facebook Page connections could not be saved."},
            503,
            clear_state_cookie=True,
        )

    return _facebook_connection_response(
        {
            "connections": [
                {"page_id": page.page_id, "page_name": page.page_name}
                for page in connected_pages
            ]
        },
        clear_state_cookie=True,
    )


@app.get("/integrations/facebook/connections", dependencies=[Depends(user_limit("oauth"))])
def get_facebook_connections(
    db: Session = Depends(get_db),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    internal_user_id = _require_internal_user_id(current_user)
    try:
        credentials = db.scalars(
            select(FacebookPageCredential)
            .where(
                FacebookPageCredential.internal_user_id == internal_user_id,
                FacebookPageCredential.is_active.is_(True),
            )
            .order_by(FacebookPageCredential.page_name, FacebookPageCredential.page_id)
        ).all()
    except SQLAlchemyError:
        raise HTTPException(
            status_code=503,
            detail="Facebook Page connections could not be loaded.",
        ) from None
    response = _facebook_connection_response(
        {
            "connections": [
                {"page_id": credential.page_id, "page_name": credential.page_name}
                for credential in credentials
            ]
        }
    )
    return response


@app.delete("/integrations/facebook/connections/{page_id}", dependencies=[Depends(user_limit("oauth"))])
def disconnect_facebook_page(
    page_id: str,
    db: Session = Depends(get_db),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    internal_user_id = _require_internal_user_id(current_user)
    try:
        disconnected = disconnect_facebook_page_credential(
            db,
            internal_user_id,
            page_id,
        )
    except SQLAlchemyError:
        db.rollback()
        raise HTTPException(
            status_code=503,
            detail="Facebook Page connection could not be disconnected.",
        ) from None
    if not disconnected:
        raise HTTPException(status_code=404, detail="Facebook Page connection not found.")
    _commit_or_raise(
        db,
        "Facebook Page connection could not be disconnected.",
    )
    return _facebook_connection_response({"disconnected": True})


@app.post(
    "/integrations/instagram/connect",
    response_model=InstagramConnectionStartResponse,
    dependencies=[Depends(user_limit("oauth"))],
)
def start_instagram_connection(
    db: Session = Depends(get_db),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    internal_user_id, session_id = _require_backend_session(current_user)
    try:
        get_instagram_oauth_settings()
    except InstagramOAuthError as exc:
        return _instagram_connection_response(
            {"detail": exc.message},
            exc.status_code,
        )
    try:
        cleanup_instagram_connection_states(db)
        state, _record = create_instagram_connection_state(
            db,
            internal_user_id,
            session_id,
        )
    except InstagramConnectionStateError:
        db.rollback()
        return _instagram_connection_response(
            {"detail": "An active backend session is required."},
            401,
            clear_state_cookie=True,
        )
    except SQLAlchemyError:
        db.rollback()
        return _instagram_connection_response(
            {"detail": "Instagram connection could not be started."},
            503,
            clear_state_cookie=True,
        )
    try:
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        return _instagram_connection_response(
            {"detail": "Instagram connection could not be started."},
            503,
            clear_state_cookie=True,
        )

    response = _instagram_connection_response(
        InstagramConnectionStartResponse(
            continuation_url="/integrations/instagram/continue"
        ).model_dump()
    )
    response.set_cookie(
        INSTAGRAM_CONNECTION_STATE_COOKIE,
        state,
        max_age=INSTAGRAM_CONNECTION_STATE_TTL_SECONDS,
        path="/",
        secure=True,
        httponly=True,
        samesite="lax",
    )
    return response


@app.get(
    "/integrations/instagram/continue",
    status_code=302,
    response_class=RedirectResponse,
    responses={
        302: {"description": "Redirect to Instagram authorization."},
        400: {"description": "The connection flow cookie is missing."},
        410: {"description": "The connection flow is expired or unavailable."},
        503: {"description": "The connection flow could not be verified."},
    },
    dependencies=[Depends(user_limit("oauth"))],
)
def continue_instagram_connection(
    request: Request,
    db: Session = Depends(get_db),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    internal_user_id, session_id = _require_backend_session(current_user)
    state = request.cookies.get(INSTAGRAM_CONNECTION_STATE_COOKIE)
    if not state:
        return _instagram_connection_response(
            {"detail": "An active Instagram connection flow is required."},
            400,
            clear_state_cookie=True,
        )

    try:
        pending = is_instagram_connection_state_pending(
            db,
            state,
            internal_user_id,
            session_id,
        )
    except SQLAlchemyError:
        db.rollback()
        return _instagram_connection_response(
            {"detail": "Instagram connection state could not be verified."},
            503,
            clear_state_cookie=True,
        )
    if not pending:
        return _instagram_connection_response(
            {"detail": "Instagram connection state is expired or unavailable."},
            410,
            clear_state_cookie=True,
        )

    try:
        authorization_url = begin_instagram_login(state)
    except InstagramOAuthError as exc:
        return _instagram_connection_response(
            {"detail": exc.message},
            exc.status_code,
            clear_state_cookie=True,
        )

    response = RedirectResponse(authorization_url, status_code=302)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.get("/integrations/instagram/callback", dependencies=[Depends(user_limit("oauth"))])
def instagram_connection_callback(
    request: Request,
    db: Session = Depends(get_db),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    query = request.query_params
    states = query.getlist("state")
    codes = query.getlist("code")
    oauth_errors = query.getlist("error")
    request.scope["query_string"] = b""

    internal_user_id, session_id = _require_backend_session(current_user)
    state = states[0] if len(states) == 1 else None
    state_cookie = request.cookies.get(INSTAGRAM_CONNECTION_STATE_COOKIE)
    if (
        not state
        or not state_cookie
        or len(state) > 256
        or len(state_cookie) > 256
    ):
        return _instagram_connection_response(
            {"detail": "Instagram connection state is invalid or expired."},
            400,
            clear_state_cookie=True,
        )
    try:
        states_match = hmac.compare_digest(
            state.encode("utf-8"),
            state_cookie.encode("utf-8"),
        )
    except UnicodeError:
        states_match = False
    if not states_match:
        return _instagram_connection_response(
            {"detail": "Instagram connection state is invalid or expired."},
            400,
            clear_state_cookie=True,
        )

    try:
        consumed = consume_instagram_connection_state(
            db,
            state,
            internal_user_id,
            session_id,
        )
    except SQLAlchemyError:
        db.rollback()
        return _instagram_connection_response(
            {"detail": "Instagram connection state could not be verified."},
            503,
            clear_state_cookie=True,
        )
    if not consumed:
        db.rollback()
        return _instagram_connection_response(
            {"detail": "Instagram connection state is invalid or expired."},
            400,
            clear_state_cookie=True,
        )
    try:
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        return _instagram_connection_response(
            {"detail": "Instagram connection state could not be verified."},
            503,
            clear_state_cookie=True,
        )

    if oauth_errors or len(codes) != 1 or not codes[0]:
        return _instagram_connection_response(
            {"detail": "Instagram authorization was not completed."},
            400,
            clear_state_cookie=True,
        )

    try:
        oauth_settings = get_instagram_oauth_settings()
        authorization = complete_instagram_unified_login(
            codes[0],
            settings=oauth_settings,
        )
    except InstagramOAuthError as exc:
        return _instagram_connection_response(
            {"detail": "Instagram authorization could not be completed."},
            exc.status_code,
            clear_state_cookie=True,
        )

    try:
        if not lock_active_facebook_connection_session(
            db,
            internal_user_id,
            session_id,
        ):
            db.rollback()
            return _instagram_connection_response(
                {"detail": "The authenticated backend session is no longer active."},
                401,
                clear_state_cookie=True,
            )
        existing_connection = db.scalar(
            select(InstagramBusinessConnection).where(
                InstagramBusinessConnection.internal_user_id == internal_user_id,
                InstagramBusinessConnection.client_business_id
                == authorization.client_business_id,
                InstagramBusinessConnection.config_id == oauth_settings.config_id,
            )
        )
        expected_token_version = (
            existing_connection.token_version
            if existing_connection is not None
            else None
        )
        connection = store_instagram_business_connection(
            db,
            internal_user_id,
            client_business_id=authorization.client_business_id,
            config_id=oauth_settings.config_id,
            access_token=authorization.access_token,
            accounts=[
                InstagramBusinessAccount(
                    instagram_user_id=account.instagram_user_id,
                    username=account.username,
                )
                for account in authorization.accounts
            ],
            requested_permissions=INSTAGRAM_REQUIRED_PERMISSIONS,
            verified_granted_permissions=authorization.granted_permissions,
            token_expiry_kind=authorization.token_expiry_kind,
            token_expires_at=authorization.token_expires_at,
            expected_token_version=expected_token_version,
        )
        active_credentials = db.scalars(
            select(InstagramAccountCredential)
            .where(
                InstagramAccountCredential.internal_user_id == internal_user_id,
                InstagramAccountCredential.business_connection_id == connection.id,
                InstagramAccountCredential.is_active.is_(True),
            )
            .order_by(InstagramAccountCredential.instagram_user_id)
        ).all()
        verified_permissions = db.scalars(
            select(InstagramBusinessConnectionPermission.permission)
            .where(
                InstagramBusinessConnectionPermission.internal_user_id
                == internal_user_id,
                InstagramBusinessConnectionPermission.business_connection_id
                == connection.id,
                InstagramBusinessConnectionPermission.verified_granted_at.is_not(
                    None
                ),
            )
            .order_by(InstagramBusinessConnectionPermission.permission)
        ).all()
        db.commit()
    except InstagramBusinessConnectionConcurrencyError:
        db.rollback()
        return _instagram_connection_response(
            {"detail": "Instagram connection changed during reconnection. Retry."},
            409,
            clear_state_cookie=True,
        )
    except InstagramBusinessConnectionConflict:
        db.rollback()
        return _instagram_connection_response(
            {"detail": "An Instagram account is already connected elsewhere."},
            409,
            clear_state_cookie=True,
        )
    except InstagramBusinessCredentialError:
        db.rollback()
        return _instagram_connection_response(
            {"detail": "Instagram business credentials could not be stored."},
            503,
            clear_state_cookie=True,
        )
    except InstagramCredentialError:
        db.rollback()
        return _instagram_connection_response(
            {"detail": "Instagram business credentials could not be stored."},
            503,
            clear_state_cookie=True,
        )
    except ValueError:
        db.rollback()
        return _instagram_connection_response(
            {"detail": "Instagram business credentials could not be stored."},
            502,
            clear_state_cookie=True,
        )
    except SQLAlchemyError:
        db.rollback()
        return _instagram_connection_response(
            {"detail": "Instagram business credentials could not be stored."},
            503,
            clear_state_cookie=True,
        )

    account_responses = [
        InstagramAccountConnectionResponse(
            account_id=credential.instagram_user_id,
            username=credential.instagram_username,
            account_type=credential.account_type,
            granted_permissions=list(verified_permissions),
            token_expires_at=connection.token_expires_at,
            business_connection_id=connection.id,
            token_expiry_kind=connection.token_expiry_kind,
        ).model_dump(mode="json")
        for credential in active_credentials
    ]
    return _instagram_connection_response(
        {
            "connected": True,
            "business_connection_id": connection.id,
            "client_business_id": connection.client_business_id,
            "accounts": account_responses,
        },
        clear_state_cookie=True,
    )


@app.get(
    "/integrations/instagram/connections",
    response_model=InstagramConnectionsResponse,
    dependencies=[Depends(user_limit("oauth"))],
)
def get_instagram_connections(
    db: Session = Depends(get_db),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    internal_user_id = _require_internal_user_id(current_user)
    now = datetime.now(timezone.utc)
    try:
        rows = db.execute(
            select(
                InstagramAccountCredential,
                InstagramBusinessConnection,
            )
            .outerjoin(
                InstagramBusinessConnection,
                and_(
                    InstagramBusinessConnection.id
                    == InstagramAccountCredential.business_connection_id,
                    InstagramBusinessConnection.internal_user_id
                    == InstagramAccountCredential.internal_user_id,
                ),
            )
            .where(
                InstagramAccountCredential.internal_user_id == internal_user_id,
                InstagramAccountCredential.is_active.is_(True),
                or_(
                    InstagramAccountCredential.business_connection_id.is_(None),
                    and_(
                        InstagramBusinessConnection.connection_status == "active",
                        InstagramBusinessConnection.encrypted_system_user_token.is_not(
                            None
                        ),
                        or_(
                            InstagramBusinessConnection.token_expiry_kind == "never",
                            and_(
                                InstagramBusinessConnection.token_expiry_kind
                                == "finite",
                                InstagramBusinessConnection.token_expires_at > now,
                            ),
                        ),
                    ),
                ),
            )
            .order_by(
                InstagramAccountCredential.instagram_username,
                InstagramAccountCredential.instagram_user_id,
            )
        ).all()
        connection_ids = {
            business_connection.id
            for _, business_connection in rows
            if business_connection is not None
        }
        permissions_by_connection: dict[str, list[str]] = {}
        if connection_ids:
            permission_rows = db.execute(
                select(
                    InstagramBusinessConnectionPermission.business_connection_id,
                    InstagramBusinessConnectionPermission.permission,
                )
                .where(
                    InstagramBusinessConnectionPermission.internal_user_id
                    == internal_user_id,
                    InstagramBusinessConnectionPermission.business_connection_id.in_(
                        connection_ids
                    ),
                    InstagramBusinessConnectionPermission.verified_granted_at.is_not(
                        None
                    ),
                )
                .order_by(InstagramBusinessConnectionPermission.permission)
            ).all()
            for connection_id, permission in permission_rows:
                permissions_by_connection.setdefault(connection_id, []).append(
                    permission
                )
    except SQLAlchemyError:
        db.rollback()
        raise HTTPException(
            status_code=503,
            detail="Instagram connections could not be loaded.",
        ) from None
    response_model = InstagramConnectionsResponse(
        connections=[
            InstagramAccountConnectionResponse(
                account_id=credential.instagram_user_id,
                username=credential.instagram_username,
                account_type=credential.account_type,
                granted_permissions=(
                    permissions_by_connection.get(business_connection.id, [])
                    if business_connection is not None
                    else credential.granted_permissions
                ),
                token_expires_at=(
                    business_connection.token_expires_at
                    if business_connection is not None
                    else credential.token_expires_at
                ),
                business_connection_id=(
                    business_connection.id
                    if business_connection is not None
                    else None
                ),
                token_expiry_kind=(
                    business_connection.token_expiry_kind
                    if business_connection is not None
                    else None
                ),
            )
            for credential, business_connection in rows
        ]
    )
    return _instagram_connection_response(
        response_model.model_dump(mode="json")
    )


@app.delete("/integrations/instagram/connections/{account_id}", dependencies=[Depends(user_limit("oauth"))])
def disconnect_instagram_account(
    account_id: str,
    db: Session = Depends(get_db),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    internal_user_id = _require_internal_user_id(current_user)
    try:
        credential = db.scalar(
            select(InstagramAccountCredential).where(
                InstagramAccountCredential.internal_user_id == internal_user_id,
                InstagramAccountCredential.instagram_user_id == account_id,
            )
        )
    except SQLAlchemyError:
        db.rollback()
        raise HTTPException(
            status_code=503,
            detail="Instagram connection could not be disconnected.",
        ) from None
    if credential is None:
        raise HTTPException(
            status_code=404,
            detail="Instagram connection not found.",
        )
    try:
        if credential.business_connection_id is not None:
            disconnected = disconnect_instagram_business_account(
                db,
                internal_user_id,
                account_id,
            )
        else:
            disconnected = disconnect_instagram_account_credential(
                db,
                internal_user_id,
                account_id,
            )
    except SQLAlchemyError:
        db.rollback()
        raise HTTPException(
            status_code=503,
            detail="Instagram connection could not be disconnected.",
        ) from None
    except ValueError:
        raise HTTPException(
            status_code=404,
            detail="Instagram connection not found.",
        ) from None
    if not disconnected:
        raise HTTPException(
            status_code=404,
            detail="Instagram connection not found.",
        )
    _commit_or_raise(
        db,
        "Instagram connection could not be disconnected.",
    )
    return _instagram_connection_response({"disconnected": True})


@app.delete(
    "/integrations/instagram/business-connections/{business_connection_id}",
    dependencies=[Depends(user_limit("oauth"))],
)
def disconnect_instagram_business(
    business_connection_id: str,
    db: Session = Depends(get_db),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    internal_user_id = _require_internal_user_id(current_user)
    try:
        disconnected = disconnect_instagram_business_connection(
            db,
            internal_user_id,
            business_connection_id,
        )
    except SQLAlchemyError:
        db.rollback()
        raise HTTPException(
            status_code=503,
            detail="Instagram business connection could not be disconnected.",
        ) from None
    except ValueError:
        raise HTTPException(
            status_code=404,
            detail="Instagram business connection not found.",
        ) from None
    if not disconnected:
        raise HTTPException(
            status_code=404,
            detail="Instagram business connection not found.",
        )
    _commit_or_raise(
        db,
        "Instagram business connection could not be disconnected.",
    )
    return _instagram_connection_response({"disconnected": True})


def _prepare_post(post: PostCreate, db: Session, current_user: AuthenticatedUser) -> Post:
    if post.media_type == "text":
        if post.platform != "facebook" or post.content_intent != "feed" or not post.caption.strip():
            raise HTTPException(422, "Facebook text-only posts require a non-empty Facebook feed caption.")
        internal_user_id = _require_internal_user_id(current_user)
        if post.facebook_page_id is None:
            raise HTTPException(422, "Facebook posts require a facebook_page_id.")
        validate_facebook_page_target(db, internal_user_id, post.facebook_page_id)
        now = datetime.now(timezone.utc)
        return Post(caption=post.caption, media_type="text", content_intent="feed",
                    platform="facebook", status="pending", user_id=current_user.user_id,
                    owner_user_id=internal_user_id, facebook_page_id=post.facebook_page_id,
                    user_name=current_user.user_name, created_at=now, facebook_status="pending")
    provided_media_url = post.media_url or post.image_url
    if not provided_media_url and post.media_asset_id is None:
        raise HTTPException(status_code=422, detail="A media URL is required.")
    internal_user_id = _require_internal_user_id(current_user)

    media_asset = None
    if post.media_asset_id is not None:
        media_asset = (
            db.query(MediaAsset)
            .filter(MediaAsset.id == str(post.media_asset_id))
            .first()
        )
        if media_asset is None or media_asset.owner_user_id != internal_user_id:
            raise HTTPException(status_code=404, detail="Media asset not found.")
        compatible_asset_types = {post.media_type}
        if post.media_type == "reel":
            compatible_asset_types.add("video")
        if media_asset.media_type not in compatible_asset_types:
            raise HTTPException(
                status_code=422,
                detail="The media type does not match the selected media asset.",
            )
        if post.platform == "facebook" and post.media_type == "reel":
            from reel_compatibility import validate_reel_asset
            validate_reel_asset(media_asset, internal_user_id)
        try:
            media_url = public_media_url(media_asset.storage_key)
        except MediaStorageConfigurationError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from None
        except MediaUploadError:
            raise HTTPException(
                status_code=503,
                detail="The media asset has an invalid storage key.",
            ) from None
        if provided_media_url is not None and provided_media_url != media_url:
            raise HTTPException(
                status_code=422,
                detail="The media URL does not match the selected media asset.",
            )
    else:
        media_url = provided_media_url
        if media_url is None:
            raise HTTPException(status_code=422, detail="A media URL is required.")
        if is_managed_media_url(media_url):
            raise HTTPException(
                status_code=422,
                detail="Managed media must be selected by media_asset_id.",
            )

    if post.platform == "facebook" and post.facebook_page_id is None:
        raise HTTPException(
            status_code=422,
            detail="Facebook posts require a facebook_page_id.",
        )
    facebook_credential = None
    if post.facebook_page_id is not None:
        facebook_credential = validate_facebook_page_target(
            db,
            internal_user_id,
            post.facebook_page_id,
        )
    if post.instagram_account_id is not None:
        validate_instagram_account_target(db, internal_user_id, post.instagram_account_id)

    if post.content_intent == "story":
        if media_asset is None:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "story_media_asset_required",
                    "message": "Stories must use a validated managed media asset.",
                },
            )
        validate_story_asset(db, internal_user_id, media_asset.id, post.media_type)
        if post.facebook_page_id is not None:
            validate_story_facebook_target(facebook_credential)
        if post.instagram_account_id is not None:
            validate_story_instagram_target(db, internal_user_id, post.instagram_account_id)

    try:
        if post.media_type == "image":
            if post.platform == "instagram":
                validate_public_image_url(media_url)
            else:
                validate_facebook_image_url(media_url)
        elif post.platform == "instagram":
            validate_public_video_url(media_url)
        else:
            validate_facebook_video_url(media_url)
    except (InstagramInputError, FacebookInputError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None

    now = datetime.now(timezone.utc)
    return Post(
        caption=post.caption,
        image_url=media_url if media_url and len(media_url) <= 500 else None,
        media_url=media_url,
        media_type=post.media_type,
        content_intent=post.content_intent,
        platform=post.platform,
        status="pending",
        user_id=current_user.user_id,
        owner_user_id=internal_user_id,
        facebook_page_id=post.facebook_page_id,
        instagram_account_id=post.instagram_account_id,
        media_asset_id=str(media_asset.id) if media_asset is not None else None,
        user_name=current_user.user_name,
        created_at=now,
        instagram_status="pending" if post.platform == "instagram" else None,
        facebook_status="pending",
    )


@app.post("/posts/create", dependencies=[Depends(user_limit("publishing")), Depends(user_limit("media_inspection"))])
def create_post(
    post: PostCreate,
    db: Session = Depends(get_db),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    new_post = _prepare_post(post, db, current_user)
    db.add(new_post)
    _commit_or_raise(db, "The post could not be saved.")
    try:
        db.refresh(new_post)
    except SQLAlchemyError:
        raise HTTPException(
            status_code=503,
            detail="The post was saved but could not be reloaded.",
        ) from None

    return {
        "message": "Post Created Successfully",
        **_post_response(new_post),
    }


@contextmanager
def _publishing_request(db, user):
    try:
        yield _require_internal_user_id(user)
    except HTTPException:
        db.rollback()
        raise
    except SQLAlchemyError as exc:
        import logging
        logging.getLogger(__name__).exception("publishing storage failure type=%s", type(exc).__name__)
        db.rollback()
        raise HTTPException(503, "Publishing storage unavailable. Check history before retrying.") from None


@app.get("/instagram/auto-sync/settings", response_model=AutoSyncSettingsResponse)
def instagram_sync_settings(db: Session = Depends(get_db),
                            current_user: AuthenticatedUser = Depends(get_current_user)):
    with _publishing_request(db, current_user) as owner:
        return auto_sync.settings(db, owner)


@app.put("/instagram/auto-sync/settings", response_model=AutoSyncSettingsResponse,
         dependencies=[Depends(user_limit("publishing"))])
def configure_instagram_sync(request: AutoSyncSettingsRequest, db: Session = Depends(get_db),
                             current_user: AuthenticatedUser = Depends(get_current_user)):
    with _publishing_request(db, current_user) as owner:
        return auto_sync.configure(db, owner, request)


@app.post("/instagram/auto-sync/enable", response_model=AutoSyncSettingsResponse,
          dependencies=[Depends(user_limit("publishing"))])
def enable_instagram_sync(request: AutoSyncEnableRequest, db: Session = Depends(get_db),
                          current_user: AuthenticatedUser = Depends(get_current_user)):
    with _publishing_request(db, current_user) as owner:
        return auto_sync.set_enabled(db, owner, True, native_sharing_disabled=request.native_sharing_disabled)


@app.post("/instagram/auto-sync/disable", response_model=AutoSyncSettingsResponse,
          dependencies=[Depends(user_limit("publishing"))])
def disable_instagram_sync(db: Session = Depends(get_db),
                           current_user: AuthenticatedUser = Depends(get_current_user)):
    with _publishing_request(db, current_user) as owner:
        return auto_sync.set_enabled(db, owner, False)


@app.get("/instagram/auto-sync/history", response_model=AutoSyncHistory)
def instagram_sync_history(page: int = Query(1, ge=1, le=2147483647),
                           page_size: int = Query(20, ge=1, le=100),
                           db: Session = Depends(get_db),
                           current_user: AuthenticatedUser = Depends(get_current_user)):
    with _publishing_request(db, current_user) as owner:
        return auto_sync.history(db, owner, page, page_size)


@app.post("/publishing/create", dependencies=[Depends(user_limit("publishing")),
                                                 Depends(user_limit("media_inspection"))])
def create_publishing_group(
    request: PublishingRequest,
    idempotency_key: str = Header(..., min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$"),
    db: Session = Depends(get_db),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    with _publishing_request(db, current_user):
        return publishing.create(db, current_user, request, idempotency_key, _prepare_post)

@app.post("/operator/instagram/story-eligibility", tags=["operator"])
def confirm_instagram_story_eligibility(
    request: InstagramStoryEligibilityConfirmation,
    db: Session = Depends(get_db),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    operator_id = _require_internal_user_id(current_user)
    if not is_authorized_operator(operator_id):
        raise HTTPException(403, "An authorized Story eligibility operator is required.")
    candidates = db.scalars(select(InstagramAccountCredential).where(
        InstagramAccountCredential.instagram_user_id == request.account_id,
        InstagramAccountCredential.is_active.is_(True))).all()
    if len(candidates) != 1:
        raise HTTPException(404, "Exactly one active connected Instagram account must match the requested account ID.")
    result = confirm_business_account(db, operator_id, candidates[0].internal_user_id, request.account_id, request.evidence)
    _commit_or_raise(db, "Instagram Story eligibility confirmation could not be saved.")
    return result


@app.get("/publishing/history")
def publishing_history(
    page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100),
    content_intent: Literal["feed", "story"] | None = Query(None),
    db: Session = Depends(get_db), current_user: AuthenticatedUser = Depends(get_current_user),
):
    with _publishing_request(db, current_user) as owner:
        return publishing.history(db, owner, page, page_size, content_intent)


@app.get("/publishing/{id}")
def publishing_detail(id: UUID, db: Session = Depends(get_db),
                      current_user: AuthenticatedUser = Depends(get_current_user)):
    with _publishing_request(db, current_user) as owner:
        return publishing.detail(db, owner, str(id))


@app.put("/publishing/{id}", dependencies=[Depends(user_limit("publishing"))])
def edit_publishing_group(id: UUID, request: PublishingRequest, db: Session = Depends(get_db),
                          current_user: AuthenticatedUser = Depends(get_current_user)):
    with _publishing_request(db, current_user):
        return publishing.edit(db, current_user, str(id), request, _prepare_post)


@app.patch("/publishing/{id}/reschedule", dependencies=[Depends(user_limit("publishing"))])
def reschedule_publishing_group(id: UUID, request: PublishingSchedule, db: Session = Depends(get_db),
                                current_user: AuthenticatedUser = Depends(get_current_user)):
    with _publishing_request(db, current_user) as owner:
        return publishing.reschedule(db, owner, str(id), request)


@app.post("/publishing/{id}/retry", dependencies=[Depends(user_limit("publishing"))])
def retry_publishing_destination(id: UUID, request: PublishingRetry, db: Session = Depends(get_db),
                                 current_user: AuthenticatedUser = Depends(get_current_user)):
    with _publishing_request(db, current_user) as owner:
        return publishing.retry(db, owner, str(id), str(request.destination_id))


@app.post("/publishing/{id}/cancel", dependencies=[Depends(user_limit("publishing"))])
def cancel_publishing_group(id: UUID, db: Session = Depends(get_db),
                            current_user: AuthenticatedUser = Depends(get_current_user)):
    with _publishing_request(db, current_user) as owner:
        return publishing.cancel(db, owner, str(id))


@app.put("/posts/{post_id}/facebook-target", dependencies=[Depends(user_limit("publishing"))])
def assign_facebook_page_target(
    post_id: int,
    target: FacebookPageTargetUpdate,
    db: Session = Depends(get_db),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    internal_user_id = _require_internal_user_id(current_user)
    post = db.get(Post, post_id)
    if post is None:
        raise HTTPException(status_code=404, detail="Post not found.")
    _require_manual_post(db, post, current_user)

    if (post.platform or "").casefold() not in {"facebook", "instagram"}:
        raise HTTPException(
            status_code=409,
            detail="This post cannot be assigned a Facebook Page.",
        )
    if post.facebook_page_id is not None:
        raise HTTPException(
            status_code=409,
            detail="A Facebook Page target is already assigned.",
        )
    if (
        post.facebook_publish_started_at is not None
        or post.facebook_post_id is not None
        or post.status in {"publishing", "reconciliation_required"}
        or post.facebook_status in {"publishing", "reconciliation_required"}
    ):
        raise HTTPException(
            status_code=409,
            detail="The Facebook target cannot be changed after publishing has started.",
        )

    validate_facebook_page_target(
        db,
        internal_user_id,
        target.facebook_page_id,
    )
    assignment = (
        update(Post)
        .where(
            Post.id == post_id,
            Post.owner_user_id == internal_user_id,
            Post.platform.in_(("facebook", "instagram")),
            Post.facebook_page_id.is_(None),
            Post.facebook_publish_started_at.is_(None),
            Post.facebook_post_id.is_(None),
            or_(
                Post.status.is_(None),
                Post.status.notin_(("publishing", "reconciliation_required")),
            ),
            or_(
                Post.facebook_status.is_(None),
                Post.facebook_status.notin_(("publishing", "reconciliation_required")),
            ),
        )
        .values(facebook_page_id=target.facebook_page_id)
    )
    try:
        assigned = db.execute(assignment).rowcount
    except SQLAlchemyError:
        try:
            db.rollback()
        except SQLAlchemyError:
            raise HTTPException(
                status_code=503,
                detail="Facebook Page target assignment failed; inspect post state.",
            ) from None
        raise HTTPException(
            status_code=503,
            detail="Facebook Page target could not be assigned.",
        ) from None
    if assigned != 1:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="The post is no longer eligible for Facebook target assignment.",
        )

    _commit_or_raise(db, "Facebook Page target could not be assigned.")
    try:
        db.refresh(post)
    except SQLAlchemyError:
        raise HTTPException(
            status_code=503,
            detail="The target was saved but the post could not be reloaded.",
        ) from None
    return {
        "message": "Facebook Page target assigned.",
        **_post_response(post),
    }


@app.post("/media/upload", dependencies=[Depends(user_limit("upload"))])
def upload_media(
    file: UploadFile = File(...),
    media_type: str | None = Form(default=None),
    db: Session = Depends(get_db),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    internal_user_id = _require_internal_user_id(current_user)
    saved_media = None
    try:
        lock_media_owner(db, internal_user_id)
        saved_media = save_uploaded_media(file, media_type)
        enforce_media_storage_quota(db, internal_user_id, int(saved_media["size_bytes"]))
    except HTTPException:
        try:
            db.rollback()
        except SQLAlchemyError:
            pass
        if saved_media is not None:
            try:
                delete_uploaded_media(str(saved_media["filename"]))
            except MediaUploadError:
                raise HTTPException(503, "The quota-rejected upload could not be removed.") from None
        raise
    except SQLAlchemyError:
        try:
            db.rollback()
        except SQLAlchemyError:
            pass
        if saved_media is not None:
            try:
                delete_uploaded_media(str(saved_media["filename"]))
            except MediaUploadError:
                raise HTTPException(503, "Media metadata failed and the upload could not be removed.") from None
        raise HTTPException(503, "Media quota could not be verified.") from None
    except MediaStorageConfigurationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    except MediaUploadError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None

    asset = MediaAsset(
        id=str(uuid4()),
        owner_user_id=internal_user_id,
        storage_key=str(saved_media["filename"]),
        media_type=str(saved_media["media_type"]),
        mime_type=str(saved_media["mime_type"]),
        file_size=int(saved_media["size_bytes"]),
        sha256_hex=str(saved_media["sha256_hex"]),
    )
    try:
        db.add(asset)
        db.commit()
    except SQLAlchemyError:
        try:
            db.rollback()
        except SQLAlchemyError:
            logger.exception("Could not roll back a failed media asset transaction.")
        try:
            delete_uploaded_media(str(saved_media["filename"]))
        except MediaUploadError:
            logger.exception("Could not remove media after asset persistence failed.")
            raise HTTPException(
                status_code=503,
                detail="Media metadata could not be saved and uploaded-file cleanup failed.",
            ) from None
        raise HTTPException(
            status_code=503,
            detail="Media metadata could not be saved; the uploaded file was removed.",
        ) from None

    try:
        db.refresh(asset)
    except SQLAlchemyError:
        raise HTTPException(
            status_code=503,
            detail="Media metadata was saved but could not be reloaded.",
        ) from None

    return {
        "success": True,
        **saved_media,
        "media_url": (
            _video_asset_preview_url(str(asset.id))
            if asset.media_type in {"video", "reel"}
            else saved_media["media_url"]
        ),
        "media_asset_id": str(asset.id),
        "created_at": _utc_isoformat(asset.created_at),
    }


@app.get("/media/assets")
def list_media_assets(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    origin: Literal["all", "own", "ai"] = Query(
        "all",
        description="Media origin filter. 'all' and 'own' return the user's library; 'ai' returns AI-generated assets.",
    ),
    db: Session = Depends(get_db),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    internal_user_id = _require_internal_user_id(current_user)
    query = db.query(MediaAsset).filter(
        MediaAsset.owner_user_id == internal_user_id
    )
    if origin == "ai":
        query = query.filter(
            MediaAsset.id.in_(
                db.query(AIGenerationMedia.media_asset_id).filter(
                    AIGenerationMedia.owner_user_id == internal_user_id
                )
            )
        )
    total = query.count()
    assets = (
        query.order_by(MediaAsset.created_at.desc(), MediaAsset.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    ai_asset_ids = set()
    if assets:
        ai_asset_ids = {
            asset_id
            for (asset_id,) in db.query(AIGenerationMedia.media_asset_id).filter(
                AIGenerationMedia.owner_user_id == internal_user_id,
                AIGenerationMedia.media_asset_id.in_([asset.id for asset in assets]),
            ).all()
        }
    items = []
    for asset in assets:
        item = _media_asset_response(asset)
        item["origin"] = "ai" if asset.id in ai_asset_ids else "own"
        items.append(item)
    return {
        "items": items,
        "page": page,
        "page_size": page_size,
        "total": total,
    }


@app.get("/media/assets/{media_asset_id}")
def get_media_asset(
    media_asset_id: UUID,
    db: Session = Depends(get_db),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    internal_user_id = _require_internal_user_id(current_user)
    asset = db.query(MediaAsset).filter(
        MediaAsset.id == str(media_asset_id),
        MediaAsset.owner_user_id == internal_user_id,
    ).first()
    if asset is None:
        raise HTTPException(status_code=404, detail="Media asset not found.")
    return _media_asset_response(asset)


def _parse_single_byte_range(range_header: str, file_size: int) -> tuple[int, int]:
    if not range_header.casefold().startswith("bytes=") or "," in range_header:
        raise ValueError("Unsupported byte range.")
    value = range_header[6:].strip()
    if "-" not in value:
        raise ValueError("Invalid byte range.")
    start_text, end_text = value.split("-", 1)
    if not start_text:
        if not end_text.isdigit():
            raise ValueError("Invalid suffix byte range.")
        suffix_length = int(end_text)
        if suffix_length < 1 or file_size < 1:
            raise ValueError("Invalid suffix byte range.")
        return max(0, file_size - suffix_length), file_size - 1
    if not start_text.isdigit() or (end_text and not end_text.isdigit()):
        raise ValueError("Invalid byte range.")
    start = int(start_text)
    end = int(end_text) if end_text else file_size - 1
    if start >= file_size or end < start:
        raise ValueError("Unsatisfiable byte range.")
    return start, min(end, file_size - 1)


def _iter_video_file_range(
    snapshot: VerifiedVideoSnapshot,
    start: int,
    content_length: int,
):
    try:
        snapshot.stream.seek(start)
        remaining = content_length
        while remaining:
            chunk = snapshot.stream.read(min(64 * 1024, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk
    finally:
        snapshot.close()


class _ClosingStreamingResponse(StreamingResponse):
    def __init__(self, content, *, close_callback, **kwargs):
        self._close_callback = close_callback
        self._close_lock = threading.Lock()
        self._closed = False
        super().__init__(content, **kwargs)

    def _close_content(self):
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
        self._close_callback()

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._close_content()


def _iter_public_image(media_file):
    while True:
        chunk = media_file.read(64 * 1024)
        if not chunk:
            break
        yield chunk


def _verified_video_http_response(
    asset: MediaAsset,
    request: Request,
) -> Response:
    try:
        with media_inspection_slot():
            snapshot = open_verified_video_snapshot(asset)
    except VideoSnapshotCapacityError:
        raise HTTPException(
            status_code=429,
            detail="Video delivery is temporarily busy.",
            headers={"Retry-After": "1"},
        ) from None
    except FacebookVideoDeliveryConfigurationError:
        raise HTTPException(
            status_code=503,
            detail="Video media delivery is not available.",
        ) from None
    except FacebookVideoDeliveryFileError:
        raise HTTPException(
            status_code=404,
            detail="Video media is unavailable.",
        ) from None

    handed_off = False
    try:
        file_size = asset.file_size
        entity_tag = '"{}"'.format(asset.sha256_hex)
        range_header = request.headers.get("range")
        if (
            range_header
            and request.headers.get("if-range")
            and request.headers["if-range"] != entity_tag
        ):
            range_header = None

        status_code = 200
        start = 0
        end = file_size - 1
        if range_header:
            try:
                start, end = _parse_single_byte_range(range_header, file_size)
                status_code = 206
            except ValueError:
                return Response(
                    status_code=416,
                    headers={
                        "Accept-Ranges": "bytes",
                        "Content-Range": "bytes */{}".format(file_size),
                        "Content-Length": "0",
                        "Cache-Control": "private, no-store",
                        "Referrer-Policy": "no-referrer",
                    },
                )

        content_length = end - start + 1
        headers = {
            "Accept-Ranges": "bytes",
            "Content-Length": str(content_length),
            "ETag": entity_tag,
            "Cache-Control": "private, no-store",
            "Content-Disposition": 'inline; filename="video.mp4"',
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
        }
        if status_code == 206:
            headers["Content-Range"] = "bytes {}-{}/{}".format(
                start,
                end,
                file_size,
            )

        if request.method == "HEAD":
            return Response(
                status_code=status_code,
                media_type="video/mp4",
                headers=headers,
            )

        response = _ClosingStreamingResponse(
            _iter_video_file_range(snapshot, start, content_length),
            status_code=status_code,
            media_type="video/mp4",
            headers=headers,
            close_callback=snapshot.close,
        )
        handed_off = True
        return response
    finally:
        if not handed_off:
            snapshot.close()


@app.api_route(
    "/media/assets/{media_asset_id}/content",
    methods=["HEAD"],
)
@app.api_route(
    "/media/assets/{media_asset_id}/content",
    methods=["GET"],
)
def preview_owned_video_asset(
    media_asset_id: UUID,
    request: Request,
    db: Session = Depends(get_db),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    internal_user_id = _require_internal_user_id(current_user)
    try:
        asset = db.scalar(
            select(MediaAsset).where(
                MediaAsset.id == str(media_asset_id),
                MediaAsset.owner_user_id == internal_user_id,
                MediaAsset.media_type.in_(("video", "reel")),
                MediaAsset.mime_type == "video/mp4",
            )
        )
    except SQLAlchemyError:
        try:
            db.rollback()
        except SQLAlchemyError:
            raise HTTPException(
                status_code=503,
                detail="Video media could not be loaded or rolled back.",
            ) from None
        raise HTTPException(
            status_code=503,
            detail="Video media could not be loaded.",
        ) from None
    if asset is None:
        raise HTTPException(status_code=404, detail="Video media not found.")
    return _verified_video_http_response(asset, request)


@app.api_route(
    FACEBOOK_VIDEO_DELIVERY_PATH,
    methods=["GET", "HEAD"],
    include_in_schema=False,
)
def deliver_facebook_video_capability(
    request: Request,
    db: Session = Depends(get_db),
):
    capability = getattr(request.state, "facebook_video_capability", None)
    if not capability:
        raise HTTPException(status_code=404, detail="Video media not found.")
    try:
        asset = resolve_facebook_video_delivery_asset(db, capability)
    except InvalidFacebookVideoCapability:
        raise HTTPException(status_code=404, detail="Video media not found.") from None
    except FacebookVideoDeliveryConfigurationError:
        raise HTTPException(
            status_code=503,
            detail="Video media delivery is not configured.",
        ) from None
    except SQLAlchemyError:
        try:
            db.rollback()
        except SQLAlchemyError:
            raise HTTPException(
                status_code=503,
                detail="Video media could not be validated or rolled back.",
            ) from None
        raise HTTPException(
            status_code=503,
            detail="Video media could not be validated.",
        ) from None
    return _verified_video_http_response(asset, request)


def _list_user_posts(
    db: Session,
    internal_user_id: str,
    page: int,
    page_size: int,
) -> dict[str, object]:
    query = db.query(Post).filter(Post.owner_user_id == internal_user_id)
    total = query.count()
    posts = (
        query.order_by(Post.created_at.desc().nullslast(), Post.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    reel_ids = {post.id for post in posts if post.platform == "facebook" and post.media_type == "reel"}
    reel_map = {job.post_id: job.remote_reel_id for job in db.scalars(select(FacebookReelJob).where(
        FacebookReelJob.owner_user_id == internal_user_id,
        FacebookReelJob.post_id.in_(reel_ids),
    ))} if reel_ids else {}
    return {
        "items": [_post_response(post, reel_map.get(post.id)) for post in posts],
        "page": page,
        "page_size": page_size,
        "total": total,
    }


@app.get("/posts")
@app.get("/posts/history")
def get_post_history(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    db: Session = Depends(get_db),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    return _list_user_posts(
        db,
        _require_internal_user_id(current_user),
        page,
        page_size,
    )


@app.get("/posts/user/{user_id}")
def get_posts_by_user(
    user_id: str,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    db: Session = Depends(get_db),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    if user_id != current_user.user_id:
        raise HTTPException(status_code=404, detail="User posts not found.")
    return _list_user_posts(
        db,
        _require_internal_user_id(current_user),
        page,
        page_size,
    )


@app.get("/posts/{post_id}")
def get_post_by_id(
    post_id: int,
    db: Session = Depends(get_db),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    post = db.get(Post, post_id)
    if post is None:
        raise HTTPException(status_code=404, detail="Post not found.")
    _require_post_owner(post, current_user)
    reel_id = db.scalar(select(FacebookReelJob.remote_reel_id).where(
        FacebookReelJob.post_id == post.id,
        FacebookReelJob.owner_user_id == current_user.internal_user_id,
    ))
    return _post_response(post, reel_id)


@app.api_route(ig_video.DELIVERY_PATH, methods=["GET", "HEAD"], include_in_schema=False)
def deliver_instagram_video(request: Request, db: Session = Depends(get_db)):
    caps = request.query_params.getlist("cap")
    try:
        asset = ig_video.delivery_asset(db, caps[0] if len(caps) == 1 else None)
    except ig_video.VideoError:
        raise HTTPException(status_code=404, detail="Video media not found.") from None
    except SQLAlchemyError:
        raise HTTPException(status_code=503, detail="Video delivery unavailable.") from None
    return _verified_video_http_response(asset, request)


@app.post("/posts/{post_id}/publish/instagram/video", status_code=202,
          dependencies=[Depends(user_limit("publishing")), Depends(user_limit("media_inspection"))])
def queue_instagram_video(
    post_id: int,
    x_instagram_publish_key: str = Header(...),
    db: Session = Depends(get_db),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    owner = _require_internal_user_id(current_user)
    try:
        expected = get_instagram_publish_api_key()
        if not hmac.compare_digest(expected.encode(), x_instagram_publish_key.encode()):
            raise HTTPException(status_code=401, detail="Valid Instagram publishing authorization is required.")
        get_instagram_graph_api_version()
        job = ig_video.enqueue(db, owner, post_id)
        result = ig_video.status(job, db.get(Post, post_id))
        db.commit()
        return result
    except InstagramConfigurationError:
        raise HTTPException(status_code=503, detail="Instagram publishing is not configured.") from None
    except ig_video.VideoError as exc:
        db.rollback()
        raise HTTPException(status_code=404 if str(exc) == "post_not_found" else 409, detail=str(exc)) from None
    except SQLAlchemyError:
        db.rollback()
        raise HTTPException(status_code=503, detail="Check Instagram video status before retrying.") from None


@app.get("/posts/{post_id}/publish/instagram/video")
def instagram_video_status(
    post_id: int, db: Session = Depends(get_db),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    owner = _require_internal_user_id(current_user)
    job = db.scalar(select(ig_video.Job).filter_by(post_id=post_id, owner_user_id=owner))
    try:
        return ig_video.status(job, db.get(Post, post_id) if job else None)
    except ig_video.VideoError:
        raise HTTPException(status_code=404, detail="Instagram video job not found.") from None


@app.post("/posts/{post_id}/publish/instagram",
          dependencies=[Depends(user_limit("publishing")), Depends(user_limit("media_inspection"))])
def publish_instagram_post(
    post_id: int,
    db: Session = Depends(get_db),
    x_instagram_publish_key: str = Header(
        ...,
        description="Separate publishing key configured in the project .env file.",
    ),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    try:
        expected_key = get_instagram_publish_api_key()
    except InstagramConfigurationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    if not hmac.compare_digest(
        expected_key.encode("utf-8"),
        x_instagram_publish_key.encode("utf-8"),
    ):
        raise HTTPException(
            status_code=401,
            detail="Valid Instagram publishing authorization is required.",
        )

    post = db.get(Post, post_id)
    if post is None:
        raise HTTPException(status_code=404, detail="Post not found.")
    _require_manual_post(db, post, current_user)
    return _publish_instagram_photo(db, post, _require_internal_user_id(current_user))


def _publish_instagram_photo(db: Session, post: Post, internal_user_id: str):
    if not internal_user_id or post.owner_user_id != internal_user_id:
        raise HTTPException(404, "Post not found.")
    post_id = post.id
    if (post.platform or "").casefold() != "instagram":
        raise HTTPException(
            status_code=409,
            detail="This post is not configured for Instagram.",
        )
    if post.media_type in ("video", "reel"):
        raise HTTPException(
            status_code=501,
            detail="Use POST /posts/{post_id}/publish/instagram/video for Instagram videos and Reels.",
        )
    _require_image_publishing_supported(post)
    account_id = post.instagram_account_id
    if not account_id:
        raise HTTPException(status_code=409, detail="No Instagram account selected for this post.")
    resume_container = (
        post.status == "failed"
        and post.instagram_status in (None, "failed")
        and bool(post.instagram_container_id)
        and post.instagram_media_id is None
        and post.instagram_publish_started_at is None
        and post.facebook_post_id is None
        and post.facebook_publish_started_at is None
    )
    if not resume_container and (
        post.status != "pending"
        or post.instagram_status not in (None, "pending")
        or post.instagram_container_id is not None
        or post.instagram_media_id is not None
        or post.instagram_publish_started_at is not None
    ):
        raise HTTPException(
            status_code=409,
            detail="This post is not pending or has already been submitted.",
        )

    try:
        access_token, instagram_user_id = _get_instagram_credentials_for_owner(
            db, internal_user_id, account_id,
        )
        binding = instagram_publishing_binding(db, internal_user_id, account_id)
        if not binding or instagram_user_id != account_id:
            raise InstagramConfigurationError("Instagram publishing credentials are unavailable.")
        graph_api_version = get_instagram_graph_api_version()
        media_url = _required_media_url(post)
        validate_public_image_url(media_url)
    except InstagramConfigurationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    except InstagramInputError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None

    container_id = post.instagram_container_id
    caption = post.caption or ""
    container_claim = (
        Post.instagram_container_id == post.instagram_container_id
        if resume_container
        else Post.instagram_container_id.is_(None)
    )
    target_scope = (
        Post.id == post_id,
        Post.platform == post.platform,
        Post.owner_user_id == internal_user_id,
        Post.instagram_account_id == account_id,
        Post.media_type == "image",
    )
    publish_scope = (
        *target_scope,
        Post.instagram_media_id.is_(None),
        Post.instagram_publish_started_at.is_(None),
    )
    claim = (
        update(Post)
        .where(
            *publish_scope,
            Post.status == post.status,
            Post.instagram_status == post.instagram_status,
            container_claim,
        )
        .values(status="publishing", instagram_status="publishing")
    )
    if resume_container:
        claim = claim.where(
            Post.facebook_post_id.is_(None),
            Post.facebook_publish_started_at.is_(None),
        )
    try:
        claimed = db.execute(claim).rowcount
    except SQLAlchemyError:
        try:
            db.rollback()
        except SQLAlchemyError:
            raise HTTPException(
                status_code=503,
                detail="Could not claim the post; inspect its state before retrying.",
            ) from None
        raise HTTPException(
            status_code=503,
            detail="Could not claim the post; inspect its state before retrying.",
        ) from None
    if claimed != 1:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="This post is not pending or has already been submitted.",
        )
    _commit_or_raise(
        db,
        "Could not persist the publish claim. No Instagram request was made; "
        "inspect the post state before retrying.",
    )
    # Reading expired ORM attributes here would reopen the transaction.
    if container_id is None:
        try:
            container_id = create_image_container(
                access_token,
                instagram_user_id,
                media_url,
                caption,
                graph_api_version,
            )
        except InstagramPublishingError as exc:
            post.status = "failed"
            post.instagram_status = "failed"
            _commit_or_raise(
                db,
                "Instagram container creation failed and the post remains blocked; "
                "inspect its state before retrying.",
            )
            detail = _instagram_publishing_error_detail(exc)
            logger.warning(
                "Instagram container creation failed for post_id=%s: %s",
                post.id,
                detail,
            )
            raise HTTPException(status_code=502, detail=detail) from None

        saved = db.execute(
            update(Post).where(
                *publish_scope, Post.status == "publishing",
                Post.instagram_container_id.is_(None),
            ).values(instagram_container_id=container_id)
        ).rowcount
        if saved != 1:
            db.rollback()
            raise HTTPException(status_code=409, detail="Instagram publish claim changed.")
        _commit_or_raise(
            db,
            "A media container was created but could not be saved. "
            "No publish request was made; the post remains blocked for reconciliation.",
        )

    try:
        if resume_container:
            verify_saved_container_owner(access_token, container_id, account_id, graph_api_version)
        wait_for_container(access_token, container_id, graph_api_version)
    except InstagramPublishingError as exc:
        published_elsewhere = (
            isinstance(exc, InstagramContainerStatusError)
            and exc.container_status_code == "PUBLISHED"
        )
        post.status = "reconciliation_required" if published_elsewhere else "failed"
        post.instagram_status = post.status
        _commit_or_raise(
            db,
            "Container processing failed and the post remains blocked; "
            "inspect its state before retrying.",
        )
        detail = _instagram_publishing_error_detail(exc)
        if published_elsewhere:
            detail["status"] = "reconciliation_required"
            detail["retry_publish"] = False
        logger.warning(
            "Instagram container processing failed for post_id=%s: %s",
            post.id,
            detail,
        )
        raise HTTPException(
            status_code=503 if published_elsewhere else 502,
            detail=detail,
        ) from None

    # Polling can outlast a grant or token. Recheck before recording the
    # irreversible attempt. Never switch credentials mid-attempt.
    attempt = update(Post).where(
        *publish_scope,
        Post.status == "publishing",
        Post.instagram_status == "publishing",
        Post.instagram_container_id == container_id,
    )
    def verify_attempt_credentials() -> None:
        current_token, current_account = _get_instagram_credentials_for_owner(
            db, internal_user_id, account_id,
        )
        if (
            current_account != account_id
            or current_token != access_token
            or instagram_publishing_binding(db, internal_user_id, account_id) != binding
        ):
            raise InstagramConfigurationError("Instagram publishing credentials changed.")

    try:
        try:
            verify_attempt_credentials()
        except InstagramConfigurationError as exc:
            db.rollback()
            # No publish request was sent. Preserve the container for a safe retry.
            db.execute(attempt.values(status="failed", instagram_status="failed"))
            _commit_or_raise(db, "Could not save the interrupted Instagram attempt.")
            raise HTTPException(status_code=503, detail=str(exc)) from None
        started_at = datetime.now(timezone.utc)
        recorded = db.execute(attempt.values(instagram_publish_started_at=started_at)).rowcount
        if recorded != 1:
            db.rollback()
            raise HTTPException(status_code=409, detail="Instagram publish claim changed.")
    except SQLAlchemyError:
        db.rollback()
        raise HTTPException(status_code=503, detail="Could not record Instagram attempt.") from None
    _commit_or_raise(
        db,
        "The publish attempt could not be recorded and no publish request was made. "
        "Inspect the post state before retrying.",
    )

    try:
        media_id = publish_container(
            access_token,
            instagram_user_id,
            container_id,
            graph_api_version,
        )
    except InstagramTransportError as exc:
        logger.warning(
            "Instagram publishing transport failed for post_id=%s operation=%s.",
            post.id,
            exc.operation,
        )
        if exc.operation == "publish":
            post.status = "reconciliation_required"
            post.instagram_status = "reconciliation_required"
            _commit_or_raise(
                db,
                "The Instagram publish outcome is uncertain. The post remains blocked; "
                "operator reconciliation is required. Do not retry publishing.",
            )
            raise HTTPException(
                status_code=503,
                detail={
                    "message": "Instagram publish returned no definitive result; "
                    "its outcome is uncertain.",
                    "operation": exc.operation,
                    "status": "reconciliation_required",
                    "retry_publish": False,
                },
            ) from None
        post.status = "reconciliation_required"
        post.instagram_status = "reconciliation_required"
        _commit_or_raise(
            db,
            "The Instagram request outcome is uncertain. The post remains blocked; "
            "operator reconciliation is required.",
        )
        raise HTTPException(
            status_code=503,
            detail={
                "message": exc.message,
                "operation": exc.operation,
                "status": "reconciliation_required",
                "retry_publish": False,
            },
        ) from None
    except InstagramGraphAPIError as exc:
        post.status = "failed"
        post.instagram_status = "failed"
        _commit_or_raise(
            db,
            "Instagram rejected the publish request and the post remains blocked; "
            "inspect its state before retrying.",
        )
        detail = _graph_error_detail(exc)
        logger.warning("Instagram media publish failed for post_id=%s: %s", post.id, detail)
        raise HTTPException(
            status_code=502,
            detail=detail,
        ) from None
    except InstagramPublishingError as exc:
        post.status = "reconciliation_required"
        post.instagram_status = "reconciliation_required"
        _commit_or_raise(
            db,
            "Instagram returned an incomplete publish result. The post remains blocked "
            "for operator reconciliation; do not retry publishing.",
        )
        detail = _instagram_publishing_error_detail(exc)
        logger.error("Instagram media publish result incomplete for post_id=%s: %s", post.id, detail)
        raise HTTPException(
            status_code=503,
            detail={
                **detail,
                "status": "reconciliation_required",
                "retry_publish": False,
            },
        ) from None

    # The request may have succeeded after a local change. Leave the durable
    # attempt blocked for operator review instead of attaching it to a new target.
    result_scope = (
        *target_scope,
        Post.instagram_container_id == container_id,
        Post.instagram_publish_started_at == started_at,
    )
    recovery_detail = {
        "message": "Instagram returned a successful publish result that could not be "
        "safely recorded. Do not retry; operator reconciliation is required.",
        "status": "reconciliation_required",
        "retry_publish": False,
        "instagram_media_id": media_id,
    }
    try:
        verify_attempt_credentials()
        saved = db.execute(
            update(Post).where(
                *result_scope,
                Post.status == "publishing",
                Post.instagram_status == "publishing",
                Post.instagram_media_id.is_(None),
            ).values(
                instagram_media_id=media_id, status="published",
                instagram_status="published", published_at=datetime.now(timezone.utc),
            )
        ).rowcount
    except (InstagramConfigurationError, SQLAlchemyError):
        db.rollback()
        raise HTTPException(status_code=503, detail=recovery_detail) from None
    if saved != 1:
        db.rollback()
        raise HTTPException(status_code=503, detail=recovery_detail)
    _commit_or_raise(db, recovery_detail)

    facebook_result = _cross_post_to_facebook(db, post)
    # The cross-post helper may have opened a read transaction even when
    # there was no Facebook target. Its writes are committed by the helper.
    if db.in_transaction():
        db.rollback()

    try:
        permalink = get_media_permalink(
            access_token,
            media_id,
            graph_api_version,
        )
    except InstagramPublishingError as exc:
        detail = {
            "message": exc.message,
            "published": True,
            "instagram_media_id": media_id,
            "permalink_recovery_only": True,
        }
        if isinstance(exc, InstagramGraphAPIError):
            detail.update(_graph_error_detail(exc))
        raise HTTPException(status_code=502, detail=detail) from None

    try:
        verify_attempt_credentials()
        saved = db.execute(
            update(Post).where(
                *result_scope, Post.instagram_media_id == media_id,
                Post.instagram_permalink.is_(None),
            ).values(instagram_permalink=permalink)
        ).rowcount
    except (InstagramConfigurationError, SQLAlchemyError):
        saved = 0
    if saved != 1:
        db.rollback()
        raise HTTPException(status_code=503, detail={
            "message": "Published post changed. Use operator-only permalink recovery.",
            "published": True, "permalink_recovery_only": True, "retry_publish": False,
        })
    _commit_or_raise(
        db,
        {
            "message": "Instagram post and media ID are saved, but permalink persistence "
            "failed. Use operator-only permalink recovery; do not publish again.",
            "published": True,
            "instagram_media_id": media_id,
            "permalink_recovery_only": True,
        },
    )

    return {
        "message": "Instagram post published successfully.",
        "post_id": post.id,
        "status": "published",
        "instagram_status": post.instagram_status,
        "instagram_media_id": post.instagram_media_id,
        "permalink": post.instagram_permalink,
        "published_at": _utc_isoformat(post.published_at),
        "facebook": facebook_result,
    }


def _facebook_graph_error_detail(error: FacebookGraphAPIError) -> dict:
    detail = {
        "message": error.message,
        "api_http_status": error.http_status,
    }
    if error.error_type is not None:
        detail["error_type"] = error.error_type
    if error.error_code is not None:
        detail["error_code"] = error.error_code
    if error.error_subcode is not None:
        detail["error_subcode"] = error.error_subcode
    return detail


def _save_crosspost_state(
    db: Session,
    post: Post,
    detail: str,
    operation: str,
) -> bool:
    post.status = "published"
    try:
        _commit_or_raise(db, detail)
    except HTTPException:
        logger.error("Could not persist Facebook cross-post state during %s.", operation)
        return False
    return True


def _publish_facebook_after_claim(
    db: Session,
    post: Post,
    page_id: str,
    graph_api_version: str,
) -> dict[str, object]:
    _require_image_publishing_supported(post)
    media_url = _required_media_url(post)
    try:
        current_page_id, access_token = _get_facebook_credentials_for_post(db, post)
        if current_page_id != page_id:
            raise FacebookConfigurationError(
                "The Facebook Page target changed before publishing."
            )
    except FacebookConfigurationError:
        post.facebook_publish_started_at = None
        post.facebook_status = "failed"
        _save_crosspost_state(
            db,
            post,
            "The Facebook connection became unavailable before the request; "
            "no Facebook publish request was made.",
            "credential revalidation",
        )
        return {
            "status": "facebook_failed",
            "message": (
                "The Facebook connection became unavailable before the request; "
                "no Facebook publish request was made."
            ),
        }

    try:
        facebook_post_id = publish_page_photo(
            access_token,
            page_id,
            media_url,
            post.caption or "",
            graph_api_version,
        )
    except FacebookTransportError as exc:
        post.facebook_status = "reconciliation_required"
        logger.warning(
            "Facebook cross-post transport failed for post_id=%s operation=%s.",
            post.id,
            exc.operation,
        )
        _save_crosspost_state(
            db,
            post,
            "The Facebook publish outcome is uncertain; do not retry automatically.",
            "publish transport failure",
        )
        return {
            "status": "reconciliation_required",
            "message": exc.message,
        }
    except FacebookGraphAPIError as exc:
        status = "failed" if exc.http_status < 500 else "reconciliation_required"
        post.facebook_status = status
        detail = _facebook_graph_error_detail(exc)
        logger.warning("Facebook cross-post failed for post_id=%s: %s", post.id, detail)
        _save_crosspost_state(
            db,
            post,
            "Facebook returned an error; inspect the saved state before retrying.",
            "Graph API failure",
        )
        return {
            "status": "facebook_failed" if status == "failed" else status,
            **detail,
        }
    except FacebookPublishingError as exc:
        post.facebook_status = "reconciliation_required"
        logger.warning(
            "Facebook cross-post returned an incomplete result for post_id=%s: %s",
            post.id,
            exc.message,
        )
        _save_crosspost_state(
            db,
            post,
            "Facebook returned an incomplete result; do not retry automatically.",
            "incomplete Graph API response",
        )
        return {
            "status": "reconciliation_required",
            "message": exc.message,
        }

    post.facebook_post_id = facebook_post_id
    post.facebook_status = "published"
    if post.published_at is None:
        post.published_at = datetime.now(timezone.utc)
    post.status = "published"
    try:
        _commit_or_raise(
            db,
            {
                "message": "Facebook may have published the post, but its ID could not "
                "be saved. Do not retry automatically.",
                "facebook_post_id": facebook_post_id,
                "retry_publish": False,
            },
        )
    except HTTPException:
        logger.error("Facebook published, but its post ID could not be persisted.")
        return {
            "status": "reconciliation_required",
            "message": "Facebook may have published the post, but its ID could not be saved.",
            "facebook_post_id": facebook_post_id,
        }

    try:
        permalink = get_facebook_permalink(
            access_token,
            facebook_post_id,
            graph_api_version,
        )
    except FacebookPublishingError as exc:
        logger.warning("Facebook post ID is saved, but permalink retrieval failed.")
        return {
            "status": "published",
            "facebook_post_id": facebook_post_id,
            "permalink": None,
            "permalink_error": exc.message,
        }

    post.facebook_permalink = permalink
    try:
        _commit_or_raise(
            db,
            "Facebook published successfully, but its permalink could not be saved.",
        )
    except HTTPException:
        logger.error("Facebook permalink could not be persisted.")
        return {
            "status": "published",
            "facebook_post_id": facebook_post_id,
            "permalink": None,
            "permalink_error": "Facebook post is published, but its permalink could not be saved.",
        }
    return {
        "status": "published",
        "facebook_post_id": facebook_post_id,
        "permalink": post.facebook_permalink,
    }


def _cross_post_to_facebook(db: Session, post: Post) -> dict[str, object]:
    if publishing.is_managed(db, post.id):
        return {
            "status": "not_attempted",
            "message": "Publishing group destinations are managed independently.",
            "facebook_post_id": None,
            "permalink": None,
        }
    if not post.owner_user_id:
        return {
            "status": "not_attempted",
            "message": "The post has no verified internal owner.",
            "facebook_post_id": None,
            "permalink": None,
        }
    if post.facebook_post_id is not None:
        return {
            "status": "published",
            "facebook_post_id": post.facebook_post_id,
            "permalink": post.facebook_permalink,
        }
    if post.facebook_publish_started_at is not None:
        return {
            "status": "reconciliation_required",
            "message": "A Facebook publish attempt already exists; inspect Page state before retrying.",
            "facebook_post_id": None,
            "permalink": None,
        }
    if not post.facebook_page_id:
        return {
            "status": "not_attempted",
            "message": "No Facebook Page target is selected for this post.",
            "facebook_post_id": None,
            "permalink": None,
        }

    try:
        _require_image_publishing_supported(post)
    except HTTPException as exc:
        return {
            "status": "not_attempted",
            "message": str(exc.detail),
            "facebook_post_id": None,
            "permalink": None,
        }

    media_url = _required_media_url(post)
    page_id = post.facebook_page_id
    try:
        _get_facebook_credentials_for_post(db, post)
        graph_api_version = get_facebook_graph_api_version()
        validate_facebook_image_url(media_url)
    except FacebookConfigurationError as exc:
        post.facebook_status = "failed"
        logger.warning("Facebook cross-post configuration failed for post_id=%s: %s", post.id, exc)
        _save_crosspost_state(
            db,
            post,
            "Facebook configuration is missing; Instagram remains published.",
            "configuration validation",
        )
        return {
            "status": "facebook_failed",
            "message": str(exc),
            "facebook_post_id": None,
            "permalink": None,
        }
    except FacebookInputError as exc:
        post.facebook_status = "failed"
        logger.warning("Facebook media validation failed for post_id=%s: %s", post.id, exc)
        _save_crosspost_state(
            db,
            post,
            "The media URL is invalid for Facebook; Instagram remains published.",
            "media validation",
        )
        return {
            "status": "facebook_failed",
            "message": str(exc),
            "facebook_post_id": None,
            "permalink": None,
        }

    publish_started_at = datetime.now(timezone.utc)
    claim = (
        update(Post)
        .where(
            Post.id == post.id,
            Post.owner_user_id == post.owner_user_id,
            Post.platform == "instagram",
            Post.media_type == "image",
            Post.status == "published",
            Post.instagram_media_id.is_not(None),
            Post.facebook_page_id == page_id,
            Post.facebook_post_id.is_(None),
            Post.facebook_publish_started_at.is_(None),
            _active_facebook_page_connection_exists(
                post.owner_user_id,
                page_id,
                publish_started_at,
            ),
        )
        .values(
            facebook_publish_started_at=publish_started_at,
            facebook_status="publishing",
        )
    )
    try:
        claimed = db.execute(claim).rowcount
    except SQLAlchemyError:
        db.rollback()
        logger.error("Could not claim Facebook cross-post; no Facebook request was made.")
        return {
            "status": "facebook_failed",
            "message": "Facebook publish could not be claimed safely; no publish request was made.",
            "facebook_post_id": None,
            "permalink": None,
        }
    if claimed != 1:
        db.rollback()
        try:
            db.refresh(post)
        except SQLAlchemyError:
            return {
                "status": "reconciliation_required",
                "message": "Could not reload Facebook publish state; inspect the Page before retrying.",
                "facebook_post_id": None,
                "permalink": None,
            }
        if post.facebook_post_id is not None:
            status = "published"
        elif post.facebook_publish_started_at is not None:
            status = post.facebook_status or "reconciliation_required"
        else:
            status = "facebook_failed"
        return {
            "status": status,
            "message": (
                "A Facebook publish attempt already exists; inspect Page state before retrying."
                if status == "reconciliation_required"
                else "Facebook was already published."
                if status == "published"
                else "Facebook publish was not claimed; no publish request was made."
            ),
            "facebook_post_id": post.facebook_post_id,
            "permalink": post.facebook_permalink,
        }

    post.facebook_publish_started_at = publish_started_at
    post.facebook_status = "publishing"
    try:
        _commit_or_raise(
            db,
            "Could not record the Facebook publish attempt; no Facebook request was made.",
        )
    except HTTPException:
        logger.error("Could not record Facebook attempt; Instagram remains published.")
        return {
            "status": "reconciliation_required",
            "message": "Facebook attempt state could not be saved; no publish request was made.",
            "facebook_post_id": None,
            "permalink": None,
        }

    result = _publish_facebook_after_claim(
        db,
        post,
        page_id,
        graph_api_version,
    )
    result.setdefault("facebook_post_id", post.facebook_post_id)
    result.setdefault("permalink", post.facebook_permalink)
    return result


@app.post("/posts/{post_id}/publish/facebook",
          dependencies=[Depends(user_limit("publishing")), Depends(user_limit("media_inspection"))])
def publish_facebook_post(
    post_id: int,
    db: Session = Depends(get_db),
    x_facebook_publish_key: str = Header(
        ...,
        description="Separate Facebook publishing key configured in the project .env file.",
    ),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    try:
        expected_key = get_facebook_publish_api_key()
    except FacebookConfigurationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    if not hmac.compare_digest(
        expected_key.encode("utf-8"),
        x_facebook_publish_key.encode("utf-8"),
    ):
        raise HTTPException(
            status_code=401,
            detail="Valid Facebook publishing authorization is required.",
        )

    post = db.get(Post, post_id)
    if post is None:
        raise HTTPException(status_code=404, detail="Post not found.")
    _require_manual_post(db, post, current_user)
    return _publish_facebook_photo(db, post, _require_internal_user_id(current_user))


def _publish_facebook_photo(db: Session, post: Post, internal_user_id: str):
    if not internal_user_id or post.owner_user_id != internal_user_id:
        raise HTTPException(404, "Post not found.")
    post_id = post.id
    if (post.platform or "").casefold() != "facebook":
        raise HTTPException(
            status_code=409,
            detail="This post is not configured for Facebook.",
        )
    _require_image_publishing_supported(post)
    if (
        post.status != "pending"
        or post.facebook_post_id is not None
        or post.facebook_publish_started_at is not None
    ):
        raise HTTPException(
            status_code=409,
            detail="This post is not pending or has already been submitted.",
        )
    if not post.facebook_page_id:
        raise HTTPException(
            status_code=409,
            detail="An owner-specific Facebook Page target is required.",
        )

    media_url = _required_media_url(post)
    try:
        page_id, _ = _get_facebook_credentials_for_post(db, post)
        graph_api_version = get_facebook_graph_api_version()
        validate_facebook_image_url(media_url)
    except FacebookConfigurationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    except FacebookInputError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None

    publish_started_at = datetime.now(timezone.utc)
    claim = (
        update(Post)
        .where(
            Post.id == post_id,
            Post.platform == post.platform,
            Post.owner_user_id == internal_user_id,
            Post.media_type == "image",
            Post.status == "pending",
            Post.facebook_page_id == page_id,
            Post.facebook_post_id.is_(None),
            Post.facebook_publish_started_at.is_(None),
            _active_facebook_page_connection_exists(
                internal_user_id,
                page_id,
                publish_started_at,
            ),
        )
        .values(status="publishing", facebook_status="publishing")
    )
    try:
        claimed = db.execute(claim).rowcount
    except SQLAlchemyError:
        try:
            db.rollback()
        except SQLAlchemyError:
            raise HTTPException(
                status_code=503,
                detail="Could not claim the post; inspect its state before retrying.",
            ) from None
        raise HTTPException(
            status_code=503,
            detail="Could not claim the post; inspect its state before retrying.",
        ) from None
    if claimed != 1:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="This post is not pending or has already been submitted.",
        )
    _commit_or_raise(
        db,
        "Could not persist the Facebook publish claim. No Facebook request was made; "
        "inspect the post state before retrying.",
    )
    try:
        db.refresh(post)
    except SQLAlchemyError:
        raise HTTPException(
            status_code=503,
            detail="The publish claim is saved, but the post could not be reloaded. "
            "Do not retry; inspect the post state.",
        ) from None

    post.facebook_publish_started_at = publish_started_at
    post.facebook_status = "publishing"
    _commit_or_raise(
        db,
        "The Facebook publish attempt could not be recorded and no publish request was "
        "made. Inspect the post state before retrying.",
    )

    try:
        page_id, access_token = _get_facebook_credentials_for_post(db, post)
    except FacebookConfigurationError:
        post.status = "pending"
        post.facebook_status = "pending"
        post.facebook_publish_started_at = None
        _commit_or_raise(
            db,
            "Facebook credentials became unavailable before publishing. "
            "No Facebook request was made; inspect the post state.",
        )
        raise HTTPException(
            status_code=503,
            detail="Facebook credentials became unavailable before publishing. "
            "No Facebook request was made.",
        ) from None

    # Resolve expired attributes before closing the credential transaction.
    caption = post.caption or ""
    db.rollback()
    try:
        facebook_post_id = publish_page_photo(
            access_token,
            page_id,
            media_url,
            caption,
            graph_api_version,
        )
    except FacebookTransportError as exc:
        logger.warning(
            "Facebook publish transport failed for post_id=%s operation=%s.",
            post.id,
            exc.operation,
        )
        post.status = "reconciliation_required"
        post.facebook_status = "reconciliation_required"
        _commit_or_raise(
            db,
            "The Facebook publish outcome is uncertain. The post remains blocked; "
            "inspect Facebook before retrying.",
        )
        raise HTTPException(
            status_code=503,
            detail={
                "message": exc.message,
                "status": "reconciliation_required",
                "retry_publish": False,
            },
        ) from None
    except FacebookGraphAPIError as exc:
        detail = _facebook_graph_error_detail(exc)
        logger.warning("Facebook publish failed for post_id=%s: %s", post.id, detail)
        if exc.http_status >= 500:
            post.status = "reconciliation_required"
            post.facebook_status = "reconciliation_required"
            _commit_or_raise(
                db,
                "Facebook returned a server error with an uncertain publish outcome. "
                "The post remains blocked; inspect Facebook before retrying.",
            )
            raise HTTPException(
                status_code=503,
                detail={
                    **detail,
                    "status": "reconciliation_required",
                    "retry_publish": False,
                },
            ) from None
        post.status = "failed"
        post.facebook_status = "failed"
        _commit_or_raise(
            db,
            "Facebook rejected the publish request and the post remains blocked; "
            "inspect its state before retrying.",
        )
        raise HTTPException(
            status_code=502,
            detail=detail,
        ) from None
    except FacebookPublishingError as exc:
        logger.warning(
            "Facebook publish returned an incomplete result for post_id=%s: %s",
            post.id,
            exc.message,
        )
        post.status = "reconciliation_required"
        post.facebook_status = "reconciliation_required"
        _commit_or_raise(
            db,
            "Facebook returned an incomplete publish result. The post remains blocked "
            "for operator review; do not retry publishing.",
        )
        raise HTTPException(
            status_code=503,
            detail={
                "message": exc.message,
                "status": "reconciliation_required",
                "retry_publish": False,
            },
        ) from None

    post.facebook_post_id = facebook_post_id
    post.status = "published"
    post.facebook_status = "published"
    post.published_at = datetime.now(timezone.utc)
    _commit_or_raise(
        db,
        {
            "message": "Facebook returned a successful publish result, but PostgreSQL "
            "could not save it. Do not retry; operator review is required.",
            "status": "reconciliation_required",
            "retry_publish": False,
            "facebook_post_id": facebook_post_id,
        },
    )

    try:
        permalink = get_facebook_permalink(
            access_token,
            facebook_post_id,
            graph_api_version,
        )
    except FacebookPublishingError as exc:
        detail = {
            "message": exc.message,
            "published": True,
            "facebook_post_id": facebook_post_id,
            "permalink_recovery_only": True,
        }
        if isinstance(exc, FacebookGraphAPIError):
            detail.update(_facebook_graph_error_detail(exc))
        raise HTTPException(status_code=502, detail=detail) from None

    post.facebook_permalink = permalink
    _commit_or_raise(
        db,
        {
            "message": "Facebook post and ID are saved, but permalink persistence failed. "
            "Recover the permalink only; do not publish again.",
            "published": True,
            "facebook_post_id": facebook_post_id,
            "permalink_recovery_only": True,
        },
    )

    return {
        "message": "Facebook post published successfully.",
        "post_id": post.id,
        "status": post.status,
        "facebook_status": post.facebook_status,
        "facebook_post_id": post.facebook_post_id,
        "permalink": post.facebook_permalink,
        "published_at": _utc_isoformat(post.published_at),
    }


def _prepare_facebook_video_job(db, post, internal_user_id):
    if not internal_user_id or post.owner_user_id != internal_user_id:
        raise HTTPException(404, "Post not found.")
    if (post.platform or "").casefold() != "facebook":
        raise HTTPException(
            status_code=409,
            detail="This post is not configured for Facebook.",
        )
    if post.media_type != "video" or post.media_asset_id is None:
        raise HTTPException(
            status_code=409,
            detail="A registered Facebook video asset is required.",
        )
    if not post.facebook_page_id:
        raise HTTPException(
            status_code=409,
            detail="An owner-specific Facebook Page target is required.",
        )
    if (
        post.status != "pending"
        or post.facebook_video_id is not None
        or post.facebook_publish_started_at is not None
    ):
        raise HTTPException(
            status_code=409,
            detail="This post is not pending or has already been submitted.",
        )

    try:
        media_asset = db.scalar(
            select(MediaAsset).where(
                MediaAsset.id == str(post.media_asset_id),
                MediaAsset.owner_user_id == internal_user_id,
            )
        )
    except SQLAlchemyError:
        try:
            db.rollback()
        except SQLAlchemyError:
            raise HTTPException(
                status_code=503,
                detail="The registered video asset could not be validated.",
            ) from None
        raise HTTPException(
            status_code=503,
            detail="The registered video asset could not be validated.",
        ) from None

    if media_asset is None:
        raise HTTPException(status_code=404, detail="Media asset not found.")
    if media_asset.media_type != "video" or media_asset.mime_type != "video/mp4":
        raise HTTPException(
            status_code=409,
            detail="The registered media asset is not a supported video.",
        )

    validate_facebook_page_target(
        db,
        internal_user_id,
        post.facebook_page_id,
    )
    try:
        page_id, _access_token = _get_facebook_credentials_for_post(db, post)
    except FacebookConfigurationError:
        raise HTTPException(
            status_code=503,
            detail="The owner-specific Facebook Page credentials are unavailable.",
        ) from None
    if page_id != post.facebook_page_id:
        raise HTTPException(
            status_code=409,
            detail="The post's Facebook Page connection does not match its owner.",
        )

    return FacebookVideoJob(
        post_id=post.id,
        owner_user_id=internal_user_id,
        facebook_page_id=post.facebook_page_id,
        media_asset_id=str(media_asset.id),
        platform="facebook",
        media_type="video",
        state="queued",
        phase="preflight",
    )


@app.post(
    "/posts/{post_id}/publish/facebook/video",
    status_code=202,
)
def queue_facebook_video_post(
    post_id: int,
    db: Session = Depends(get_db),
    x_facebook_publish_key: str = Header(
        ...,
        description="Separate Facebook publishing key configured for the project.",
    ),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    try:
        expected_key = get_facebook_publish_api_key()
    except FacebookConfigurationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    if not hmac.compare_digest(
        expected_key.encode("utf-8"),
        x_facebook_publish_key.encode("utf-8"),
    ):
        raise HTTPException(
            status_code=401,
            detail="Valid Facebook publishing authorization is required.",
        )

    internal_user_id = _require_internal_user_id(current_user)
    post = db.get(Post, post_id)
    if post is None:
        raise HTTPException(status_code=404, detail="Post not found.")
    _require_manual_post(db, post, current_user)

    try:
        existing_job = db.scalar(
            select(FacebookVideoJob)
            .where(FacebookVideoJob.post_id == post_id)
            .execution_options(populate_existing=True)
        )
    except SQLAlchemyError:
        try:
            db.rollback()
        except SQLAlchemyError:
            raise HTTPException(
                status_code=503,
                detail="Facebook video job state could not be inspected.",
            ) from None
        raise HTTPException(
            status_code=503,
            detail="Facebook video job state could not be inspected.",
        ) from None

    if existing_job is not None:
        if existing_job.state in {"queued", "processing"}:
            return _facebook_video_job_response(existing_job, post)
        raise HTTPException(
            status_code=409,
            detail="A terminal Facebook video job already exists and cannot be reopened.",
        )

    job = _prepare_facebook_video_job(db, post, internal_user_id)
    db.add(job)
    try:
        db.commit()
    except SQLAlchemyError:
        try:
            db.rollback()
        except SQLAlchemyError:
            raise HTTPException(
                status_code=503,
                detail="The Facebook video job could not be queued; inspect its state.",
            ) from None

        try:
            existing_job = db.scalar(
                select(FacebookVideoJob)
                .where(FacebookVideoJob.post_id == post_id)
                .execution_options(populate_existing=True)
            )
        except SQLAlchemyError:
            try:
                db.rollback()
            except SQLAlchemyError:
                raise HTTPException(
                    status_code=503,
                    detail="The Facebook video job could not be queued or inspected.",
                ) from None
            raise HTTPException(
                status_code=503,
                detail="The Facebook video job could not be queued or inspected.",
            ) from None

        if existing_job is not None and existing_job.state in {"queued", "processing"}:
            return _facebook_video_job_response(existing_job, post)
        if existing_job is not None:
            raise HTTPException(
                status_code=409,
                detail="A terminal Facebook video job already exists and cannot be reopened.",
            )
        raise HTTPException(
            status_code=503,
            detail="The Facebook video job could not be queued; inspect its state.",
        ) from None

    return _facebook_video_job_response(job, post)


@app.get("/posts/{post_id}/publish/facebook/video")
def get_facebook_video_job_status(
    post_id: int,
    db: Session = Depends(get_db),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    post = db.get(Post, post_id)
    if post is None:
        raise HTTPException(status_code=404, detail="Post not found.")
    _require_post_owner(post, current_user)

    try:
        job = db.scalar(
            select(FacebookVideoJob)
            .where(
                FacebookVideoJob.post_id == post_id,
                FacebookVideoJob.owner_user_id == current_user.internal_user_id,
            )
            .execution_options(populate_existing=True)
        )
    except SQLAlchemyError:
        try:
            db.rollback()
        except SQLAlchemyError:
            raise HTTPException(
                status_code=503,
                detail="Facebook video job status could not be loaded.",
            ) from None
        raise HTTPException(
            status_code=503,
            detail="Facebook video job status could not be loaded.",
        ) from None

    if job is None:
        raise HTTPException(status_code=404, detail="Facebook video job not found.")
    return _facebook_video_job_response(job, post)


class PublicMediaStaticFiles(StaticFiles):
    async def get_response(self, path: str, _scope):
        if re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9._ -]{0,250}\.(?:jpg|png)",
            path,
            flags=re.IGNORECASE | re.ASCII,
        ) is None:
            return self._not_found()

        media_file = None
        file_descriptor = None
        handed_off = False
        try:
            storage_root = Path(self.directory).resolve(strict=True)
            media_path = storage_root / path
            initial_stat = media_path.lstat()
            if stat.S_ISLNK(initial_stat.st_mode) or not stat.S_ISREG(
                initial_stat.st_mode
            ):
                return self._not_found()

            open_flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
            open_flags |= getattr(os, "O_NOFOLLOW", 0)
            file_descriptor = os.open(str(media_path), open_flags)
            opened_stat = os.fstat(file_descriptor)
            path_stat = media_path.lstat()
            if (
                stat.S_ISLNK(path_stat.st_mode)
                or not stat.S_ISREG(opened_stat.st_mode)
                or not _same_file_identity(initial_stat, opened_stat)
                or not _same_file_identity(opened_stat, path_stat)
                or opened_stat.st_size < 1
                or opened_stat.st_size > MAX_IMAGE_BYTES
            ):
                return self._not_found()

            media_file = os.fdopen(file_descriptor, "rb")
            file_descriptor = None
            try:
                media_type, extension, mime_type = _media_type_from_signature(
                    media_file.read(12)
                )
            except MediaUploadError:
                return self._not_found()
            if (
                media_type != "image"
                or Path(path).suffix.casefold() != extension
            ):
                return self._not_found()

            final_stat = os.fstat(media_file.fileno())
            final_path_stat = media_path.lstat()
            if (
                stat.S_ISLNK(final_path_stat.st_mode)
                or not _same_file_identity(opened_stat, final_stat)
                or not _same_file_identity(final_stat, final_path_stat)
                or final_stat.st_size != opened_stat.st_size
                or final_stat.st_mtime_ns != opened_stat.st_mtime_ns
                or final_stat.st_ctime_ns != opened_stat.st_ctime_ns
            ):
                return self._not_found()

            media_file.seek(0)
            headers = {
                "Content-Length": str(opened_stat.st_size),
                "X-Content-Type-Options": "nosniff",
            }
            if _scope.get("method") == "HEAD":
                return Response(
                    status_code=200,
                    media_type=mime_type,
                    headers=headers,
                )
            response = _ClosingStreamingResponse(
                _iter_public_image(media_file),
                status_code=200,
                media_type=mime_type,
                headers=headers,
                close_callback=media_file.close,
            )
            handed_off = True
            return response
        except (OSError, ValueError):
            return self._not_found()
        finally:
            if file_descriptor is not None:
                os.close(file_descriptor)
            if media_file is not None and not handed_off:
                media_file.close()

    @staticmethod
    def _not_found() -> Response:
        return Response(
            status_code=404,
            headers={
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )


def _same_file_identity(left: os.stat_result, right: os.stat_result) -> bool:
    return left.st_dev == right.st_dev and left.st_ino == right.st_ino


app.mount(
    "/media",
    PublicMediaStaticFiles(directory=str(get_media_storage_dir()), check_dir=False),
    name="uploaded-media",
)


@app.post("/posts/{post_id}/retry/facebook", dependencies=[Depends(user_limit("publishing"))])
def retry_facebook_post(
    post_id: int,
    db: Session = Depends(get_db),
    x_facebook_publish_key: str = Header(
        ...,
        description="Separate Facebook publishing key configured in the project .env file.",
    ),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    try:
        expected_key = get_facebook_publish_api_key()
    except FacebookConfigurationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    if not hmac.compare_digest(
        expected_key.encode("utf-8"),
        x_facebook_publish_key.encode("utf-8"),
    ):
        raise HTTPException(
            status_code=401,
            detail="Valid Facebook publishing authorization is required.",
        )

    post = db.get(Post, post_id)
    if post is None:
        raise HTTPException(status_code=404, detail="Post not found.")
    _require_manual_post(db, post, current_user)
    if (post.platform or "").casefold() != "instagram":
        raise HTTPException(
            status_code=409,
            detail="This Instagram post is not eligible for Facebook-only retry.",
        )
    _require_image_publishing_supported(post)
    if post.instagram_media_id is None or post.facebook_post_id is not None:
        raise HTTPException(
            status_code=409,
            detail="This Instagram post is not eligible for Facebook-only retry.",
        )
    if not post.facebook_page_id:
        raise HTTPException(
            status_code=409,
            detail="An owner-specific Facebook Page target is required.",
        )

    retrying_failed_post = (
        (post.status == "facebook_failed" or post.facebook_status == "failed")
        and post.facebook_publish_started_at is None
    )
    retrying_unattempted_post = (
        post.status == "published"
        and post.facebook_publish_started_at is None
        and post.facebook_status in (None, "pending", "failed")
    )
    if not (retrying_failed_post or retrying_unattempted_post):
        raise HTTPException(
            status_code=409,
            detail="Facebook publishing is not safely retryable for this post.",
        )

    media_url = _required_media_url(post)
    page_id = post.facebook_page_id
    try:
        _get_facebook_credentials_for_post(db, post)
        graph_api_version = get_facebook_graph_api_version()
        validate_facebook_image_url(media_url)
    except FacebookConfigurationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    except FacebookInputError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None

    retry_condition = (
        Post.status == "facebook_failed"
        if post.status == "facebook_failed"
        else and_(
            Post.status == "published",
            Post.facebook_publish_started_at.is_(None),
        )
    )
    retry_started_at = datetime.now(timezone.utc)
    claim = (
        update(Post)
        .where(
            Post.id == post_id,
            Post.platform == "instagram",
            Post.owner_user_id == _require_internal_user_id(current_user),
            Post.media_type == "image",
            Post.instagram_media_id.is_not(None),
            Post.facebook_page_id == page_id,
            Post.facebook_post_id.is_(None),
            Post.facebook_publish_started_at.is_(None),
            retry_condition,
            _active_facebook_page_connection_exists(
                _require_internal_user_id(current_user),
                page_id,
                retry_started_at,
            ),
        )
        .values(
            status="published",
            facebook_publish_started_at=retry_started_at,
            facebook_status="publishing",
        )
    )
    try:
        claimed = db.execute(claim).rowcount
    except SQLAlchemyError:
        try:
            db.rollback()
        except SQLAlchemyError:
            raise HTTPException(
                status_code=503,
                detail="Could not claim the Facebook retry; inspect state before retrying.",
            ) from None
        raise HTTPException(
            status_code=503,
            detail="Could not claim the Facebook retry; inspect state before retrying.",
        ) from None
    if claimed != 1:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="Facebook publishing is not safely retryable for this post.",
        )
    _commit_or_raise(
        db,
        "Could not save the Facebook retry claim; no Facebook request was made.",
    )
    post.facebook_publish_started_at = retry_started_at
    post.facebook_status = "publishing"

    publish_result = _publish_facebook_after_claim(
        db,
        post,
        page_id,
        graph_api_version,
    )
    state = publish_result["status"]
    if state == "facebook_failed":
        raise HTTPException(
            status_code=502,
            detail={
                "message": publish_result.get(
                    "message",
                    "Facebook rejected the retry; it may be retried after fixing the cause.",
                ),
                "status": state,
                "facebook_result": publish_result,
                "instagram_republished": False,
            },
        )
    if state == "reconciliation_required":
        raise HTTPException(
            status_code=503,
            detail={
                "message": publish_result.get(
                    "message",
                    "Facebook retry outcome is uncertain; do not retry again.",
                ),
                "status": state,
                "facebook_result": publish_result,
                "instagram_republished": False,
            },
        )
    return {
        "message": "Facebook publishing completed.",
        "post_id": post.id,
        "status": "published",
        "facebook_post_id": post.facebook_post_id,
        "permalink": post.facebook_permalink,
        "instagram_republished": False,
    }
