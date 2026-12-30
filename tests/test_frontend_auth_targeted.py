import os
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import main
from authentication import AuthenticatedUser, get_current_user
from facebook_oauth import FacebookProfile, BACKEND_CSRF_COOKIE, BACKEND_SESSION_COOKIE, OAUTH_STATE_COOKIE


class FakeDB:
    def __init__(self):
        self.rows = []
        self.commits = 0

    def add(self, value):
        self.rows.append(value)

    def commit(self):
        self.commits += 1


def request(cookies=None, query=None, method="GET", headers=None):
    return SimpleNamespace(
        cookies=cookies or {},
        query_params=query or {},
        method=method,
        headers=headers or {},
    )


def test_callback_redirects_only_to_exact_allowlisted_success_url(monkeypatch):
    monkeypatch.setenv("BACKEND_SESSION_SIGNING_KEY", "x" * 40)
    monkeypatch.setenv("FRONTEND_OAUTH_SUCCESS_URL", "http://localhost:5173/social-ui/")
    monkeypatch.setenv("FRONTEND_OAUTH_ERROR_URL", "http://localhost:5173/social-ui/?auth_error=1")
    monkeypatch.setenv(
        "FRONTEND_OAUTH_ALLOWED_REDIRECT_URLS",
        "http://localhost:5173/social-ui/,http://localhost:5173/social-ui/?auth_error=1",
    )
    db = FakeDB()
    profile = FacebookProfile("fb-user", "Test User", "facebook", "subject")
    with patch.object(main, "complete_facebook_login", return_value=profile), \
         patch.object(main, "resolve_internal_user_id", return_value="owner-1"):
        response = main.facebook_callback(
            request({OAUTH_STATE_COOKIE: "state"}, {"code": "mock", "state": "state"}), db
        )
    assert response.status_code == 303
    assert response.headers["location"] == "http://localhost:5173/social-ui/"
    assert any(h.startswith(f"{BACKEND_SESSION_COOKIE}=") for h in response.headers.getlist("set-cookie"))
    assert any(h.startswith(f"{BACKEND_CSRF_COOKIE}=") for h in response.headers.getlist("set-cookie"))


def test_open_redirect_is_rejected(monkeypatch):
    monkeypatch.setenv("FRONTEND_OAUTH_SUCCESS_URL", "https://evil.example/steal")
    monkeypatch.setenv("FRONTEND_OAUTH_ALLOWED_REDIRECT_URLS", "http://localhost:5173/social-ui/")
    with pytest.raises(Exception):
        main._frontend_oauth_redirect("FRONTEND_OAUTH_SUCCESS_URL")


def test_csrf_requires_session_and_returns_no_store(monkeypatch):
    user = AuthenticatedUser("fb", "Test", "owner-1", "session-1")
    response = main.csrf_token(
        request({BACKEND_CSRF_COOKIE: "csrf-value"}), user
    )
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert json.loads(response.body) == {"csrf_token": "csrf-value"}


def test_csrf_missing_cookie_rejected():
    user = AuthenticatedUser("fb", "Test", "owner-1", "session-1")
    with pytest.raises(Exception):
        main.csrf_token(request(), user)


def test_cors_configuration_is_credentialed_and_explicit():
    cors = next(m for m in main.app.user_middleware if m.cls.__name__ == "CORSMiddleware")
    assert cors.kwargs["allow_credentials"] is True
    assert set(cors.kwargs["allow_origins"]) == {"http://localhost:5173", "http://127.0.0.1:5173"}
