import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Literal
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from instagram_credentials import (
    InstagramCredentialConfigurationError,
    validate_instagram_access_token_encryption_configuration,
)
from instagram_publishing import SUPPORTED_GRAPH_API_VERSIONS


INSTAGRAM_AUTHORIZE_URL = "https://www.facebook.com/dialog/oauth"
INSTAGRAM_GRAPH_BASE_URL = "https://graph.facebook.com"
INSTAGRAM_CONNECTION_SCOPE = "instagram_basic"
INSTAGRAM_REQUIRED_PERMISSIONS = (
    "instagram_basic",
    "instagram_content_publish",
    "instagram_manage_insights",
)
INSTAGRAM_CONNECTION_STATE_COOKIE = "__Host-instagram_connection_state"
OAUTH_TIMEOUT_SECONDS = 10
MAX_OAUTH_RESPONSE_BYTES = 65536
MAX_AUTHORIZATION_CODE_LENGTH = 4096
MAX_ACCESS_TOKEN_LENGTH = 8192
MAX_INSTAGRAM_ACCOUNT_PAGES = 20
MAX_INSTAGRAM_ACCOUNTS = 500
_NUMERIC_ID_PATTERN = re.compile(r"[0-9]{1,64}\Z")


class InstagramOAuthError(Exception):
    def __init__(self, message: str, status_code: int = 502):
        self.message = message
        self.status_code = status_code
        super().__init__(message)


@dataclass(frozen=True)
class InstagramOAuthSettings:
    app_id: str
    app_secret: str = field(repr=False)
    config_id: str
    redirect_uri: str
    graph_api_version: str
    token_expiry_kind: Literal["finite", "never"]


@dataclass(frozen=True)
class InstagramAuthorizedAccount:
    instagram_user_id: str
    username: str
    account_type: str
    access_token: str = field(repr=False)
    token_expires_at: datetime
    granted_permissions: tuple[str, ...]


@dataclass(frozen=True)
class InstagramAssignedAccount:
    instagram_user_id: str
    username: str


@dataclass(frozen=True)
class InstagramTokenVerification:
    app_id: str
    granted_permissions: tuple[str, ...]
    token_expiry_kind: Literal["finite", "never", "unknown"]
    token_expires_at: datetime | None


@dataclass(frozen=True)
class InstagramUnifiedLoginAuthorization:
    access_token: str = field(repr=False)
    client_business_id: str
    accounts: tuple[InstagramAssignedAccount, ...]
    granted_permissions: tuple[str, ...]
    token_expiry_kind: Literal["finite", "never"]
    token_expires_at: datetime | None


class _NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, *args: object, **kwargs: object) -> None:
        del args, kwargs
        return None


def _open_instagram_request(request: Request):
    return build_opener(_NoRedirectHandler()).open(
        request,
        timeout=OAUTH_TIMEOUT_SECONDS,
    )


def get_instagram_oauth_settings() -> InstagramOAuthSettings:
    app_id = os.getenv("INSTAGRAM_UNIFIED_LOGIN_APP_ID", "").strip()
    app_secret = os.getenv("INSTAGRAM_UNIFIED_LOGIN_APP_SECRET", "").strip()
    config_id = os.getenv("INSTAGRAM_UNIFIED_LOGIN_CONFIG_ID", "").strip()
    redirect_uri = os.getenv("INSTAGRAM_UNIFIED_LOGIN_REDIRECT_URI", "").strip()
    graph_api_version = os.getenv("INSTAGRAM_GRAPH_API_VERSION", "").strip()
    token_expiry_kind = os.getenv(
        "INSTAGRAM_UNIFIED_LOGIN_TOKEN_EXPIRY_KIND", ""
    ).strip()
    if not all(
        (
            app_id,
            app_secret,
            config_id,
            redirect_uri,
            graph_api_version,
            token_expiry_kind,
        )
    ):
        raise InstagramOAuthError("Instagram OAuth is not configured.", 503)
    if token_expiry_kind == "finite":
        configured_expiry_kind: Literal["finite", "never"] = "finite"
    elif token_expiry_kind == "never":
        configured_expiry_kind = "never"
    else:
        raise InstagramOAuthError(
            "Instagram OAuth configuration is invalid.",
            503,
        )
    if (
        not _NUMERIC_ID_PATTERN.fullmatch(app_id)
        or not _NUMERIC_ID_PATTERN.fullmatch(config_id)
        or len(app_secret) > 512
        or any(ord(character) < 32 for character in app_secret)
        or graph_api_version not in SUPPORTED_GRAPH_API_VERSIONS
    ):
        raise InstagramOAuthError("Instagram OAuth configuration is invalid.", 503)

    try:
        parsed_redirect = urlsplit(redirect_uri)
        parsed_redirect.port
        validate_instagram_access_token_encryption_configuration()
    except ValueError:
        raise InstagramOAuthError(
            "Instagram OAuth configuration is invalid.",
            503,
        ) from None
    except InstagramCredentialConfigurationError:
        raise InstagramOAuthError(
            "Instagram account encryption is not configured.",
            503,
        ) from None
    if (
        parsed_redirect.scheme != "https"
        or not parsed_redirect.hostname
        or parsed_redirect.username is not None
        or parsed_redirect.password is not None
        or parsed_redirect.query
        or parsed_redirect.fragment
        or any(ord(character) < 32 for character in redirect_uri)
    ):
        raise InstagramOAuthError(
            "Instagram OAuth redirect URI must be a fixed HTTPS URL.",
            503,
        )
    return InstagramOAuthSettings(
        app_id=app_id,
        app_secret=app_secret,
        config_id=config_id,
        redirect_uri=redirect_uri,
        graph_api_version=graph_api_version,
        token_expiry_kind=configured_expiry_kind,
    )


def begin_instagram_login(
    state: str,
    settings: InstagramOAuthSettings | None = None,
) -> str:
    if (
        not isinstance(state, str)
        or not state
        or len(state) > 256
        or any(ord(character) < 32 for character in state)
    ):
        raise InstagramOAuthError("Instagram connection state is invalid.", 400)
    settings = settings or get_instagram_oauth_settings()
    query = urlencode(
        {
            "client_id": settings.app_id,
            "config_id": settings.config_id,
            "redirect_uri": settings.redirect_uri,
            "response_type": "code",
            "state": state,
            "override_default_response_type": "true",
            "display": "popup",
            "prompt": "login",
        }
    )
    return INSTAGRAM_AUTHORIZE_URL + "?" + query


def _request_json(request: Request) -> dict[str, object]:
    try:
        with _open_instagram_request(request) as response:
            body = response.read(MAX_OAUTH_RESPONSE_BYTES + 1)
    except HTTPError as exc:
        exc.close()
        raise InstagramOAuthError(
            "Instagram authorization could not be completed."
        ) from None
    except (URLError, TimeoutError, OSError):
        raise InstagramOAuthError(
            "Meta is temporarily unavailable.",
            503,
        ) from None
    if len(body) > MAX_OAUTH_RESPONSE_BYTES:
        raise InstagramOAuthError(
            "Meta returned an invalid authorization response."
        )
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise InstagramOAuthError(
            "Meta returned an invalid authorization response."
        ) from None
    if not isinstance(payload, dict) or "error" in payload:
        raise InstagramOAuthError(
            "Meta returned an invalid authorization response."
        )
    return payload


def _validate_numeric_id(value: object, label: str) -> str:
    if not isinstance(value, str) or not _NUMERIC_ID_PATTERN.fullmatch(value):
        raise InstagramOAuthError(
            "Meta returned an invalid {}.".format(label)
        )
    return value


def _graph_url(
    settings: InstagramOAuthSettings,
    path: str,
    parameters: dict[str, str] | None = None,
) -> str:
    url = "{}/{}/{}".format(
        INSTAGRAM_GRAPH_BASE_URL,
        settings.graph_api_version,
        path.lstrip("/"),
    )
    if parameters:
        url += "?" + urlencode(parameters)
    return url


def _graph_get(
    path: str,
    access_token: str,
    settings: InstagramOAuthSettings,
    parameters: dict[str, str] | None = None,
) -> dict[str, object]:
    request = Request(
        _graph_url(settings, path, parameters),
        headers={
            "Accept": "application/json",
            "Authorization": "Bearer " + access_token,
        },
        method="GET",
    )
    return _request_json(request)


def _validate_access_token(value: object) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or len(value) > MAX_ACCESS_TOKEN_LENGTH
        or any(ord(character) < 33 for character in value)
    ):
        raise InstagramOAuthError(
            "Meta returned an invalid access token."
        )
    return value


def exchange_instagram_authorization_code(
    code: str,
    settings: InstagramOAuthSettings | None = None,
) -> str:
    settings = settings or get_instagram_oauth_settings()
    if (
        not isinstance(code, str)
        or not code
        or code != code.strip()
        or len(code) > MAX_AUTHORIZATION_CODE_LENGTH
        or any(ord(character) < 33 for character in code)
    ):
        raise InstagramOAuthError(
            "Meta did not return a valid authorization code.",
            400,
        )

    response = _request_json(
        Request(
            _graph_url(
                settings,
                "oauth/access_token",
                {
                    "client_id": settings.app_id,
                    "client_secret": settings.app_secret,
                    "redirect_uri": settings.redirect_uri,
                    "code": code,
                },
            ),
            headers={"Accept": "application/json"},
            method="GET",
        )
    )
    access_token = _validate_access_token(response.get("access_token"))
    token_type = response.get("token_type")
    if not isinstance(token_type, str) or token_type.casefold() != "bearer":
        raise InstagramOAuthError(
            "Meta returned an unsupported access token type."
        )
    if "expires_in" in response:
        expires_in = response["expires_in"]
        if (
            isinstance(expires_in, bool)
            or not isinstance(expires_in, int)
            or expires_in < 0
        ):
            raise InstagramOAuthError(
                "Meta returned invalid token expiry information."
            )
    return access_token


def _debug_token_expiry(
    data: dict[str, object],
    settings: InstagramOAuthSettings,
    now: datetime,
) -> tuple[Literal["finite", "never", "unknown"], datetime | None]:
    expires_at = data.get("expires_at")
    if isinstance(expires_at, bool) or not isinstance(expires_at, int):
        return "unknown", None
    if expires_at == 0:
        if settings.token_expiry_kind == "never":
            return "never", None
        return "unknown", None
    if expires_at < 0:
        return "unknown", None
    try:
        expiry = datetime.fromtimestamp(expires_at, timezone.utc)
    except (OverflowError, OSError, ValueError):
        return "unknown", None
    if expiry <= now or settings.token_expiry_kind != "finite":
        return "unknown", None
    return "finite", expiry


def verify_instagram_access_token(
    access_token: str,
    settings: InstagramOAuthSettings | None = None,
    now: datetime | None = None,
) -> InstagramTokenVerification:
    settings = settings or get_instagram_oauth_settings()
    access_token = _validate_access_token(access_token)
    app_access_token = settings.app_id + "|" + settings.app_secret
    response = _request_json(
        Request(
            _graph_url(
                settings,
                "debug_token",
                {
                    "input_token": access_token,
                    "access_token": app_access_token,
                },
            ),
            headers={"Accept": "application/json"},
            method="GET",
        )
    )
    data = response.get("data")
    if not isinstance(data, dict):
        raise InstagramOAuthError(
            "Meta could not verify the Instagram access token."
        )
    if data.get("is_valid") is not True:
        raise InstagramOAuthError(
            "Meta could not verify the Instagram access token."
        )
    if data.get("type") != "SYSTEM_USER":
        raise InstagramOAuthError(
            "Meta returned an unsupported Instagram token type."
        )
    token_app_id = data.get("app_id")
    if isinstance(token_app_id, bool) or not isinstance(token_app_id, (str, int)):
        raise InstagramOAuthError(
            "Meta returned an invalid token application ID."
        )
    if str(token_app_id) != settings.app_id:
        raise InstagramOAuthError(
            "The Instagram access token belongs to a different application."
        )

    scopes = data.get("scopes")
    if (
        not isinstance(scopes, list)
        or any(
            not isinstance(scope, str)
            or not scope
            or scope != scope.strip()
            or any(ord(character) < 32 for character in scope)
            for scope in scopes
        )
    ):
        raise InstagramOAuthError(
            "Meta returned incomplete Instagram permission information."
        )
    verified_scopes = tuple(
        sorted(set(scopes).intersection(INSTAGRAM_REQUIRED_PERMISSIONS))
    )
    if set(verified_scopes) != set(INSTAGRAM_REQUIRED_PERMISSIONS):
        raise InstagramOAuthError(
            "The Instagram access token is missing required permissions.",
            403,
        )

    current_time = now or datetime.now(timezone.utc)
    if current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=timezone.utc)
    else:
        current_time = current_time.astimezone(timezone.utc)
    expiry_kind, expires_at = _debug_token_expiry(
        data,
        settings,
        current_time,
    )
    if expiry_kind == "unknown":
        raise InstagramOAuthError(
            "Meta returned incomplete Instagram token expiry information."
        )
    return InstagramTokenVerification(
        app_id=settings.app_id,
        granted_permissions=verified_scopes,
        token_expiry_kind=expiry_kind,
        token_expires_at=expires_at,
    )


def discover_instagram_client_business_id(
    access_token: str,
    settings: InstagramOAuthSettings | None = None,
) -> str:
    settings = settings or get_instagram_oauth_settings()
    access_token = _validate_access_token(access_token)
    response = _graph_get(
        "me",
        access_token,
        settings,
        {"fields": "client_business_id"},
    )
    return _validate_numeric_id(
        response.get("client_business_id"),
        "client business ID",
    )


def _after_cursor_from_next_url(
    next_url: object,
    settings: InstagramOAuthSettings,
) -> str:
    if (
        not isinstance(next_url, str)
        or not next_url
        or len(next_url) > 4096
        or any(ord(character) < 33 or ord(character) == 127 for character in next_url)
    ):
        raise InstagramOAuthError(
            "Meta returned an invalid Instagram account page."
        )
    try:
        parsed = urlsplit(next_url)
        port = parsed.port
    except ValueError:
        raise InstagramOAuthError(
            "Meta returned an invalid Instagram account page."
        ) from None
    expected_path = "/{}/me/assigned_instagram_accounts".format(
        settings.graph_api_version
    )
    if (
        parsed.scheme != "https"
        or parsed.hostname != "graph.facebook.com"
        or port not in (None, 443)
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path != expected_path
        or parsed.fragment
    ):
        raise InstagramOAuthError(
            "Meta returned an unsafe Instagram account page."
        )
    query = parse_qs(parsed.query, keep_blank_values=True)
    cursors = query.get("after", [])
    if (
        len(cursors) != 1
        or not cursors[0]
        or len(cursors[0]) > 2048
        or any(ord(character) < 33 for character in cursors[0])
    ):
        raise InstagramOAuthError(
            "Meta returned an invalid Instagram account cursor."
        )
    return cursors[0]


def _parse_assigned_account(value: object) -> InstagramAssignedAccount:
    if not isinstance(value, dict):
        raise InstagramOAuthError(
            "Meta returned an invalid Instagram account."
        )
    instagram_user_id = _validate_numeric_id(
        value.get("id"),
        "Instagram account ID",
    )
    username = value.get("username")
    if (
        not isinstance(username, str)
        or not username
        or username != username.strip()
        or len(username) > 255
        or any(ord(character) < 32 for character in username)
    ):
        raise InstagramOAuthError(
            "Meta returned an invalid Instagram account."
        )
    return InstagramAssignedAccount(
        instagram_user_id=instagram_user_id,
        username=username,
    )


def discover_assigned_instagram_accounts(
    access_token: str,
    settings: InstagramOAuthSettings | None = None,
) -> tuple[InstagramAssignedAccount, ...]:
    settings = settings or get_instagram_oauth_settings()
    access_token = _validate_access_token(access_token)
    accounts: list[InstagramAssignedAccount] = []
    seen_account_ids: set[str] = set()
    seen_cursors: set[str] = set()
    after: str | None = None

    for _ in range(MAX_INSTAGRAM_ACCOUNT_PAGES):
        parameters = {"fields": "id,username"}
        if after is not None:
            parameters["after"] = after
        response = _graph_get(
            "me/assigned_instagram_accounts",
            access_token,
            settings,
            parameters,
        )
        data = response.get("data")
        if not isinstance(data, list):
            raise InstagramOAuthError(
                "Meta returned an invalid Instagram account list."
            )
        for item in data:
            account = _parse_assigned_account(item)
            if account.instagram_user_id in seen_account_ids:
                raise InstagramOAuthError(
                    "Meta returned a duplicate Instagram account."
                )
            seen_account_ids.add(account.instagram_user_id)
            accounts.append(account)
            if len(accounts) > MAX_INSTAGRAM_ACCOUNTS:
                raise InstagramOAuthError(
                    "Meta returned too many Instagram accounts."
                )

        paging = response.get("paging", {})
        if not isinstance(paging, dict):
            raise InstagramOAuthError(
                "Meta returned invalid Instagram account pagination."
            )
        next_url = paging.get("next")
        if next_url is None:
            break
        after = _after_cursor_from_next_url(next_url, settings)
        if after in seen_cursors:
            raise InstagramOAuthError(
                "Meta returned a repeated Instagram account cursor."
            )
        seen_cursors.add(after)
    else:
        raise InstagramOAuthError(
            "Instagram account discovery exceeded the page limit."
        )

    if not accounts:
        raise InstagramOAuthError(
            "No Instagram professional accounts were assigned to this connection.",
            403,
        )
    return tuple(accounts)


def complete_instagram_unified_login(
    code: str,
    settings: InstagramOAuthSettings | None = None,
    now: datetime | None = None,
) -> InstagramUnifiedLoginAuthorization:
    settings = settings or get_instagram_oauth_settings()
    access_token = exchange_instagram_authorization_code(code, settings)
    verification = verify_instagram_access_token(
        access_token,
        settings,
        now=now,
    )
    client_business_id = discover_instagram_client_business_id(
        access_token,
        settings,
    )
    accounts = discover_assigned_instagram_accounts(
        access_token,
        settings,
    )
    return InstagramUnifiedLoginAuthorization(
        access_token=access_token,
        client_business_id=client_business_id,
        accounts=accounts,
        granted_permissions=verification.granted_permissions,
        token_expiry_kind=verification.token_expiry_kind,
        token_expires_at=verification.token_expires_at,
    )


def complete_instagram_authorization(
    code: str,
    settings: InstagramOAuthSettings | None = None,
    now: datetime | None = None,
) -> InstagramAuthorizedAccount:
    del code, settings, now
    raise InstagramOAuthError(
        "Instagram account connection is not yet available.",
        503,
    )
