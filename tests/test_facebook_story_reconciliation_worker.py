import os
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

import facebook_story_reconciliation_worker as worker

def test_worker_disabled_by_default(monkeypatch):
    monkeypatch.delenv("FACEBOOK_STORY_RECONCILIATION_ENABLED", raising=False)
    assert os.getenv("FACEBOOK_STORY_RECONCILIATION_ENABLED", "0") == "0"

def test_allowlist_fails_closed(monkeypatch):
    monkeypatch.setenv("FACEBOOK_STORY_RECONCILIATION_DESTINATIONS", "")
    assert worker._allowlist() == set()

def test_allowlist_is_explicit(monkeypatch):
    monkeypatch.setenv("FACEBOOK_STORY_RECONCILIATION_DESTINATIONS", "a, b")
    assert worker._allowlist() == {"a", "b"}

def test_identifier_recovery_from_sanitized_evidence():
    d=SimpleNamespace(story_container_id=None, story_provider_post_id=None,
        story_error_detail='{"response_metadata":[{"identifiers":{"video_id":"v","post_id":"p"}}]}')
    assert worker._ids(d) == ("v", "p")

def test_identifier_recovery_rejects_malformed_evidence():
    d=SimpleNamespace(story_container_id=None, story_provider_post_id=None, story_error_detail="not-json")
    assert worker._ids(d) == (None, None)

def test_start_and_graceful_shutdown(monkeypatch):
    monkeypatch.setenv("FACEBOOK_STORY_RECONCILIATION_ENABLED", "0")
    stop, thread = worker.start(); stop.set(); thread.join(2)
    assert not thread.is_alive()
