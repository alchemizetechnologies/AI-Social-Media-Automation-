import pytest

from facebook_story_publishing import (
    FacebookStoryPublishingUnavailable,
    publish_facebook_story,
    publish_photo_story,
    publish_video_story,
    FacebookStoryUncertainOutcome,
)


def test_facebook_story_adapter_fails_closed_without_verified_meta_contract():
    with pytest.raises(FacebookStoryPublishingUnavailable) as exc:
        publish_facebook_story("synthetic-page", "synthetic-asset")
    assert exc.value.code == "facebook_story_api_contract_unverified"


def test_story_adapter_does_not_substitute_feed_or_media_endpoints():
    with pytest.raises(FacebookStoryPublishingUnavailable):
        publish_facebook_story(endpoint="/page/feed")

def test_photo_story_workflow(monkeypatch):
    calls=[]
    def graph(method, endpoint, token, version, form=None, operation=None, **kwargs):
        calls.append((endpoint, form, operation))
        return {"id":"photo-1"} if endpoint.endswith("/photos") else {"id":"story-1"}
    monkeypatch.setenv("FACEBOOK_STORY_EXPERIMENTAL_ENABLED", "1")
    assert publish_photo_story("token","123","https://example.com/a.jpg","caption","v27.0",graph)["story_id"] == "story-1"
    assert calls[0][1]["published"] == "false" and calls[1][0].endswith("/photo_stories")

def test_video_story_workflow(monkeypatch):
    calls=[]; uploads=[]
    def graph(method, endpoint, token, version, form=None, operation=None, **kwargs):
        calls.append((endpoint,form)); return {"video_id":"video-1","upload_url":"https://upload.meta.invalid/u"} if form["upload_phase"] == "start" else {"id":"story-2"}
    monkeypatch.setenv("FACEBOOK_STORY_EXPERIMENTAL_ENABLED", "1")
    result=publish_video_story("token","123",b"mp4","v27.0",graph,lambda url,data,mime: uploads.append((url,data,mime)))
    assert result["story_id"] == "story-2" and uploads[0][2] == "video/mp4" and calls[1][1]["upload_phase"] == "finish"

def test_video_processing_without_publication_is_uncertain(monkeypatch):
    def graph(method, endpoint, token, version, form=None, operation=None, **kwargs):
        return {"video_id":"video-1","upload_url":"https://upload.meta.invalid/u"} if form["upload_phase"] == "start" else {"status":"processing"}
    monkeypatch.setenv("FACEBOOK_STORY_EXPERIMENTAL_ENABLED", "1")
    with pytest.raises(FacebookStoryUncertainOutcome): publish_video_story("token","123",b"mp4","v27.0",graph,lambda *args: None)
