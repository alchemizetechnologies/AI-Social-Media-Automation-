
import hmac
import logging
from datetime import datetime, timezone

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
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import and_, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from authentication import AuthenticatedUser, get_current_user
from database import SessionLocal
from facebook_publishing import (
    FacebookConfigurationError,
    FacebookGraphAPIError,
    FacebookInputError,
    FacebookPublishingError,
    FacebookTransportError,
    get_facebook_credentials,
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
    OAUTH_STATE_COOKIE,
    OAUTH_STATE_COOKIE_PATH,
    OAUTH_STATE_TTL_SECONDS,
    FacebookOAuthError,
    InvalidBackendSession,
    begin_facebook_login,
    backend_session_id_hash,
    complete_facebook_login,
    create_backend_session,
    decode_backend_session,
)
from instagram_publishing import (
    InstagramConfigurationError,
    InstagramContainerStatusError,
    InstagramGraphAPIError,
    InstagramInputError,
    InstagramPublishingError,
    InstagramTransportError,
    create_image_container,
    get_instagram_credentials,
    get_instagram_graph_api_version,
    get_instagram_publish_api_key,
    get_media_permalink,
    publish_container,
    validate_public_image_url,
    validate_public_video_url,
    wait_for_container,
)
from media_storage import (
    MediaStorageConfigurationError,
    MediaUploadError,
    get_media_storage_dir,
    save_uploaded_media,
)
from models import BackendSessionRecord, Post
from schma import PostCreate

app = FastAPI()
logger = logging.getLogger(__name__)


def _media_url(post: Post) -> str | None:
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


def _post_response(post: Post) -> dict[str, object]:
    media_url = _media_url(post)
    return {
        "post_id": post.id,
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
        "facebook_permalink": post.facebook_permalink,
        "instagram_status": post.instagram_status,
        "facebook_status": post.facebook_status,
        "image_url": media_url,
    }


def _require_post_owner(post: Post, user: AuthenticatedUser) -> None:
    if post.user_id != user.user_id:
        raise HTTPException(status_code=404, detail="Post not found.")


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


@app.get("/auth/facebook/login")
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


@app.get("/auth/facebook/callback")
def facebook_callback(request: Request, db: Session = Depends(get_db)):
    try:
        profile = complete_facebook_login(
            request.query_params.get("code"),
            request.query_params.get("state"),
            request.cookies.get(OAUTH_STATE_COOKIE),
        )
        session_token, csrf_token, session_id, expires_at = create_backend_session(
            profile
        )
        db.add(
            BackendSessionRecord(
                session_id_hash=backend_session_id_hash(session_id),
                user_id=profile.user_id,
                expires_at=datetime.fromtimestamp(expires_at, timezone.utc),
            )
        )
        _commit_or_raise(
            db,
            "The authenticated session could not be stored.",
        )
        response = JSONResponse(
            {
                "authenticated": True,
                "user_id": profile.user_id,
                "user_name": profile.user_name,
            }
        )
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
        response = JSONResponse(
            {"detail": exc.message},
            status_code=exc.status_code,
        )
    except HTTPException:
        response = JSONResponse(
            {"detail": "The authenticated session could not be stored."},
            status_code=503,
        )

    response.headers["Cache-Control"] = "no-store"
    response.delete_cookie(
        OAUTH_STATE_COOKIE,
        path=OAUTH_STATE_COOKIE_PATH,
        secure=True,
        httponly=True,
        samesite="lax",
    )
    return response


@app.post("/auth/logout")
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
                and cookie_session.user_id == current_user.user_id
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
            and session_record.user_id == current_user.user_id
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


@app.post("/posts/create")
def create_post(
    post: PostCreate,
    db: Session = Depends(get_db),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    media_url = post.media_url or post.image_url
    if not media_url:
        raise HTTPException(status_code=422, detail="A media URL is required.")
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
    new_post = Post(
        caption=post.caption,
        image_url=media_url if media_url and len(media_url) <= 500 else None,
        media_url=media_url,
        media_type=post.media_type,
        platform=post.platform,
        status="pending",
        user_id=current_user.user_id,
        user_name=current_user.user_name,
        created_at=now,
        instagram_status="pending" if post.platform == "instagram" else None,
        facebook_status="pending",
    )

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


@app.post("/media/upload")
def upload_media(
    file: UploadFile = File(...),
    media_type: str | None = Form(default=None),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    del current_user
    try:
        return {
            "success": True,
            **save_uploaded_media(file, media_type),
        }
    except MediaStorageConfigurationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    except MediaUploadError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


def _list_user_posts(
    db: Session,
    user_id: str,
    page: int,
    page_size: int,
) -> dict[str, object]:
    query = db.query(Post).filter(Post.user_id == user_id)
    total = query.count()
    posts = (
        query.order_by(Post.created_at.desc().nullslast(), Post.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    return {
        "items": [_post_response(post) for post in posts],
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
    return _list_user_posts(db, current_user.user_id, page, page_size)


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
    return _list_user_posts(db, user_id, page, page_size)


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
    return _post_response(post)


@app.post("/posts/{post_id}/publish/instagram")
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
    _require_post_owner(post, current_user)
    if (post.platform or "").casefold() != "instagram":
        raise HTTPException(
            status_code=409,
            detail="This post is not configured for Instagram.",
        )
    _require_image_publishing_supported(post)
    resume_container = (
        post.status == "failed"
        and post.instagram_container_id is not None
        and post.instagram_media_id is None
        and post.instagram_publish_started_at is None
        and post.facebook_post_id is None
        and post.facebook_publish_started_at is None
    )
    if not resume_container and (
        post.status != "pending"
        or post.instagram_container_id is not None
        or post.instagram_media_id is not None
        or post.instagram_publish_started_at is not None
    ):
        raise HTTPException(
            status_code=409,
            detail="This post is not pending or has already been submitted.",
        )

    try:
        access_token, instagram_user_id = get_instagram_credentials()
        graph_api_version = get_instagram_graph_api_version()
        media_url = _required_media_url(post)
        validate_public_image_url(media_url)
    except InstagramConfigurationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    except InstagramInputError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None

    container_claim = (
        Post.instagram_container_id == post.instagram_container_id
        if resume_container
        else Post.instagram_container_id.is_(None)
    )
    claim = (
        update(Post)
        .where(
            Post.id == post_id,
            Post.platform == post.platform,
            Post.user_id == current_user.user_id,
            Post.media_type == "image",
            Post.status == post.status,
            container_claim,
            Post.instagram_media_id.is_(None),
            Post.instagram_publish_started_at.is_(None),
        )
        .values(status="publishing", instagram_status="publishing")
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
    try:
        db.refresh(post)
    except SQLAlchemyError:
        raise HTTPException(
            status_code=503,
            detail="The publish claim is saved, but the post could not be reloaded. "
            "Do not retry; inspect the post state.",
        ) from None

    container_id = post.instagram_container_id
    if container_id is not None:
        logger.info("Resuming saved Instagram container for post_id=%s.", post.id)
    else:
        try:
            container_id = create_image_container(
                access_token,
                instagram_user_id,
                media_url,
                post.caption or "",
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

        post.instagram_container_id = container_id
        _commit_or_raise(
            db,
            "A media container was created but could not be saved. "
            "No publish request was made; the post remains blocked for reconciliation.",
        )

    try:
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

    post.instagram_publish_started_at = datetime.now(timezone.utc)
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

    post.instagram_media_id = media_id
    post.status = "published"
    post.instagram_status = "published"
    post.published_at = datetime.now(timezone.utc)
    _commit_or_raise(
        db,
        {
            "message": "Instagram returned a successful publish result, but PostgreSQL "
            "could not save it. Do not retry; operator reconciliation is required.",
            "status": "reconciliation_required",
            "retry_publish": False,
            "instagram_media_id": media_id,
        },
    )

    facebook_result = _cross_post_to_facebook(db, post)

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

    post.instagram_permalink = permalink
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
    access_token: str,
    graph_api_version: str,
) -> dict[str, object]:
    _require_image_publishing_supported(post)
    media_url = _required_media_url(post)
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
    try:
        page_id, access_token = get_facebook_credentials()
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
            Post.platform == "instagram",
            Post.media_type == "image",
            Post.status == "published",
            Post.instagram_media_id.is_not(None),
            Post.facebook_post_id.is_(None),
            Post.facebook_publish_started_at.is_(None),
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
        access_token,
        graph_api_version,
    )
    result.setdefault("facebook_post_id", post.facebook_post_id)
    result.setdefault("permalink", post.facebook_permalink)
    return result


@app.post("/posts/{post_id}/publish/facebook")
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
    _require_post_owner(post, current_user)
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

    media_url = _required_media_url(post)
    try:
        page_id, access_token = get_facebook_credentials()
        graph_api_version = get_facebook_graph_api_version()
        validate_facebook_image_url(media_url)
    except FacebookConfigurationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    except FacebookInputError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None

    claim = (
        update(Post)
        .where(
            Post.id == post_id,
            Post.platform == post.platform,
            Post.user_id == current_user.user_id,
            Post.media_type == "image",
            Post.status == "pending",
            Post.facebook_post_id.is_(None),
            Post.facebook_publish_started_at.is_(None),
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

    post.facebook_publish_started_at = datetime.now(timezone.utc)
    post.facebook_status = "publishing"
    _commit_or_raise(
        db,
        "The Facebook publish attempt could not be recorded and no publish request was "
        "made. Inspect the post state before retrying.",
    )

    try:
        facebook_post_id = publish_page_photo(
            access_token,
            page_id,
            media_url,
            post.caption or "",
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


app.mount(
    "/media",
    StaticFiles(directory=str(get_media_storage_dir()), check_dir=False),
    name="uploaded-media",
)


@app.post("/posts/{post_id}/retry/facebook")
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
    _require_post_owner(post, current_user)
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
    try:
        page_id, access_token = get_facebook_credentials()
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
            Post.user_id == current_user.user_id,
            Post.media_type == "image",
            Post.instagram_media_id.is_not(None),
            Post.facebook_post_id.is_(None),
            Post.facebook_publish_started_at.is_(None),
            retry_condition,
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
        access_token,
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
