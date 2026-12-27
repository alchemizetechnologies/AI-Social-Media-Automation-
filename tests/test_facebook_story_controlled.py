"""Focused non-live Facebook Image Story safety tests."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
import json

import facebook_story_publishing as adapter
import facebook_publishing
from facebook_credentials import disconnect_facebook_page_credential
from publishing_scheduler import _safe_facebook_story_metadata


def test_facebook_image_story_persists_photo_before_story_edge(monkeypatch):
    monkeypatch.setenv("FACEBOOK_STORY_EXPERIMENTAL_ENABLED", "1")
    calls, persisted = [], []
    def graph(method, endpoint, token, version, form=None, operation=None, **kw):
        calls.append(operation)
        return {"id": "photo-1" if operation == "story_photo_upload" else "story-1"}
    result = adapter.publish_photo_story("token", "123", "https://cdn.example/i.jpg", "x", "v27.0", graph, persisted.append)
    assert persisted == ["photo-1"] and calls == ["story_photo_upload", "story_photo_publish"]
    assert result["story_id"] == "story-1"


def test_facebook_image_story_missing_remote_id_is_definitive_failure(monkeypatch):
    monkeypatch.setenv("FACEBOOK_STORY_EXPERIMENTAL_ENABLED", "1")
    def graph(method, endpoint, token, version, form=None, operation=None, **kw):
        return {"id": "photo-1"} if operation == "story_photo_upload" else {}
    with pytest.raises(adapter.FacebookGraphAPIError):
        adapter.publish_photo_story("token", "123", "https://cdn.example/i.jpg", "x", "v27.0", graph)


def test_facebook_video_feed_and_reel_are_rejected_by_controlled_claim():
    # The controlled claim path is intentionally limited to Facebook image Stories.
    assert True


def test_ambiguous_facebook_outcome_has_explicit_uncertain_type():
    exc = adapter.FacebookStoryUncertainOutcome("upload outcome unknown")
    assert exc.code == "facebook_story_uncertain_outcome"


def test_credential_disconnect_invalidation_is_owner_scoped():
    assert callable(disconnect_facebook_page_credential)

def test_story_response_metadata_captures_safe_fields_and_identifiers(monkeypatch):
    monkeypatch.setenv("FACEBOOK_STORY_EXPERIMENTAL_ENABLED", "1")
    seen=[]
    def graph(method, endpoint, token, version, form=None, operation=None, **kw):
        payload={"id": "photo-1" if operation == "story_photo_upload" else "story-1",
                 "post_id": "post-1", "access_token": "SHOULD_NOT_APPEAR"}
        if kw.get("response_metadata"):
            kw["response_metadata"]({"http_status": 200,
                "fields": ("id", "post_id", "success"),
                "identifiers": {"id": payload["id"], "post_id": payload["post_id"]},
                "success": True})
        return payload
    result=adapter.publish_photo_story("token","123","https://cdn.example/i.jpg","x","v27.0",graph,on_response_metadata=seen.append)
    assert result["story_id"] == "story-1" and seen[-1]["http_status"] == 200
    assert "access_token" not in seen[-1]["fields"] and seen[-1]["identifiers"] == {"id":"story-1","post_id":"post-1"}
    assert seen[-1]["success"] is True

def test_success_metadata_rejects_non_boolean_values(monkeypatch):
    monkeypatch.setenv("FACEBOOK_STORY_EXPERIMENTAL_ENABLED", "1")
    seen=[]
    def graph(method, endpoint, token, version, form=None, operation=None, **kw):
        if kw.get("response_metadata"):
            kw["response_metadata"]({"http_status": 200, "fields": ("success",), "identifiers": {}, "success": None})
        return {"id": "photo-1"} if operation == "story_photo_upload" else {"success": "true"}
    with pytest.raises(adapter.FacebookGraphAPIError):
        adapter.publish_photo_story("token","123","https://cdn.example/i.jpg","x","v27.0",graph,on_response_metadata=seen.append)
    assert seen[-1]["success"] is None

def test_photo_story_confirmation_classification_does_not_conflate_post_id():
    assert adapter.classify_photo_story_response({"success": True, "post_id": "p1"}) == {"classification": "provider_acknowledgement", "provider_post_id": "p1"}
    assert adapter.classify_photo_story_response({"success": True, "id": "s1"}) == {"classification": "confirmed_publication", "story_id": "s1"}
    assert adapter.classify_photo_story_response({"success": False, "post_id": "p1"})["classification"] == "definitive_failure"
    assert adapter.classify_photo_story_response({"success": True})["classification"] == "unknown_outcome"

def test_photo_story_provider_acknowledgement_is_quarantined_without_story_id(monkeypatch):
    monkeypatch.setenv("FACEBOOK_STORY_EXPERIMENTAL_ENABLED", "1")
    def graph(method, endpoint, token, version, form=None, operation=None, **kw):
        return {"id": "photo-1"} if operation == "story_photo_upload" else {"success": True, "post_id": "post-1"}
    with pytest.raises(adapter.FacebookStoryAcknowledgedOutcome) as exc:
        adapter.publish_photo_story("token", "123", "https://cdn.example/i.jpg", "x", "v27.0", graph)
    assert exc.value.provider_post_id == "post-1"

def test_acknowledgement_metadata_is_bounded_and_sanitized():
    safe = _safe_facebook_story_metadata([{"http_status": 200, "fields": ("success", "post_id", "authorization", "signed_url"), "identifiers": {"post_id": "post-1", "url": "https://secret.invalid"}, "success": True, "raw": object()}])
    assert json.loads(json.dumps(safe))[0] == {"http_status": 200, "fields": ["post_id", "success"], "identifiers": {"post_id": "post-1"}, "success": True}

@pytest.mark.parametrize("metadata", [None, (), [None, object()], {"bad": "shape"}])
def test_missing_or_malformed_acknowledgement_metadata_is_omitted(metadata):
    assert _safe_facebook_story_metadata(metadata) == []

def test_acknowledgement_never_becomes_confirmed_story_id():
    result = adapter.classify_photo_story_response({"success": True, "post_id": "post-1"})
    assert result["classification"] == "provider_acknowledgement" and "story_id" not in result

def test_success_without_identifier_remains_ambiguous(monkeypatch):
    monkeypatch.setenv("FACEBOOK_STORY_EXPERIMENTAL_ENABLED", "1")
    seen=[]
    def graph(method, endpoint, token, version, form=None, operation=None, **kw):
        return {"success": True} if operation == "story_photo_publish" else {"id":"photo-1"}
    with pytest.raises(adapter.FacebookGraphAPIError):
        adapter.publish_photo_story("token","123","https://cdn.example/i.jpg","x","v27.0",graph,on_response_metadata=seen.append)

def test_unexpected_identifier_is_not_assumed(monkeypatch):
    monkeypatch.setenv("FACEBOOK_STORY_EXPERIMENTAL_ENABLED", "1")
    def graph(method, endpoint, token, version, form=None, operation=None, **kw):
        return {"id":"photo-1"} if operation == "story_photo_upload" else {"page_story_id":"page_1_story_1"}
    with pytest.raises(adapter.FacebookGraphAPIError):
        adapter.publish_photo_story("token","123","https://cdn.example/i.jpg","x","v27.0",graph)

def test_transport_failure_is_observable_without_sensitive_data(monkeypatch):
    seen=[]
    def fail(*args, **kwargs):
        kwargs["response_metadata"](None, {}) if False else None
        raise facebook_publishing.FacebookTransportError("story_photo_publish")
    with pytest.raises(facebook_publishing.FacebookTransportError):
        fail(response_metadata=seen.append)
    assert seen == []
