import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from dataclasses import dataclass, field
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import UUID

import jwt
from jwt.exceptions import PyJWTError

from facebook_publishing import SUPPORTED_GRAPH_API_VERSIONS


META_GRAPH_BASE_URL = "https://graph.facebook.com"
META_LOGIN_BASE_URL = "https://www.facebook.com"
OAUTH_TIMEOUT_SECONDS = 10
MAX_FACEBOOK_OAUTH_RESPONSE_BYTES = 65_536
OAUTH_STATE_TTL_SECONDS = 600
BACKEND_SESSION_TTL_SECONDS = 3600
FACEBOOK_PAGE_ACCOUNTS_PAGE_SIZE = 100
FACEBOOK_PAGE_ACCOUNTS_MAX_PAGES = 100
OAUTH_STATE_COOKIE = "__Host-facebook_oauth_state"
OAUTH_STATE_COOKIE_PATH = "/"
FACEBOOK_PAGE_CONNECTION_STATE_COOKIE = "__Host-facebook_page_connection_state"
FACEBOOK_PAGE_CONNECTION_SCOPE = (
    "pages_show_list,pages_read_engagement,pages_manage_posts,"
    "pages_read_user_content,read_insights"
)
FACEBOOK_PAGE_DIAGNOSTICS_ENABLED_ENV = (
    "FACEBOOK_PAGE_CONNECTION_DIAGNOSTICS_ENABLED"
)
BACKEND_SESSION_COOKIE = "__Host-backend_session"
BACKEND_CSRF_COOKIE = "__Host-backend_csrf"
BACKEND_SESSION_ISSUER = "socialmedia-backend"
BACKEND_SESSION_AUDIENCE = "socialmedia-api"
SAFE_HTTP_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
SENSITIVE_OAUTH_QUERY_PARAMS = frozenset(
    {"access_token", "client_secret", "code", "fb_exchange_token", "state"}
)
logger = logging.getLogger(__name__)


class FacebookOAuthError(Exception):
    def __init__(self, message: str, status_code: int = 502):
        self.message = message
        self.status_code = status_code
        super().__init__(message)


class InvalidBackendSession(Exception):
    pass

class FacebookAccessToken(str):
    def __new__(cls, value, metadata=None):
        obj = str.__new__(cls, value); obj.metadata = metadata or {}; return obj


class _NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


@dataclass(frozen=True)
class FacebookOAuthSettings:
    app_id: str
    app_secret: str
    redirect_uri: str
    graph_api_version: str
    login_config_id: str | None = None


@dataclass(frozen=True)
class FacebookProfile:
    user_id: str
    user_name: str
    authority: str
    subject: str


@dataclass(frozen=True)
class FacebookPageAccess:
    page_id: str
    page_name: str
    page_access_token: str
    tasks: tuple[str, ...]


@dataclass(frozen=True)
class FacebookPageConnectionDiagnostics:
    pages_show_list: str
    pages_read_engagement: str
    pages_manage_posts: str
    pages_read_user_content: str
    total_raw_pages: int
    pages_with_valid_tasks: int
    pages_with_publish_tasks: int
    pages_excluded_by_eligibility: int
    verified_tasks: tuple[str, ...] = field(default_factory=tuple, compare=False)
    read_insights: str = "not_returned"


def validate_facebook_story_permissions(diagnostics: FacebookPageConnectionDiagnostics) -> None:
    """Fail closed for Page Story adapters using the verified OAuth result.

    Meta's Page photo/video publishing documentation requires a Page token and
    Page publishing permissions. A feed-ready credential is not treated as
    Story-ready unless the same verified permission diagnostics are present.
    """
    required = {
        "pages_show_list": diagnostics.pages_show_list,
        "pages_read_engagement": diagnostics.pages_read_engagement,
        "pages_manage_posts": diagnostics.pages_manage_posts,
    }
    missing = sorted(name for name, status in required.items() if status != "granted")
    if missing or diagnostics.pages_with_publish_tasks < 1:
        raise FacebookOAuthError(
            "Facebook Page Story publishing permissions could not be verified.",
            status_code=403,
        )


@dataclass(frozen=True)
class BackendSession:
    user_id: str
    user_name: str
    internal_user_id: str
    csrf_token: str
    session_id: str


def _facebook_oauth_settings(
    redirect_uri_env: str,
    login_config_env: str = "FACEBOOK_LOGIN_CONFIG_ID",
) -> FacebookOAuthSettings:
    app_id = os.getenv("FACEBOOK_APP_ID", "").strip()
    app_secret = os.getenv("FACEBOOK_APP_SECRET", "").strip()
    redirect_uri = os.getenv(redirect_uri_env, "").strip()
    graph_api_version = os.getenv("FACEBOOK_GRAPH_API_VERSION", "").strip()
    login_config_id = os.getenv(login_config_env, "").strip() or None
    get_backend_session_signing_key()
    if not all((app_id, app_secret, redirect_uri, graph_api_version)):
        raise FacebookOAuthError("Facebook OAuth is not configured.", 503)
    if graph_api_version not in SUPPORTED_GRAPH_API_VERSIONS:
        raise FacebookOAuthError(
            "Facebook Login Graph API version is missing or unsupported.", 503
        )

    try:
        parsed_redirect = urlsplit(redirect_uri)
        parsed_redirect.port
    except ValueError:
        raise FacebookOAuthError(
            "Facebook OAuth redirect URI is invalid.", 503
        ) from None
    if (
        parsed_redirect.scheme != "https"
        or not parsed_redirect.hostname
        or parsed_redirect.username is not None
        or parsed_redirect.password is not None
        or parsed_redirect.query
        or parsed_redirect.fragment
    ):
        raise FacebookOAuthError(
            "Facebook OAuth redirect URI must be a fixed HTTPS URL.", 503
        )
    return FacebookOAuthSettings(
        app_id=app_id,
        app_secret=app_secret,
        redirect_uri=redirect_uri,
        graph_api_version=graph_api_version,
        login_config_id=login_config_id,
    )


def get_facebook_oauth_settings() -> FacebookOAuthSettings:
    return _facebook_oauth_settings("FACEBOOK_OAUTH_REDIRECT_URI")


def get_facebook_page_connection_settings() -> FacebookOAuthSettings:
    return _facebook_oauth_settings(
        "FACEBOOK_PAGE_CONNECTION_REDIRECT_URI",
        "FACEBOOK_PAGE_CONNECTION_LOGIN_CONFIG_ID",
    )


def facebook_page_connection_diagnostics_enabled() -> bool:
    return (
        os.getenv(FACEBOOK_PAGE_DIAGNOSTICS_ENABLED_ENV, "")
        .strip()
        .casefold()
        == "true"
    )


def begin_facebook_page_connection(
    state: str,
    settings: FacebookOAuthSettings | None = None,
) -> str:
    if not isinstance(state, str) or not state or len(state) > 256:
        raise FacebookOAuthError("Facebook connection state is invalid.", 400)
    settings = settings or get_facebook_page_connection_settings()
    parameters = {
        "client_id": settings.app_id,
        "redirect_uri": settings.redirect_uri,
        "state": state,
        "response_type": "code",
    }
    if settings.login_config_id:
        parameters.update(
            {
                "config_id": settings.login_config_id,
                "override_default_response_type": "true",
            }
        )
    else:
        parameters["scope"] = FACEBOOK_PAGE_CONNECTION_SCOPE
    return "{}/{}/dialog/oauth?{}".format(
        META_LOGIN_BASE_URL,
        settings.graph_api_version,
        urlencode(parameters),
    )


def exchange_facebook_page_connection_code(code: str) -> str:
    if not isinstance(code, str) or not code.strip() or len(code) > 4096:
        raise FacebookOAuthError(
            "Facebook did not return a valid authorization code.",
            400,
        )
    return _exchange_authorization_code(
        code,
        get_facebook_page_connection_settings(),
    )

def exchange_facebook_page_connection_code_with_metadata(code: str) -> dict:
    if not isinstance(code, str) or not code.strip() or len(code) > 4096:
        raise FacebookOAuthError("Facebook did not return a valid authorization code.", 400)
    return _exchange_authorization_code(code, get_facebook_page_connection_settings(), return_metadata=True)


def _get_facebook_connection_graph_data(
    user_access_token: str,
    settings: FacebookOAuthSettings,
    endpoint: str,
    fields: str,
) -> list[dict]:
    cursor = None
    seen_cursors = set()
    records: list[dict] = []

    for _ in range(FACEBOOK_PAGE_ACCOUNTS_MAX_PAGES):
        parameters = {
            "fields": fields,
            "limit": str(FACEBOOK_PAGE_ACCOUNTS_PAGE_SIZE),
        }
        if cursor is not None:
            parameters["after"] = cursor
        url = "{}/{}/{}?{}".format(
            META_GRAPH_BASE_URL,
            settings.graph_api_version,
            endpoint,
            urlencode(parameters),
        )
        request = Request(
            url,
            headers={
                "Accept": "application/json",
                "Authorization": "Bearer " + user_access_token,
            },
            method="GET",
        )
        try:
            with _open_meta_request(request, timeout=OAUTH_TIMEOUT_SECONDS) as response:
                payload = _read_json_response(response)
        except HTTPError as exc:
            exc.close()
            raise FacebookOAuthError(
                "Facebook Page permissions could not be verified.",
                403,
            ) from None
        except (URLError, TimeoutError, OSError):
            raise FacebookOAuthError(
                "Facebook Page service is temporarily unavailable.",
                503,
            ) from None

        if "error" in payload:
            raise FacebookOAuthError(
                "Facebook Page permissions could not be verified.",
                403,
            )
        page_data = payload.get("data")
        if not isinstance(page_data, list) or not all(
            isinstance(record, dict) for record in page_data
        ):
            raise FacebookOAuthError("Facebook returned an invalid Page list.")
        records.extend(page_data)

        paging = payload.get("paging", {})
        if not isinstance(paging, dict):
            raise FacebookOAuthError(
                "Facebook returned invalid Page pagination data."
            )
        cursors = paging.get("cursors", {})
        if not isinstance(cursors, dict):
            raise FacebookOAuthError(
                "Facebook returned invalid Page pagination data."
            )
        next_cursor = cursors.get("after")
        next_page = paging.get("next")
        if next_page is not None and (
            not isinstance(next_page, str) or not next_page
        ):
            raise FacebookOAuthError(
                "Facebook returned invalid Page pagination data."
            )
        if next_page is None:
            return records
        if (
            not isinstance(next_cursor, str)
            or not next_cursor
            or len(next_cursor) > 4096
            or next_cursor in seen_cursors
        ):
            raise FacebookOAuthError(
                "Facebook returned invalid Page pagination data."
            )
        seen_cursors.add(next_cursor)
        cursor = next_cursor

    raise FacebookOAuthError(
        "Facebook Page list exceeded the safe pagination limit."
    )


def _page_tasks(page: dict) -> tuple[str, ...] | None:
    tasks = page.get("tasks")
    if not isinstance(tasks, list) or not all(
        isinstance(task, str) for task in tasks
    ):
        return None
    return tuple(sorted({task.strip().upper() for task in tasks if task.strip()}))


def get_facebook_pages_for_connection(
    user_access_token: str,
) -> list[FacebookPageAccess]:
    if not isinstance(user_access_token, str) or not user_access_token.strip():
        raise FacebookOAuthError("Facebook Page access is unavailable.", 401)
    settings = get_facebook_page_connection_settings()
    pages = _get_facebook_connection_graph_data(
        user_access_token,
        settings,
        "me/accounts",
        "id,name,access_token,tasks",
    )
    pages_by_id: dict[str, FacebookPageAccess] = {}

    for page in pages:
        page_id = page.get("id")
        if (
            not isinstance(page_id, str)
            or not page_id.strip()
            or len(page_id.strip()) > 255
            or any(ord(character) < 32 for character in page_id)
        ):
            raise FacebookOAuthError("Facebook returned an invalid Page list.")
        normalized_tasks = _page_tasks(page)
        if normalized_tasks is None:
            continue
        if not {"CREATE_CONTENT", "MANAGE"}.intersection(normalized_tasks):
            continue

        page_name = page.get("name")
        page_access_token = page.get("access_token")
        if (
            not isinstance(page_name, str)
            or not page_name.strip()
            or len(page_name.strip()) > 255
            or not isinstance(page_access_token, str)
            or not page_access_token.strip()
        ):
            raise FacebookOAuthError(
                "Facebook Page publishing permissions are unavailable.",
                403,
            )
        pages_by_id[page_id.strip()] = FacebookPageAccess(
            page_id=page_id.strip(),
            page_name=page_name.strip(),
            page_access_token=page_access_token.strip(),
            tasks=normalized_tasks,
        )

    return list(pages_by_id.values())

def get_facebook_user_identity(user_access_token: str) -> str:
    """Return the provider User ID using the User token, never a Page token."""
    settings = get_facebook_page_connection_settings()
    url = f"{META_GRAPH_BASE_URL}/{settings.graph_api_version}/me?{urlencode({'fields':'id'})}"
    request = Request(url, headers={"Accept":"application/json", "Authorization":"Bearer " + user_access_token}, method="GET")
    try:
        with _open_meta_request(request, timeout=OAUTH_TIMEOUT_SECONDS) as response:
            payload = _read_json_response(response)
    except HTTPError:
        raise FacebookOAuthError("Facebook User authorization could not be verified.", 401) from None
    except (URLError, TimeoutError, OSError):
        raise FacebookOAuthError("Facebook User authorization is temporarily unavailable.", 503) from None
    provider_id = payload.get("id") if isinstance(payload, dict) else None
    if not isinstance(provider_id, str) or not provider_id.strip() or len(provider_id) > 255:
        raise FacebookOAuthError("Facebook returned an invalid User identity.", 401)
    return provider_id.strip()


def get_facebook_page_connection_diagnostics(
    user_access_token: str,
) -> FacebookPageConnectionDiagnostics:
    if not isinstance(user_access_token, str) or not user_access_token.strip():
        raise FacebookOAuthError("Facebook Page access is unavailable.", 401)
    settings = get_facebook_page_connection_settings()
    permissions = _get_facebook_connection_graph_data(
        user_access_token,
        settings,
        "me/permissions",
        "permission,status",
    )
    permission_statuses = {
        "pages_show_list": "not_returned",
        "pages_read_engagement": "not_returned",
        "pages_manage_posts": "not_returned",
        "pages_read_user_content": "not_returned",
        "read_insights": "not_returned",
    }
    for permission in permissions:
        name = permission.get("permission")
        status = permission.get("status")
        if not isinstance(name, str) or not isinstance(status, str):
            continue
        normalized_name = name.casefold()
        if normalized_name in permission_statuses:
            normalized_status = status.casefold()
            if normalized_status in {"granted", "declined"}:
                permission_statuses[normalized_name] = normalized_status

    pages = _get_facebook_connection_graph_data(
        user_access_token,
        settings,
        "me/accounts",
        "id,name,access_token,tasks",
    )
    valid_tasks = [tasks for page in pages if (tasks := _page_tasks(page)) is not None]
    pages_with_publish_tasks = sum(
        bool({"CREATE_CONTENT", "MANAGE"}.intersection(tasks))
        for tasks in valid_tasks
    )
    total_raw_pages = len(pages)
    return FacebookPageConnectionDiagnostics(
        pages_show_list=permission_statuses["pages_show_list"],
        pages_read_engagement=permission_statuses["pages_read_engagement"],
        pages_manage_posts=permission_statuses["pages_manage_posts"],
        pages_read_user_content=permission_statuses["pages_read_user_content"],
        total_raw_pages=total_raw_pages,
        pages_with_valid_tasks=len(valid_tasks),
        pages_with_publish_tasks=pages_with_publish_tasks,
        pages_excluded_by_eligibility=total_raw_pages - pages_with_publish_tasks,
        verified_tasks=tuple(sorted({task for tasks in valid_tasks for task in tasks})),
        read_insights=permission_statuses["read_insights"],
    )


def _open_meta_request(request: Request, timeout: int):
    opener = build_opener(_NoRedirectHandler)
    return opener.open(request, timeout=timeout)


def _redact_oauth_url_for_logging(url: str) -> str:
    parsed = urlsplit(url)
    redacted_query = [
        (
            key,
            "[REDACTED]" if key.casefold() in SENSITIVE_OAUTH_QUERY_PARAMS else value,
        )
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
    ]
    return urlunsplit(
        (
            parsed.scheme,
            parsed.netloc,
            parsed.path,
            urlencode(redacted_query),
            parsed.fragment,
        )
    )


def backend_session_id_hash(session_id: str) -> str:
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest()


def get_backend_session_signing_key() -> str:
    session_signing_key = os.getenv("BACKEND_SESSION_SIGNING_KEY", "").strip()
    if len(session_signing_key.encode("utf-8")) < 32:
        raise FacebookOAuthError(
            "Backend session signing key must contain at least 32 bytes.", 503
        )
    return session_signing_key


def begin_facebook_login() -> tuple[str, str]:
    settings = get_facebook_oauth_settings()
    state = "{}.{}".format(int(time.time()), secrets.token_urlsafe(32))
    parameters = {
        "client_id": settings.app_id,
        "redirect_uri": settings.redirect_uri,
        "state": state,
        "response_type": "code",
    }
    if settings.login_config_id:
        parameters.update(
            {
                "config_id": settings.login_config_id,
                "override_default_response_type": "true",
            }
        )
    else:
        parameters["scope"] = "public_profile,pages_show_list"
    query = urlencode(parameters)
    url = "{}/{}/dialog/oauth?{}".format(
        META_LOGIN_BASE_URL,
        settings.graph_api_version,
        query,
    )
    return url, state


def _read_json_response(response) -> dict:
    try:
        body = bytearray()
        while len(body) <= MAX_FACEBOOK_OAUTH_RESPONSE_BYTES:
            chunk = response.read(min(8192, MAX_FACEBOOK_OAUTH_RESPONSE_BYTES + 1 - len(body)))
            if not chunk:
                break
            body.extend(chunk)
        if len(body) > MAX_FACEBOOK_OAUTH_RESPONSE_BYTES:
            raise FacebookOAuthError("Facebook returned an oversized authentication response.", 502)
        payload = json.loads(bytes(body).decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise FacebookOAuthError(
            "Facebook returned an unreadable authentication response."
        ) from None
    if not isinstance(payload, dict):
        raise FacebookOAuthError(
            "Facebook returned an unexpected authentication response."
        )
    return payload


def _exchange_authorization_code(
    code: str,
    settings: FacebookOAuthSettings,
    return_metadata: bool = False,
) -> str:
    query = urlencode(
        {
            "client_id": settings.app_id,
            "client_secret": settings.app_secret,
            "redirect_uri": settings.redirect_uri,
            "code": code,
        }
    )
    url = "{}/{}/oauth/access_token?{}".format(
        META_GRAPH_BASE_URL,
        settings.graph_api_version,
        query,
    )
    request = Request(
        url,
        headers={
            "Accept": "application/json",
        },
        method="GET",
    )
    try:
        with _open_meta_request(request, timeout=OAUTH_TIMEOUT_SECONDS) as response:
            payload = _read_json_response(response)
    except HTTPError as exc:
        error_url = exc.url if isinstance(exc.url, str) else request.full_url
        logger.warning(
            "Facebook OAuth code exchange failed: endpoint=%s http_status=%s",
            _redact_oauth_url_for_logging(error_url),
            exc.code,
        )
        exc.close()
        raise FacebookOAuthError(
            "Facebook authorization code exchange failed.", 401
        ) from None
    except (URLError, TimeoutError, OSError) as exc:
        error_url = getattr(exc, "url", request.full_url)
        if not isinstance(error_url, str):
            error_url = request.full_url
        logger.warning(
            "Facebook OAuth code exchange unavailable: endpoint=%s",
            _redact_oauth_url_for_logging(error_url),
        )
        raise FacebookOAuthError(
            "Facebook authorization service is temporarily unavailable.", 503
        ) from None
    access_token = payload.get("access_token")
    token_type = payload.get("token_type")
    if (
        not isinstance(access_token, str)
        or not access_token.strip()
        or not isinstance(token_type, str)
        or token_type.casefold() != "bearer"
    ):
        raise FacebookOAuthError(
            "Facebook did not return a valid user access token.", 401
        )
    metadata = {key: payload[key] for key in ("expires_in", "data_access_expiration_time", "data_access_expires_at") if key in payload}
    if return_metadata:
        return {"access_token": access_token, **metadata}
    return FacebookAccessToken(access_token, metadata)


def _get_facebook_profile(
    access_token: str,
    settings: FacebookOAuthSettings,
) -> FacebookProfile:
    url = "{}/{}/me?fields=id%2Cname".format(
        META_GRAPH_BASE_URL,
        settings.graph_api_version,
    )
    request = Request(
        url,
        headers={
            "Accept": "application/json",
            "Authorization": "Bearer " + access_token,
        },
        method="GET",
    )
    try:
        with _open_meta_request(request, timeout=OAUTH_TIMEOUT_SECONDS) as response:
            payload = _read_json_response(response)
    except HTTPError:
        raise FacebookOAuthError(
            "Facebook could not verify the authenticated user.", 401
        ) from None
    except (URLError, TimeoutError, OSError):
        raise FacebookOAuthError(
            "Facebook profile service is temporarily unavailable.", 503
        ) from None

    facebook_user_id = payload.get("id")
    user_name = payload.get("name")
    if (
        not isinstance(facebook_user_id, str)
        or not facebook_user_id.strip()
        or len(facebook_user_id) > 200
        or not isinstance(user_name, str)
        or not user_name.strip()
        or len(user_name.strip()) > 255
    ):
        raise FacebookOAuthError(
            "Facebook profile did not contain a valid user ID and name.", 401
        )
    return FacebookProfile(
        user_id="facebook:{}:{}".format(
            settings.app_id,
            facebook_user_id.strip(),
        ),
        user_name=user_name.strip(),
        authority=settings.app_id,
        subject=facebook_user_id.strip(),
    )


def _get_facebook_page_access_token(
    user_access_token: str,
    settings: FacebookOAuthSettings,
    configured_page_id: str,
) -> str:
    cursor = None
    seen_cursors = set()
    for _ in range(FACEBOOK_PAGE_ACCOUNTS_MAX_PAGES):
        parameters = {
            "fields": "id,access_token",
            "limit": str(FACEBOOK_PAGE_ACCOUNTS_PAGE_SIZE),
        }
        if cursor is not None:
            parameters["after"] = cursor
        url = "{}/{}/me/accounts?{}".format(
            META_GRAPH_BASE_URL,
            settings.graph_api_version,
            urlencode(parameters),
        )
        request = Request(
            url,
            headers={
                "Accept": "application/json",
                "Authorization": "Bearer " + user_access_token,
            },
            method="GET",
        )
        try:
            with _open_meta_request(request, timeout=OAUTH_TIMEOUT_SECONDS) as response:
                payload = _read_json_response(response)
        except HTTPError as exc:
            exc.close()
            raise FacebookOAuthError(
                "Facebook Page access is unavailable. Grant the required Page "
                "permissions and ensure this account can access the configured Page.",
                403,
            ) from None
        except (URLError, TimeoutError, OSError):
            raise FacebookOAuthError(
                "Facebook Page service is temporarily unavailable.", 503
            ) from None

        pages = payload.get("data")
        if not isinstance(pages, list):
            raise FacebookOAuthError(
                "Facebook returned an invalid Page list."
            ) from None
        for page in pages:
            if not isinstance(page, dict):
                raise FacebookOAuthError(
                    "Facebook returned an invalid Page list."
                ) from None
            page_id = page.get("id")
            if not isinstance(page_id, str) or not page_id.strip():
                raise FacebookOAuthError(
                    "Facebook returned an invalid Page list."
                ) from None
            if page_id.strip() == configured_page_id:
                page_access_token = page.get("access_token")
                if (
                    not isinstance(page_access_token, str)
                    or not page_access_token.strip()
                ):
                    raise FacebookOAuthError(
                        "Facebook Page access is unavailable. Grant the required "
                        "Page permissions and ensure this account can access the "
                        "configured Page.",
                        403,
                    )
                return page_access_token.strip()

        paging = payload.get("paging", {})
        if not isinstance(paging, dict):
            raise FacebookOAuthError(
                "Facebook returned invalid Page pagination data."
            ) from None
        cursors = paging.get("cursors", {})
        if not isinstance(cursors, dict):
            raise FacebookOAuthError(
                "Facebook returned invalid Page pagination data."
            ) from None
        next_cursor = cursors.get("after")
        next_page = paging.get("next")
        if next_page is not None and (
            not isinstance(next_page, str) or not next_page
        ):
            raise FacebookOAuthError(
                "Facebook returned invalid Page pagination data."
            ) from None
        has_next = next_page is not None
        if not has_next:
            raise FacebookOAuthError(
                "No access to the Facebook Page configured for this application. "
                "Grant the required Page permissions and ensure the Page is "
                "assigned to this account.",
                403,
            )
        if next_cursor is None:
            raise FacebookOAuthError(
                "Facebook returned invalid Page pagination data."
            ) from None
        if (
            not isinstance(next_cursor, str)
            or not next_cursor
            or len(next_cursor) > 4096
            or next_cursor in seen_cursors
        ):
            raise FacebookOAuthError(
                "Facebook returned invalid Page pagination data."
            ) from None
        seen_cursors.add(next_cursor)
        cursor = next_cursor

    raise FacebookOAuthError(
        "Facebook Page list exceeded the safe pagination limit."
    ) from None


def _complete_facebook_login(
    code: str | None,
    state: str | None,
    cookie_state: str | None,
) -> tuple[FacebookProfile, str, FacebookOAuthSettings]:
    if (
        not isinstance(state, str)
        or not isinstance(cookie_state, str)
        or len(state) > 256
        or not hmac.compare_digest(state, cookie_state)
    ):
        raise FacebookOAuthError("Facebook OAuth state validation failed.", 400)
    _, separator, nonce = state.partition(".")
    if not separator or len(nonce) < 32:
        raise FacebookOAuthError("Facebook OAuth state validation failed.", 400)
    try:
        issued_at = int(state.split(".", 1)[0])
    except ValueError:
        raise FacebookOAuthError("Facebook OAuth state validation failed.", 400) from None
    now = int(time.time())
    if issued_at > now or now - issued_at > OAUTH_STATE_TTL_SECONDS:
        raise FacebookOAuthError(
            "Facebook OAuth state has expired.", 400
        )
    if not isinstance(code, str) or not code.strip() or len(code) > 4096:
        raise FacebookOAuthError(
            "Facebook did not return a valid authorization code.", 400
        )
    settings = get_facebook_oauth_settings()
    access_token = _exchange_authorization_code(code, settings)
    profile = _get_facebook_profile(access_token, settings)
    return profile, access_token, settings


def complete_facebook_login(
    code: str | None,
    state: str | None,
    cookie_state: str | None,
) -> FacebookProfile:
    profile, _, _ = _complete_facebook_login(code, state, cookie_state)
    return profile


def complete_facebook_login_with_page(
    code: str | None,
    state: str | None,
    cookie_state: str | None,
    configured_page_id: str,
) -> tuple[FacebookProfile, str]:
    profile, user_access_token, settings = _complete_facebook_login(
        code,
        state,
        cookie_state,
    )
    page_access_token = _get_facebook_page_access_token(
        user_access_token,
        settings,
        configured_page_id,
    )
    return profile, page_access_token


def create_backend_session(
    profile: FacebookProfile,
    internal_user_id: str,
) -> tuple[str, str, str, int]:
    signing_key = get_backend_session_signing_key()
    csrf_token = secrets.token_urlsafe(32)
    session_id = secrets.token_urlsafe(32)
    now = int(time.time())
    expires_at = now + BACKEND_SESSION_TTL_SECONDS
    claims = {
        "iss": BACKEND_SESSION_ISSUER,
        "aud": BACKEND_SESSION_AUDIENCE,
        "sub": profile.user_id,
        "name": profile.user_name,
        "internal_user_id": internal_user_id,
        "csrf": csrf_token,
        "jti": session_id,
        "iat": now,
        "exp": expires_at,
    }
    token = jwt.encode(
        claims,
        signing_key,
        algorithm="HS256",
    )
    return token, csrf_token, session_id, expires_at


def decode_backend_session(token: str) -> BackendSession:
    signing_key = get_backend_session_signing_key()
    try:
        claims = jwt.decode(
            token,
            signing_key,
            algorithms=["HS256"],
            audience=BACKEND_SESSION_AUDIENCE,
            issuer=BACKEND_SESSION_ISSUER,
            options={
                "require": [
                    "aud",
                    "csrf",
                    "exp",
                    "iat",
                    "iss",
                    "jti",
                    "name",
                    "sub",
                ]
            },
        )
    except PyJWTError:
        raise InvalidBackendSession from None
    user_id = claims.get("sub")
    user_name = claims.get("name")
    csrf_token = claims.get("csrf")
    session_id = claims.get("jti")
    internal_user_id = claims.get("internal_user_id")
    try:
        if not isinstance(internal_user_id, str):
            raise ValueError
        canonical_internal_user_id = str(UUID(internal_user_id))
    except ValueError:
        raise InvalidBackendSession from None
    if (
        not isinstance(user_id, str)
        or not user_id.startswith("facebook:")
        or len(user_id) > 255
        or not isinstance(user_name, str)
        or not user_name.strip()
        or len(user_name.strip()) > 255
        or not isinstance(csrf_token, str)
        or not csrf_token
        or not isinstance(session_id, str)
        or len(session_id) < 32
        or len(session_id) > 256
    ):
        raise InvalidBackendSession
    return BackendSession(
        user_id=user_id,
        user_name=user_name.strip(),
        internal_user_id=canonical_internal_user_id,
        csrf_token=csrf_token,
        session_id=session_id,
    )
