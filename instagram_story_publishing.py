"""Instagram Story container adapter for the configured Facebook Login product."""
from urllib.parse import quote

from instagram_publishing import (_graph_request, wait_for_container,
                                  InstagramGraphAPIError, InstagramTransportError)
from instagram_publishing import InstagramContainerStatusError, InstagramPublishingError
import os


class InstagramStoryUncertainOutcome(RuntimeError):
    code = "instagram_story_uncertain_outcome"
    operation = "story_publish"
    http_status = None
    error_code = None
    error_subcode = None

    def __init__(self, message="Instagram Story publication outcome is uncertain.", **diagnostics):
        super().__init__(message)
        for key, value in diagnostics.items():
            setattr(self, key, value)

class InstagramStoryProcessingFailure(RuntimeError):
    def __init__(self, message, container_id, *, uncertain=False, **diagnostics):
        super().__init__(message)
        self.container_id = container_id
        self.uncertain = uncertain
        for key, value in diagnostics.items():
            setattr(self, key, value)


def sanitized_diagnostics(exc, operation):
    return {
        "operation": getattr(exc, "operation", operation),
        "http_status": getattr(exc, "http_status", None),
        "meta_error_code": getattr(exc, "error_code", None),
        "meta_error_subcode": getattr(exc, "error_subcode", None),
        "message": str(exc)[:512],
    }


def _endpoint(account_id, suffix):
    if not account_id or not account_id.isdigit():
        raise ValueError("Invalid Instagram account ID")
    return f"/{quote(account_id, safe='')}/{suffix}"


def publish_story(access_token, instagram_user_id, media_url, media_type,
                  graph_api_version, caption="", request=_graph_request,
                  wait=wait_for_container, on_container_created=None):
    if os.getenv("INSTAGRAM_STORY_PUBLISHING_ENABLED", "0").lower() not in {"1", "true", "yes"}:
        raise RuntimeError("Instagram Story publishing is disabled.")
    if media_type not in {"image", "video"}:
        raise ValueError("Instagram Stories support image or video assets only.")
    field = "image_url" if media_type == "image" else "video_url"
    try:
        result = request("POST", _endpoint(instagram_user_id, "media"), access_token,
                         graph_api_version,
                         form={"media_type": "STORIES", field: media_url, "caption": caption},
                         operation="story_container_creation")
    except (InstagramGraphAPIError, InstagramTransportError) as exc:
        if isinstance(exc, InstagramGraphAPIError) and exc.http_status < 500 and exc.http_status not in (408, 429):
            raise
        raise InstagramStoryUncertainOutcome(
            "Instagram Story container submission outcome is uncertain.",
            **sanitized_diagnostics(exc, "story_container_creation"),
        ) from None
    container_id = result.get("id")
    if not isinstance(container_id, str) or not container_id:
        raise RuntimeError("Instagram did not return a Story container ID.")
    if on_container_created is not None:
        on_container_created(container_id)
    try:
        wait(access_token, container_id, graph_api_version)
    except InstagramContainerStatusError as exc:
        raise InstagramStoryProcessingFailure(str(exc), container_id, uncertain=False,
            operation="container_status", container_status_code=exc.container_status_code,
            container_status=exc.container_status) from None
    except (InstagramTransportError, InstagramPublishingError) as exc:
        raise InstagramStoryProcessingFailure(str(exc), container_id, uncertain=True,
            operation="container_status") from None
    try:
        published = request("POST", _endpoint(instagram_user_id, "media_publish"), access_token,
                            graph_api_version, form={"creation_id": container_id},
                            operation="story_publish")
    except (InstagramGraphAPIError, InstagramTransportError) as exc:
        if isinstance(exc, InstagramGraphAPIError) and exc.http_status < 500 and exc.http_status not in (408, 429):
            raise
        raise InstagramStoryUncertainOutcome(
            "Instagram Story publication outcome is uncertain.",
            **sanitized_diagnostics(exc, "story_publish"),
        ) from None
    media_id = published.get("id")
    if not isinstance(media_id, str) or not media_id:
        raise InstagramStoryUncertainOutcome("Instagram did not confirm Story publication.", operation="story_publish")
    return {"container_id": container_id, "remote_id": media_id, "status": "published"}
