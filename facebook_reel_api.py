"""Facebook Page Reels transport. No automatic redirects, retries or URL credentials."""
import http.client
import json
import os
import re
from urllib.parse import urlencode, urlsplit


class ReelError(Exception):
    def __init__(self, code="invalid_response", transient=False):
        super().__init__(code)
        self.code, self.transient = code, transient


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,64}", value):
        raise ReelError()
    return value


def upload_path(url, video_id, version):
    suffix = identifier(video_id)
    base = os.getenv("FACEBOOK_REEL_TEST_BASE_URL", "").rstrip("/") if os.getenv("FACEBOOK_REEL_TEST_MODE") == "1" else "https://rupload.facebook.com"
    for path in ("/video-upload/" + suffix, f"/video-upload/{version}/{suffix}"):
        if url == base + path or (base != "https://rupload.facebook.com" and url == "https://rupload.facebook.com" + path):
            return path
    raise ReelError("invalid_upload_url")


def _request(host, path, token, body=None, headers=None):
    # HTTPSConnection exposes 3xx responses directly and does not use proxy settings.
    override = os.getenv("FACEBOOK_REEL_TEST_BASE_URL", "").strip()
    if override and os.getenv("FACEBOOK_REEL_TEST_MODE") != "1":
        raise ReelError("test_transport_disabled")
    if override:
        parsed = urlsplit(override)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ReelError("invalid_test_transport")
        host = parsed.netloc
        path = (parsed.path.rstrip("/") + path) if parsed.path else path
        conn = (http.client.HTTPConnection if parsed.scheme == "http" else http.client.HTTPSConnection)(host, timeout=60)
    else:
        conn = http.client.HTTPSConnection(host, timeout=60)
    try:
        conn.request("GET" if body is None else "POST", path, body=body,
                     headers={"Authorization": "OAuth " + token, **(headers or {})})
        response = conn.getresponse()
        if 300 <= response.status < 400:
            raise ReelError("redirect_blocked")
        raw = response.read(1_048_577)
        if len(raw) > 1_048_576:
            raise ReelError()
        if response.status >= 500 or response.status == 408:
            raise ReelError("provider_unavailable", True)
        if response.status == 429:
            raise ReelError("rate_limited", True)
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ReelError()
        if response.status != 200 or "error" in data:
            error = data.get("error")
            code = error.get("code") if isinstance(error, dict) else None
            if response.status in (401, 403) or code in (10, 190, 200):
                raise ReelError("authorization_required")
            if code in (4, 17, 32, 613):
                raise ReelError("rate_limited", True)
            raise ReelError("provider_rejected")
        return data
    except (OSError, http.client.HTTPException, ValueError):
        raise ReelError("provider_unavailable", True) from None
    finally:
        conn.close()


class PageReels:
    def __init__(self, page, token, version):
        if not re.fullmatch(r"v[0-9]{1,3}\.0", version) or not token:
            raise ReelError("authorization_required")
        self.token = token
        self.version = version
        self.page = identifier(page)
        self.edge = f"/{version}/{page}/video_reels"

    def _post(self, **fields):
        return _request("graph.facebook.com", self.edge, self.token, urlencode(fields).encode(),
                        {"Content-Type": "application/x-www-form-urlencoded"})

    def start(self):
        reply = self._post(upload_phase="start")
        remote = identifier(reply.get("video_id"))
        url = reply.get("upload_url")
        upload_path(url, remote, self.version)
        return remote, url

    def upload(self, remote, url, stream, size, offset):
        path = upload_path(url, remote, self.version)
        if not 0 <= offset < size:
            raise ReelError("invalid_offset")
        stream.seek(offset)
        reply = _request("rupload.facebook.com", path, self.token, stream, {
            "Content-Type": "application/octet-stream", "Content-Length": str(size - offset),
            "offset": str(offset), "file_size": str(size),
        })
        if reply.get("success") is not True:
            raise ReelError("upload_unconfirmed", True)

    def finish(self, remote, caption):
        reply = self._post(upload_phase="finish", video_id=identifier(remote),
                           video_state="PUBLISHED", description=caption)
        if reply.get("success") is not True:
            raise ReelError("publish_outcome_unknown")

    def status(self, remote):
        reply = _request("graph.facebook.com", f"/{self.version}/{identifier(remote)}?fields=id,status",
                         self.token)
        if reply.get("id") != remote or not isinstance(reply.get("status"), dict):
            raise ReelError()
        return reply["status"]

    def page_proof(self, remote):
        # Never follow provider-supplied paging URLs. A missing exact match is inconclusive.
        query = urlencode({"fields": "id,permalink_url", "limit": 100})
        try:
            result = _request("graph.facebook.com", self.edge + "?" + query, self.token)
        except ReelError as error:
            if error.code != "provider_rejected":
                raise
            # A Page may support Reel IDs without the optional permalink field.
            result = _request("graph.facebook.com", self.edge + "?fields=id&limit=100", self.token)
        rows = result.get("data")
        if not isinstance(rows, list):
            raise ReelError()
        matches = [row for row in rows if isinstance(row, dict) and row.get("id") == remote]
        if len(matches) != 1:
            raise ReelError("publication_unverified", True)
        link = matches[0].get("permalink_url")
        if not link:
            return None
        if not isinstance(link, str) or len(link) > 2048 or "\\" in link:
            raise ReelError()
        if link in (f"/reel/{remote}", f"/reel/{remote}/"):
            link = "https://www.facebook.com" + link
        parsed = urlsplit(link)
        if parsed.scheme != "https" or parsed.netloc not in ("www.facebook.com", "facebook.com", "m.facebook.com"):
            raise ReelError()
        return f"https://{parsed.netloc}{parsed.path}"
