import ipaddress
import json
import os
import re
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request, urlopen

from dotenv import dotenv_values


GRAPH_API_BASE_URL = "https://graph.facebook.com"
ENV_FILE = Path(__file__).resolve().with_name(".env")
SUPPORTED_GRAPH_API_VERSIONS = frozenset({"v27.0"})
CONTAINER_POLL_ATTEMPTS = 30
CONTAINER_POLL_INTERVAL_SECONDS = 2
REQUEST_TIMEOUT_SECONDS = 30
URL_PATTERN = re.compile(r"https?://[^\s\"']+", re.IGNORECASE)


class InstagramConfigurationError(Exception):
    pass


class InstagramInputError(Exception):
    pass


class InstagramPublishingError(Exception):
    def __init__(self, message: str):
        self.message = message
        super().__init__(message)


class InstagramTransportError(InstagramPublishingError):
    def __init__(self, operation: str):
        self.operation = operation
        super().__init__("Unable to reach Instagram Graph API.")


class InstagramContainerStatusError(InstagramPublishingError):
    def __init__(
        self,
        status_code: str | None,
        status: str | None,
        access_token: str,
    ):
        self.container_status_code = status_code
        self.container_status = (
            _redact_message(status, access_token) if status is not None else None
        )
        details = []
        if status_code is not None:
            details.append("status_code={}".format(status_code))
        if self.container_status is not None:
            details.append("status={}".format(self.container_status))
        message = "Instagram media container is not publishable."
        if details:
            message += " " + "; ".join(details)
        super().__init__(message)


class InstagramGraphAPIError(InstagramPublishingError):
    def __init__(
        self,
        http_status: int,
        message: str,
        error_type: str | None = None,
        error_code: int | None = None,
        error_subcode: int | None = None,
        operation: str = "request",
    ):
        self.http_status = http_status
        self.error_type = error_type
        self.error_code = error_code
        self.error_subcode = error_subcode
        self.operation = operation
        super().__init__(message)


def get_instagram_credentials() -> tuple[str, str]:
    values = dotenv_values(ENV_FILE, interpolate=False) if ENV_FILE.is_file() else {}
    access_token = os.getenv("INSTAGRAM_ACCESS_TOKEN") or values.get("INSTAGRAM_ACCESS_TOKEN")
    instagram_user_id = os.getenv("INSTAGRAM_USER_ID") or values.get("INSTAGRAM_USER_ID")
    if not access_token or not access_token.strip():
        raise InstagramConfigurationError(
            "INSTAGRAM_ACCESS_TOKEN is missing or empty."
        )
    if not instagram_user_id or not instagram_user_id.strip():
        raise InstagramConfigurationError(
            "INSTAGRAM_USER_ID is missing or empty."
        )
    return access_token.strip(), instagram_user_id.strip()


def get_instagram_graph_api_version() -> str:
    values = dotenv_values(ENV_FILE, interpolate=False) if ENV_FILE.is_file() else {}
    version = os.getenv("INSTAGRAM_GRAPH_API_VERSION") or values.get("INSTAGRAM_GRAPH_API_VERSION")
    if not version or not version.strip():
        raise InstagramConfigurationError(
            "INSTAGRAM_GRAPH_API_VERSION is missing."
        )
    version = version.strip()
    if version not in SUPPORTED_GRAPH_API_VERSIONS:
        raise InstagramConfigurationError(
            "INSTAGRAM_GRAPH_API_VERSION is unsupported; configure a supported version."
        )
    return version


def get_instagram_publish_api_key() -> str:
    values = dotenv_values(ENV_FILE, interpolate=False) if ENV_FILE.is_file() else {}
    publish_api_key = os.getenv("INSTAGRAM_PUBLISH_API_KEY") or values.get("INSTAGRAM_PUBLISH_API_KEY")
    if not publish_api_key or not publish_api_key.strip():
        raise InstagramConfigurationError(
            "Instagram publishing authorization is not configured."
        )
    return publish_api_key.strip()


def get_instagram_reconciliation_api_key() -> str:
    values = dotenv_values(ENV_FILE, interpolate=False) if ENV_FILE.is_file() else {}
    api_key = os.getenv("INSTAGRAM_RECONCILIATION_API_KEY") or values.get("INSTAGRAM_RECONCILIATION_API_KEY")
    if not api_key or not api_key.strip():
        raise InstagramConfigurationError(
            "Operator reconciliation authorization is not configured."
        )
    return api_key.strip()


def validate_public_image_url(image_url: str | None) -> None:
    validate_public_media_url(image_url, "image")


def validate_public_video_url(video_url: str | None) -> None:
    validate_public_media_url(video_url, "video")


def validate_public_media_url(
    media_url: str | None,
    media_type: str,
) -> None:
    if not media_url:
        expected = "video" if media_type in {"video", "reel"} else "image"
        raise InstagramInputError(
            "A {} URL is required for Instagram publishing.".format(expected)
        )

    parsed = None
    try:
        parsed = urlsplit(media_url)
        hostname = parsed.hostname
    except ValueError:
        hostname = None

    if (
        parsed is None
        or parsed.scheme.lower() != "https"
        or not hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
    ):
        raise InstagramInputError(
            "Use a public HTTPS media URL that Instagram can fetch."
        )

    normalized_host = hostname.rstrip(".").lower()
    if (
        normalized_host == "localhost"
        or normalized_host.endswith((".localhost", ".local", ".internal", ".test"))
    ):
        raise InstagramInputError(
            "Use a public HTTPS media URL that Instagram can fetch."
        )

    try:
        address = ipaddress.ip_address(normalized_host)
    except ValueError:
        address = None
    if address is not None and not address.is_global:
        raise InstagramInputError(
            "Use a public HTTPS media URL that Instagram can fetch."
        )
    suffix = Path(parsed.path).suffix.casefold()
    if media_type == "image" and suffix and suffix not in {".jpg", ".jpeg"}:
        raise InstagramInputError("Instagram image publishing requires a JPEG URL.")
    if media_type in {"video", "reel"} and suffix and suffix != ".mp4":
        raise InstagramInputError("Instagram video publishing requires an MP4 URL.")


def _redact_message(message: object, access_token: str) -> str:
    text = str(message).replace(access_token, "[REDACTED]")
    return URL_PATTERN.sub("[REDACTED_URL]", text)


def _raise_graph_error(
    payload: object,
    http_status: int,
    access_token: str,
    operation: str = "request",
) -> None:
    error = payload.get("error") if isinstance(payload, dict) else None
    if not isinstance(error, dict):
        raise InstagramGraphAPIError(
            http_status,
            "Instagram Graph API returned an unreadable error response.",
            operation=operation,
        )

    message = _redact_message(
        error.get("message") or "Instagram Graph API request failed.",
        access_token,
    )
    error_type = error.get("type")
    error_code = error.get("code")
    error_subcode = error.get("error_subcode")
    raise InstagramGraphAPIError(
        http_status=http_status,
        message=message,
        error_type=_redact_message(error_type, access_token)
        if error_type is not None
        else None,
        error_code=error_code if isinstance(error_code, int) else None,
        error_subcode=error_subcode if isinstance(error_subcode, int) else None,
        operation=operation,
    )


def _graph_request(
    method: str,
    endpoint: str,
    access_token: str,
    graph_api_version: str,
    params: dict[str, str] | None = None,
    form: dict[str, str] | None = None,
    operation: str = "request",
) -> dict:
    if graph_api_version not in SUPPORTED_GRAPH_API_VERSIONS:
        raise InstagramConfigurationError(
            "INSTAGRAM_GRAPH_API_VERSION is unsupported; configure a supported version."
        )
    url = "{}/{}/{}".format(
        GRAPH_API_BASE_URL,
        graph_api_version,
        endpoint.lstrip("/"),
    )
    if params:
        url += "?" + urlencode(params)
    body = urlencode(form).encode("utf-8") if form is not None else None
    headers = {
        "Accept": "application/json",
        "Authorization": "Bearer " + access_token,
    }
    if body is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    request = Request(url, data=body, headers=headers, method=method)

    try:
        with urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            http_status = response.status
            response_body = response.read()
    except HTTPError as exc:
        try:
            payload = json.loads(exc.read().decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise InstagramGraphAPIError(
                exc.code,
                "Instagram Graph API returned an unreadable error response.",
            ) from None
        _raise_graph_error(payload, exc.code, access_token, operation)
    except (URLError, TimeoutError, OSError):
        raise InstagramTransportError(operation) from None

    try:
        payload = json.loads(response_body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise InstagramGraphAPIError(
            http_status,
            "Instagram Graph API returned an unreadable response.",
        ) from None
    if isinstance(payload, dict) and "error" in payload:
        _raise_graph_error(payload, http_status, access_token, operation)
    if not isinstance(payload, dict):
        raise InstagramGraphAPIError(
            http_status,
            "Instagram Graph API returned an unexpected response.",
        )
    return payload


def create_image_container(
    access_token: str,
    instagram_user_id: str,
    image_url: str,
    caption: str,
    graph_api_version: str,
) -> str:
    user_id = quote(instagram_user_id, safe="")
    result = _graph_request(
        "POST",
        "/{}/media".format(user_id),
        access_token,
        graph_api_version,
        form={"image_url": image_url, "caption": caption},
        operation="container_creation",
    )
    container_id = result.get("id")
    if not isinstance(container_id, str) or not container_id:
        raise InstagramPublishingError(
            "Instagram did not return a media container ID."
        )
    return container_id


def create_video_container(
    access_token: str,
    instagram_user_id: str,
    video_url: str,
    caption: str,
    media_type: str,
    graph_api_version: str,
) -> str:
    if media_type not in {"video", "reel"}:
        raise InstagramInputError("Unsupported Instagram video media type.")
    validate_public_video_url(video_url)
    user_id = quote(instagram_user_id, safe="")
    form = {
        "video_url": video_url,
        "caption": caption,
        "media_type": "REELS",
        "share_to_feed": "true" if media_type == "video" else "false",
    }
    result = _graph_request(
        "POST",
        "/{}/media".format(user_id),
        access_token,
        graph_api_version,
        form=form,
        operation="container_creation",
    )
    container_id = result.get("id")
    if not isinstance(container_id, str) or not container_id:
        raise InstagramPublishingError(
            "Instagram did not return a video media container ID."
        )
    return container_id


def get_video_container_status(access_token: str, container_id: str, version: str) -> str:
    result = _graph_request(
        "GET", "/" + quote(container_id, safe=""), access_token, version,
        params={"fields": "id,status_code"}, operation="container_status",
    )
    if result.get("id") != container_id:
        raise InstagramPublishingError("Unexpected Instagram video container.")
    return result.get("status_code")


def verify_saved_container_owner(
    access_token: str, container_id: str, account_id: str, graph_api_version: str
) -> None:
    # A business token can access several accounts. Read access alone is
    # insufficient evidence that this particular container belongs to one.
    result = _graph_request(
        "GET", "/{}".format(quote(container_id, safe="")), access_token,
        graph_api_version, params={"fields": "id,owner"}, operation="container_status",
    )
    owner = result.get("owner")
    if result.get("id") != container_id or not isinstance(owner, dict) or owner.get("id") != account_id:
        raise InstagramPublishingError("Saved Instagram container ownership could not be verified.")


def wait_for_container(
    access_token: str,
    container_id: str,
    graph_api_version: str,
    poll_attempts: int | None = None,
    poll_interval_seconds: int | None = None,
) -> None:
    encoded_id = quote(container_id, safe="")
    attempts = poll_attempts or CONTAINER_POLL_ATTEMPTS
    interval_seconds = poll_interval_seconds or CONTAINER_POLL_INTERVAL_SECONDS
    for attempt in range(attempts):
        result = _graph_request(
            "GET",
            "/{}".format(encoded_id),
            access_token,
            graph_api_version,
            params={"fields": "status_code,status"},
            operation="container_status",
        )
        status_code = result.get("status_code")
        if status_code == "FINISHED":
            return
        if status_code in {"ERROR", "EXPIRED", "PUBLISHED"}:
            status = result.get("status")
            raise InstagramContainerStatusError(
                status_code,
                status if isinstance(status, str) else None,
                access_token,
            )
        if status_code != "IN_PROGRESS":
            status = result.get("status")
            raise InstagramContainerStatusError(
                status_code if isinstance(status_code, str) else None,
                status if isinstance(status, str) else None,
                access_token,
            )
        if attempt + 1 < attempts:
            time.sleep(interval_seconds)

    raise InstagramPublishingError(
        "Instagram media container processing timed out."
    )


def publish_container(
    access_token: str,
    instagram_user_id: str,
    container_id: str,
    graph_api_version: str,
) -> str:
    user_id = quote(instagram_user_id, safe="")
    result = _graph_request(
        "POST",
        "/{}/media_publish".format(user_id),
        access_token,
        graph_api_version,
        form={"creation_id": container_id},
        operation="publish",
    )
    media_id = result.get("id")
    if not isinstance(media_id, str) or not media_id:
        raise InstagramPublishingError("Instagram did not return a media ID.")
    return media_id


def get_media_permalink(
    access_token: str,
    media_id: str,
    graph_api_version: str,
) -> str:
    encoded_id = quote(media_id, safe="")
    result = _graph_request(
        "GET",
        "/{}".format(encoded_id),
        access_token,
        graph_api_version,
        params={"fields": "id,permalink"},
        operation="permalink",
    )
    permalink = result.get("permalink")
    if not isinstance(permalink, str) or not permalink:
        raise InstagramPublishingError(
            "Instagram did not return a media permalink."
        )
    return permalink


def get_reconciliation_media(
    access_token: str, media_id: str, graph_api_version: str, *, reel: bool = False
) -> dict:
    return _graph_request(
        "GET",
        "/{}".format(quote(media_id, safe="")),
        access_token,
        graph_api_version,
        params={"fields": "id,owner,media_type,timestamp,permalink" + (",media_product_type" if reel else "")},
        operation="reconciliation",
    )


def get_account_media(
    access_token: str,
    instagram_user_id: str,
    graph_api_version: str,
    *,
    reel: bool = False,
) -> list[dict]:
    user_id = quote(instagram_user_id, safe="")
    result = _graph_request(
        "GET",
        "/{}/media".format(user_id),
        access_token,
        graph_api_version,
        params={
            "fields": "id,owner,media_type,caption,timestamp,permalink" + (",media_product_type" if reel else ""),
            "limit": "100",
        },
        operation="reconciliation",
    )
    media_items = result.get("data")
    if not isinstance(media_items, list) or not all(
        isinstance(item, dict) for item in media_items
    ):
        raise InstagramPublishingError(
            "Instagram returned an invalid account media list."
        )
    return media_items
