"""Experimental Facebook Page Story adapter, disabled by default."""
import os
import ipaddress
import re
import http.client
import json
from urllib.parse import urlsplit, unquote
from urllib.request import Request, urlopen, build_opener, HTTPRedirectHandler
from facebook_publishing import (_graph_request, FacebookGraphAPIError,
                                 validate_facebook_image_url, validate_facebook_video_url)

class FacebookStoryPublishingUnavailable(RuntimeError):
    code = "facebook_story_api_contract_unverified"
class FacebookStoryUncertainOutcome(RuntimeError):
    code = "facebook_story_uncertain_outcome"

class FacebookStoryAcknowledgedOutcome(FacebookStoryUncertainOutcome):
    """Meta acknowledged the request but did not return an authoritative Story ID.

    ``post_id`` is retained as provider acknowledgement metadata only; it is
    never promoted to ``story_remote_id``.
    """
    code = "facebook_story_provider_acknowledged"

    def __init__(self, provider_post_id):
        self.provider_post_id = provider_post_id
        super().__init__("Facebook acknowledged the Story request without an authoritative Story identifier.")

def verify_photo_story(access_token, page_id, provider_post_id, photo_id, graph_api_version, request=_graph_request):
    """Read-only verification against the Page Stories edge."""
    payload = request("GET", _endpoint(page_id, "stories"), access_token, graph_api_version,
                      params={"fields": "post_id,status,media_id,url,created_time"},
                      operation="story_read_verification")
    rows = payload.get("data") if isinstance(payload, dict) else None
    matches = [r for r in rows if isinstance(r, dict)
               and r.get("post_id") == provider_post_id
               and r.get("media_id") == photo_id
               and r.get("status") == "published"] if isinstance(rows, list) else []
    if len(matches) != 1:
        return None
    row = matches[0]
    return {"post_id": provider_post_id, "media_id": photo_id,
            "status": "published", "url": row.get("url"),
            "created_time": row.get("created_time")}

def verify_video_story(access_token, page_id, video_id, provider_post_id, graph_api_version, request=_graph_request):
    status = request("GET", f"/{video_id}", access_token, graph_api_version,
                     params={"fields": "id,status"}, operation="story_video_status_verification")
    state = status.get("status") if isinstance(status, dict) else None
    if not isinstance(state, dict) or state.get("video_status") != "ready":
        return None
    publishing = state.get("publishing_phase")
    if not isinstance(publishing, dict) or publishing.get("status") != "complete":
        return None
    payload = request("GET", _endpoint(page_id, "stories"), access_token, graph_api_version,
                      params={"fields": "post_id,status,media_id,url,created_time"},
                      operation="story_read_verification")
    rows = payload.get("data") if isinstance(payload, dict) else None
    matches = [r for r in rows if isinstance(r, dict)
               and r.get("post_id") == provider_post_id
               and r.get("media_id") == video_id
               and r.get("status") == "published"] if isinstance(rows, list) else []
    return matches[0] if len(matches) == 1 else None

def classify_photo_story_response(payload):
    """Classify the experimental edge without conflating post IDs and Story IDs."""
    if not isinstance(payload, dict):
        return {"classification": "unknown_outcome"}
    success = payload.get("success")
    story_id = payload.get("id") or payload.get("story_id")
    if success is False:
        return {"classification": "definitive_failure"}
    # Preserve the existing confirmed-id contract for versions that omit the
    # optional boolean success field.  A returned id is authoritative only for
    # this dedicated edge; post_id remains acknowledgement metadata.
    if isinstance(story_id, str) and story_id:
        return {"classification": "confirmed_publication", "story_id": story_id}
    if success is True and isinstance(payload.get("post_id"), str) and payload["post_id"]:
        return {"classification": "provider_acknowledgement", "provider_post_id": payload["post_id"]}
    return {"classification": "unknown_outcome"}

def _require_enabled():
    if os.getenv("FACEBOOK_STORY_EXPERIMENTAL_ENABLED", "0").lower() not in {"1", "true", "yes"}:
        raise FacebookStoryPublishingUnavailable("Experimental Facebook Story publishing is disabled.")

def _endpoint(page_id, suffix):
    if not page_id or not page_id.isdigit(): raise ValueError("Invalid Facebook Page ID")
    return f"/{page_id}/{suffix}"

def _validate_story_upload_url(upload_url):
    parsed=urlsplit(upload_url)
    if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password:
        raise FacebookGraphAPIError(400, "Meta returned an invalid Story upload URL.")
    host=(parsed.hostname or "").rstrip(".").lower()
    allowed={"graph-video.facebook.com", "graph.facebook.com"}
    if host == "rupload.facebook.com":
        if parsed.port not in (None, 443) or unquote(parsed.path) != parsed.path:
            raise FacebookGraphAPIError(400, "Meta returned an untrusted Story upload URL.")
        if not re.fullmatch(r"/video-upload/v[0-9]{1,3}\.0/[A-Za-z0-9_-]+", parsed.path):
            raise FacebookGraphAPIError(400, "Meta returned an untrusted Story upload URL.")
    elif host not in allowed:
        raise FacebookGraphAPIError(400, "Meta returned an untrusted Story upload URL.")
    try:
        if not ipaddress.ip_address(host).is_global:
            raise FacebookGraphAPIError(400, "Meta returned an invalid Story upload URL.")
    except ValueError:
        pass
    return parsed

def _upload_to_meta(upload_url, media, content_type, access_token):
    parsed = _validate_story_upload_url(upload_url)
    conn = http.client.HTTPSConnection(parsed.hostname, port=parsed.port or 443, timeout=60)
    try:
        conn.request("POST", parsed.path + (("?" + parsed.query) if parsed.query else ""),
                     body=media, headers={
                         "Authorization": "OAuth " + access_token,
                         "Content-Type": "application/octet-stream",
                         "Content-Length": str(len(media)),
                         "offset": "0",
                         "file_size": str(len(media)),
                     })
        response = conn.getresponse()
        if 300 <= response.status < 400:
            raise FacebookGraphAPIError(502, "Facebook Story upload redirected unexpectedly.")
        raw = response.read(1_048_577)
        if len(raw) > 1_048_576:
            raise FacebookGraphAPIError(502, "Facebook Story upload returned an oversized response.")
        payload = json.loads(raw.decode("utf-8")) if raw else {}
        if not 200 <= response.status < 300:
            error = payload.get("error") if isinstance(payload, dict) else None
            raise FacebookGraphAPIError(response.status, "Facebook Story upload failed.",
                                        error.get("type") if isinstance(error, dict) else None,
                                        error.get("code") if isinstance(error, dict) else None,
                                        error.get("error_subcode") if isinstance(error, dict) else None)
        return payload
    except FacebookGraphAPIError:
        raise
    except (OSError, http.client.HTTPException, UnicodeDecodeError, ValueError):
        raise FacebookStoryUncertainOutcome("Facebook Story video upload outcome is uncertain.") from None
    finally:
        conn.close()

def publish_photo_story(access_token, page_id, image_url, caption, graph_api_version, request=_graph_request, on_photo_uploaded=None, on_response_metadata=None, on_stage=None):
    _require_enabled()
    validate_facebook_image_url(image_url)
    observe = {"callback": on_response_metadata} if on_response_metadata is not None else {}
    if on_stage is not None:
        on_stage("photo_upload_started", None, ())
    uploaded=request("POST",_endpoint(page_id,"photos"),access_token,graph_api_version,form={"url":image_url,"published":"false"},operation="story_photo_upload",**({"response_metadata": on_response_metadata} if on_response_metadata else {}))
    photo_id=uploaded.get("id")
    if not isinstance(photo_id,str) or not photo_id: raise FacebookGraphAPIError(502,"Facebook did not return a photo identifier.")
    if on_photo_uploaded is not None:
        on_photo_uploaded(photo_id)
    if on_stage is not None:
        on_stage("photo_uploaded", photo_id, ())
    # The dedicated edge is the publication operation; caption is not part of
    # the verified photo_stories contract and is intentionally not forwarded.
    if on_stage is not None:
        on_stage("story_publish_started", photo_id, ())
    published=request("POST",_endpoint(page_id,"photo_stories"),access_token,graph_api_version,form={"photo_id":photo_id},operation="story_photo_publish",**({"response_metadata": on_response_metadata} if on_response_metadata else {}))
    classification = classify_photo_story_response(published)
    if classification["classification"] == "definitive_failure":
        raise FacebookGraphAPIError(502, "Facebook rejected the Story publication.")
    if classification["classification"] == "provider_acknowledgement":
        if on_stage is not None:
            on_stage("provider_acknowledged", classification["provider_post_id"], ())
        raise FacebookStoryAcknowledgedOutcome(classification["provider_post_id"])
    story_id=classification.get("story_id")
    if not isinstance(story_id,str) or not story_id: raise FacebookGraphAPIError(502,"Facebook did not return a Story identifier.")
    if on_stage is not None:
        on_stage("provider_acknowledged", None, ())
    return {"story_id":story_id,"photo_id":photo_id,"status":"published"}

def publish_video_story(access_token, page_id, video, graph_api_version, request=_graph_request, upload=_upload_to_meta, on_response_metadata=None):
    _require_enabled()
    started=request("POST",_endpoint(page_id,"video_stories"),access_token,graph_api_version,form={"upload_phase":"start"},operation="story_video_start",**({"response_metadata": on_response_metadata} if on_response_metadata else {}))
    video_id,upload_url=started.get("video_id"),started.get("upload_url")
    if not isinstance(video_id,str) or not isinstance(upload_url,str): raise FacebookGraphAPIError(502,"Facebook did not return video Story upload details.")
    upload(upload_url, video, "video/mp4", access_token)
    # No documented, version-stable processing-status contract was found in
    # Meta-owned material. Finish is therefore treated as an uncertain remote
    # operation unless Meta returns a definitive Story identifier.
    finished=request("POST",_endpoint(page_id,"video_stories"),access_token,graph_api_version,form={"upload_phase":"finish","video_id":video_id},operation="story_video_finish",**({"response_metadata": on_response_metadata} if on_response_metadata else {}))
    provider_post_id = finished.get("post_id")
    if not provider_post_id:
        raise FacebookStoryUncertainOutcome("Facebook accepted the video Story but did not return a provider post ID.")
    return {"story_id": None, "video_id": video_id, "provider_post_id": provider_post_id,
            "finish_response": {k: finished[k] for k in ("success", "post_id", "message") if k in finished}}

def publish_facebook_story(*_args, **_kwargs):
    _require_enabled(); raise FacebookStoryPublishingUnavailable("Use the explicit photo or video Story workflow.")
