import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from dataclasses import dataclass
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

import jwt
from jwt.exceptions import PyJWTError

from facebook_publishing import SUPPORTED_GRAPH_API_VERSIONS


META_GRAPH_BASE_URL = "https://graph.facebook.com"
META_LOGIN_BASE_URL = "https://www.facebook.com"
OAUTH_TIMEOUT_SECONDS = 10
OAUTH_STATE_TTL_SECONDS = 600
BACKEND_SESSION_TTL_SECONDS = 3600
OAUTH_STATE_COOKIE = "__Host-facebook_oauth_state"
OAUTH_STATE_COOKIE_PATH = "/"
BACKEND_SESSION_COOKIE = "__Host-backend_session"
BACKEND_CSRF_COOKIE = "__Host-backend_csrf"
BACKEND_SESSION_ISSUER = "socialmedia-backend"
BACKEND_SESSION_AUDIENCE = "socialmedia-api"
SAFE_HTTP_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
SENSITIVE_OAUTH_QUERY_PARAMS = frozenset(
    {"access_token", "client_secret", "code", "fb_exchange_token"}
)
logger = logging.getLogger(__name__)


class FacebookOAuthError(Exception):
    def __init__(self, message: str, status_code: int = 502):
        self.message = message
        self.status_code = status_code
        super().__init__(message)


class InvalidBackendSession(Exception):
    pass


class _NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


@dataclass(frozen=True)
class FacebookOAuthSettings:
    app_id: str
    app_secret: str
    redirect_uri: str
    graph_api_version: str


@dataclass(frozen=True)
class FacebookProfile:
    user_id: str
    user_name: str


@dataclass(frozen=True)
class BackendSession:
    user_id: str
    user_name: str
    csrf_token: str
    session_id: str


def get_facebook_oauth_settings() -> FacebookOAuthSettings:
    app_id = os.getenv("FACEBOOK_APP_ID", "").strip()
    app_secret = os.getenv("FACEBOOK_APP_SECRET", "").strip()
    redirect_uri = os.getenv("FACEBOOK_OAUTH_REDIRECT_URI", "").strip()
    graph_api_version = os.getenv("FACEBOOK_GRAPH_API_VERSION", "").strip()
    get_backend_session_signing_key()
    if not all((app_id, app_secret, redirect_uri, graph_api_version)):
        raise FacebookOAuthError("Facebook Login is not configured.", 503)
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
    query = urlencode(
        {
            "client_id": settings.app_id,
            "redirect_uri": settings.redirect_uri,
            "state": state,
            "response_type": "code",
            "scope": "public_profile",
        }
    )
    url = "{}/{}/dialog/oauth?{}".format(
        META_LOGIN_BASE_URL,
        settings.graph_api_version,
        query,
    )
    return url, state


def _read_json_response(response) -> dict:
    try:
        payload = json.loads(response.read().decode("utf-8"))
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
    return access_token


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
    )


def complete_facebook_login(
    code: str | None,
    state: str | None,
    cookie_state: str | None,
) -> FacebookProfile:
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
    return _get_facebook_profile(access_token, settings)


def create_backend_session(
    profile: FacebookProfile,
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
        csrf_token=csrf_token,
        session_id=session_id,
    )
