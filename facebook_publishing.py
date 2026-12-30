import ipaddress
import json
import os
import re
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request, urlopen

from dotenv import dotenv_values


GRAPH_API_BASE_URL = "https://graph.facebook.com"
GRAPH_VIDEO_API_BASE_URL = "https://graph-video.facebook.com"
ENV_FILE = Path(__file__).resolve().with_name(".env")
SUPPORTED_GRAPH_API_VERSIONS = frozenset({"v27.0"})
REQUEST_TIMEOUT_SECONDS = 30
URL_PATTERN = re.compile(r"https?://[^\s\"']+", re.IGNORECASE)


class FacebookConfigurationError(Exception):
    pass


class FacebookInputError(Exception):
    pass


class FacebookPublishingError(Exception):
    def __init__(self, message: str):
        self.message = message
        super().__init__(message)


class FacebookTransportError(FacebookPublishingError):
    def __init__(self, operation: str):
        self.operation = operation
        super().__init__("Unable to reach Facebook Graph API.")


class FacebookGraphAPIError(FacebookPublishingError):
    def __init__(
        self,
        http_status: int,
        message: str,
        error_type: str | None = None,
        error_code: int | None = None,
        error_subcode: int | None = None,
    ):
        self.http_status = http_status
        self.error_type = error_type
        self.error_code = error_code
        self.error_subcode = error_subcode
        super().__init__(message)


def _dotenv_values() -> dict[str, str | None]:
    values = dict(dotenv_values(ENV_FILE, interpolate=False)) if ENV_FILE.is_file() else {}
    for key in ("FACEBOOK_PUBLISH_API_KEY", "FACEBOOK_RECONCILIATION_API_KEY", "FACEBOOK_GRAPH_API_VERSION"):
        if os.getenv(key) is not None:
            values[key] = os.getenv(key)
    return values


def get_facebook_publish_api_key() -> str:
    api_key = _dotenv_values().get("FACEBOOK_PUBLISH_API_KEY")
    if not api_key or not api_key.strip():
        raise FacebookConfigurationError(
            "Facebook publishing authorization is not configured."
        )
    return api_key.strip()


def get_facebook_reconciliation_api_key() -> str:
    api_key = _dotenv_values().get("FACEBOOK_RECONCILIATION_API_KEY")
    if not api_key or not api_key.strip():
        raise FacebookConfigurationError(
            "Facebook retry reconciliation authorization is not configured."
        )
    return api_key.strip()


def get_facebook_graph_api_version() -> str:
    version = _dotenv_values().get("FACEBOOK_GRAPH_API_VERSION")
    if not version or not version.strip():
        raise FacebookConfigurationError(
            "FACEBOOK_GRAPH_API_VERSION is missing."
        )
    version = version.strip()
    if version not in SUPPORTED_GRAPH_API_VERSIONS:
        raise FacebookConfigurationError(
            "FACEBOOK_GRAPH_API_VERSION is unsupported; configure a supported version."
        )
    return version


def validate_facebook_image_url(image_url: str | None) -> None:
    parsed = None
    try:
        parsed = urlsplit(image_url or "")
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
        raise FacebookInputError(
            "Use a public HTTPS image URL that Facebook can fetch."
        )

    normalized_host = hostname.rstrip(".").lower()
    if normalized_host == "localhost" or normalized_host.endswith(
        (".localhost", ".local", ".internal", ".test")
    ):
        raise FacebookInputError(
            "Use a public HTTPS image URL that Facebook can fetch."
        )

    try:
        address = ipaddress.ip_address(normalized_host)
    except ValueError:
        address = None
    if address is not None and not address.is_global:
        raise FacebookInputError(
            "Use a public HTTPS image URL that Facebook can fetch."
        )
    suffix = Path(parsed.path).suffix.casefold()
    if suffix and suffix not in {
        ".jpg",
        ".jpeg",
        ".png",
        ".bmp",
        ".gif",
        ".tif",
        ".tiff",
    }:
        raise FacebookInputError(
            "Facebook image publishing requires a supported image URL."
        )


def validate_facebook_video_url(video_url: str | None) -> None:
    parsed = None
    try:
        parsed = urlsplit(video_url or "")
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
        raise FacebookInputError(
            "Use a public HTTPS MP4 URL that Facebook can fetch."
        )

    normalized_host = hostname.rstrip(".").lower()
    if normalized_host == "localhost" or normalized_host.endswith(
        (".localhost", ".local", ".internal", ".test")
    ):
        raise FacebookInputError(
            "Use a public HTTPS MP4 URL that Facebook can fetch."
        )

    try:
        address = ipaddress.ip_address(normalized_host)
    except ValueError:
        address = None
    if address is not None and not address.is_global:
        raise FacebookInputError(
            "Use a public HTTPS MP4 URL that Facebook can fetch."
        )
    if Path(parsed.path).suffix.casefold() != ".mp4":
        raise FacebookInputError(
            "Facebook video publishing requires an MP4 URL."
        )


def _redact_message(message: object, access_token: str) -> str:
    text = str(message).replace(access_token, "[REDACTED]")
    return URL_PATTERN.sub("[REDACTED_URL]", text)


def _raise_graph_error(
    payload: object,
    http_status: int,
    access_token: str,
) -> None:
    error = payload.get("error") if isinstance(payload, dict) else None
    if not isinstance(error, dict):
        raise FacebookGraphAPIError(
            http_status,
            "Facebook Graph API returned an unreadable error response.",
        )

    message = _redact_message(
        error.get("message") or "Facebook Graph API request failed.",
        access_token,
    )
    error_type = error.get("type")
    error_code = error.get("code")
    error_subcode = error.get("error_subcode")
    raise FacebookGraphAPIError(
        http_status=http_status,
        message=message,
        error_type=_redact_message(error_type, access_token)
        if error_type is not None
        else None,
        error_code=error_code if isinstance(error_code, int) else None,
        error_subcode=error_subcode if isinstance(error_subcode, int) else None,
    )


def _graph_request(
    method: str,
    endpoint: str,
    access_token: str,
    graph_api_version: str,
    params: dict[str, str] | None = None,
    form: dict[str, str] | None = None,
    operation: str = "request",
    base_url: str = GRAPH_API_BASE_URL,
    response_metadata=None,
) -> dict:
    def observe(status, payload):
        if response_metadata is None:
            return
        safe = payload if isinstance(payload, dict) else {}
        identifiers = {k: safe[k] for k in ("id", "story_id", "post_id", "photo_id", "video_id")
                       if isinstance(safe.get(k), (str, int)) and len(str(safe[k])) <= 255}
        blocked = re.compile(r"(?i)(token|secret|authorization|cookie|header|signature|url)")
        fields = tuple(sorted(k for k in safe.keys() if not blocked.search(str(k))))
        success = safe.get("success") if isinstance(safe.get("success"), bool) else None
        response_metadata({"http_status": status, "fields": fields,
                           "identifiers": identifiers, "success": success})
    if graph_api_version not in SUPPORTED_GRAPH_API_VERSIONS:
        raise FacebookConfigurationError(
            "FACEBOOK_GRAPH_API_VERSION is unsupported; configure a supported version."
        )

    url = "{}/{}/{}".format(
        base_url,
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
            observe(exc.code, {})
            raise FacebookGraphAPIError(
                exc.code,
                "Facebook Graph API returned an unreadable error response.",
            ) from None
        observe(exc.code, payload)
        _raise_graph_error(payload, exc.code, access_token)
    except (URLError, TimeoutError, OSError):
        observe(None, {})
        raise FacebookTransportError(operation) from None

    try:
        payload = json.loads(response_body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        observe(http_status, {})
        raise FacebookGraphAPIError(
            http_status,
            "Facebook Graph API returned an unreadable response.",
        ) from None
    if isinstance(payload, dict) and "error" in payload:
        observe(http_status, payload)
        _raise_graph_error(payload, http_status, access_token)
    if not isinstance(payload, dict):
        raise FacebookGraphAPIError(
            http_status,
            "Facebook Graph API returned an unexpected response.",
        )
    observe(http_status, payload)
    return payload


def publish_page_photo(
    access_token: str,
    page_id: str,
    image_url: str,
    caption: str,
    graph_api_version: str,
) -> str:
    encoded_page_id = quote(page_id, safe="")
    result = _graph_request(
        "POST",
        "/{}/photos".format(encoded_page_id),
        access_token,
        graph_api_version,
        form={
            "url": image_url,
            "caption": caption,
            "published": "true",
        },
        operation="publish",
    )
    post_id = result.get("post_id") or result.get("id")
    if not isinstance(post_id, str) or not post_id:
        raise FacebookPublishingError(
            "Facebook did not return a Page post ID."
        )
    return post_id


def publish_page_text(
    access_token: str, page_id: str, message: str, graph_api_version: str,
) -> str:
    if not isinstance(message, str) or not message.strip():
        raise FacebookInputError("Facebook text posts require a non-empty message.")
    result = _graph_request(
        "POST", "/{}/feed".format(quote(page_id, safe="")),
        access_token, graph_api_version,
        form={"message": message, "published": "true"}, operation="publish",
    )
    post_id = result.get("post_id") or result.get("id")
    if not isinstance(post_id, str) or not post_id:
        raise FacebookPublishingError("Facebook did not return a Page post ID.")
    return post_id


def publish_page_video(
    access_token: str,
    page_id: str,
    video_url: str,
    caption: str,
    graph_api_version: str,
) -> str:
    validate_facebook_video_url(video_url)
    encoded_page_id = quote(page_id, safe="")
    result = _graph_request(
        "POST",
        "/{}/videos".format(encoded_page_id),
        access_token,
        graph_api_version,
        form={
            "file_url": video_url,
            "description": caption,
            "published": "true",
        },
        operation="publish",
        base_url=GRAPH_VIDEO_API_BASE_URL,
    )
    video_id = result.get("id")
    if not isinstance(video_id, str) or not video_id:
        raise FacebookPublishingError(
            "Facebook did not return a Page video ID."
        )
    return video_id


def get_facebook_permalink(
    access_token: str,
    post_id: str,
    graph_api_version: str,
) -> str:
    encoded_post_id = quote(post_id, safe="")
    result = _graph_request(
        "GET",
        "/{}".format(encoded_post_id),
        access_token,
        graph_api_version,
        params={"fields": "permalink_url"},
        operation="permalink",
    )
    permalink = result.get("permalink_url")
    if not isinstance(permalink, str) or not permalink:
        raise FacebookPublishingError(
            "Facebook did not return a Page post permalink."
        )
    return permalink
