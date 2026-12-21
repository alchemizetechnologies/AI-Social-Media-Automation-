"""Bounded read-only Graph requests. Never persist or follow provider paging URLs."""
from dataclasses import dataclass, field
from datetime import datetime, timezone
import http.client
import json
import re
from urllib.parse import urlencode

from instagram_publishing import get_instagram_graph_api_version, InstagramConfigurationError

FIELDS = "id,caption,media_type,media_product_type,media_audio_type,media_url,timestamp"
MAX_PAGES = 8
PAGE_SIZE = 25
MAX_RESPONSE = 2_000_000


class SyncError(Exception):
    def __init__(self, code, retry=False, delay=0):
        super().__init__(code)
        self.code, self.retry, self.delay = code, retry, delay


@dataclass(frozen=True)
class Source:
    remote_id: str
    kind: str
    published: datetime
    caption: str = field(repr=False)
    url: str | None = field(repr=False)
    restricted_audio: bool = False


def _id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,64}", value):
        raise SyncError("invalid_provider_id")
    return value


def _get(token, path, params):
    conn = http.client.HTTPSConnection("graph.facebook.com", timeout=10)
    try:
        version = get_instagram_graph_api_version()
        conn.request("GET", f"/{version}/{path}?" + urlencode(params),
                     headers={"Authorization": "Bearer " + token, "Accept": "application/json"})
        response = conn.getresponse()
        retry = response.getheader("Retry-After") or ""
        delay = min(86400, int(retry)) if re.fullmatch(r"[0-9]{1,9}", retry) else 300
        if response.status == 429:
            raise SyncError("rate_limited", True, delay)
        if response.status >= 500:
            raise SyncError("provider_unavailable", True)
        raw = response.read(MAX_RESPONSE + 1)
        if len(raw) > MAX_RESPONSE:
            raise SyncError("response_too_large")
        body = json.loads(raw)
        if not isinstance(body, dict):
            raise SyncError("invalid_response")
        if response.status != 200 or "error" in body:
            error = body.get("error")
            code = error.get("code") if isinstance(error, dict) else None
            if code in (4, 17, 32, 613, 80002):
                raise SyncError("rate_limited", True, delay)
            raise SyncError("provider_rejected")
        return body
    except InstagramConfigurationError:
        raise SyncError("graph_configuration") from None
    except (OSError, http.client.HTTPException, ValueError, RecursionError):
        raise SyncError("provider_unavailable", True) from None
    finally:
        conn.close()


def parse(row):
    if not isinstance(row, dict):
        raise SyncError("invalid_response")
    try:
        stamp = datetime.fromisoformat(row["timestamp"])
        if stamp.tzinfo is None:
            raise ValueError
        published = stamp.astimezone(timezone.utc)
    except (TypeError, KeyError, ValueError, OverflowError):
        raise SyncError("invalid_timestamp") from None
    media, product = row.get("media_type"), row.get("media_product_type")
    if media == "IMAGE" and product in ("FEED", None):
        kind = "image"
    elif media == "VIDEO" and product in ("FEED", "REELS"):
        kind = "reel" if product == "REELS" else "video"
    else:
        return None
    caption = row.get("caption", "")
    if not isinstance(caption, str) or "\x00" in caption or re.search(r"[\ud800-\udfff]", caption):
        raise SyncError("invalid_caption")
    url = row.get("media_url")
    # A MUSIC label does not establish that redistribution rights transfer.
    restricted = kind != "image" and row.get("media_audio_type") == "MUSIC"
    return Source(_id(row.get("id")), kind, published, caption,
                  url if isinstance(url, str) and not restricted else None, restricted)


def discover(token, account, start, end):
    # Query whole seconds with overlap, then apply exact UTC boundaries locally.
    params = dict(fields=FIELDS, limit=PAGE_SIZE, since=int(start.timestamp()) - 1,
                  until=int(end.timestamp()) + 1)
    seen, cursors = {}, set()
    for _ in range(MAX_PAGES):
        page = _get(token, _id(account) + "/media", params.copy())
        rows = page.get("data")
        if not isinstance(rows, list) or len(rows) > PAGE_SIZE:
            raise SyncError("invalid_page")
        for row in rows:
            item = parse(row)
            if item and start < item.published <= end:
                seen.setdefault(item.remote_id, item)
        paging = page.get("paging", {})
        if not isinstance(paging, dict):
            raise SyncError("invalid_page")
        if not paging.get("next"):
            return list(seen.values())
        cursor = paging.get("cursors")
        after = cursor.get("after") if isinstance(cursor, dict) else None
        if not isinstance(after, str) or not 0 < len(after) <= 2048 or after in cursors:
            raise SyncError("invalid_cursor")
        cursors.add(after)
        params["after"] = after
    # Never advance a watermark after a partial scan.
    raise SyncError("page_limit", True)


def refresh(token, account, media_id):
    row = _get(token, _id(media_id), {"fields": FIELDS + ",owner"})
    owner = row.get("owner")
    source = parse(row)
    if (not source or source.remote_id != media_id or not isinstance(owner, dict)
            or owner.get("id") != account):
        raise SyncError("source_mismatch")
    return source
