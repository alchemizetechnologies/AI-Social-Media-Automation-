from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from story_lifecycle import classify_story_failure, should_retry_story, preserve_uncertain_outcome, record_confirmed_publication, expire_stories


def test_retry_classification_is_conservative():
    assert should_retry_story("provider_unavailable", attempts=1, max_attempts=3)
    assert not should_retry_story("authorization_required", attempts=1, max_attempts=3)
    assert not should_retry_story("publish_outcome_unknown", attempts=1, max_attempts=3)
    assert not should_retry_story("provider_unavailable", attempts=3, max_attempts=3)
    assert classify_story_failure("story_api_disabled") == "permanent"


def test_uncertain_outcome_is_quarantined_without_retry_mutation():
    destination = SimpleNamespace(story_status="processing", story_error_code=None, story_error_detail=None)
    preserve_uncertain_outcome(destination)
    assert destination.story_status == "reconciliation_required"
    assert destination.story_error_code == "publish_outcome_unknown"


def test_confirmed_publication_preserves_history_and_expiration():
    published = datetime(2027, 1, 1, tzinfo=timezone.utc)
    destination = SimpleNamespace()
    record_confirmed_publication(destination, "remote-1", published, published + timedelta(hours=24))
    assert destination.story_status == "published"
    assert destination.story_remote_id == "remote-1"
    assert destination.story_published_at == published
    assert destination.story_expires_at == published + timedelta(hours=24)


def test_expiration_preserves_publishing_success_and_is_idempotent():
    now = datetime(2027, 1, 2, tzinfo=timezone.utc)
    destination = SimpleNamespace(content_intent="story", story_status="published",
                                  story_expires_at=now - timedelta(seconds=1), story_last_checked_at=None,
                                  updated_at=None)
    class Rows:
        def all(self): return [destination] if destination.story_status == "published" else []
    class DB:
        def scalars(self, _query): return Rows()
    assert expire_stories(DB(), now) == 1
    assert destination.story_status == "expired"
    assert expire_stories(DB(), now) == 0
