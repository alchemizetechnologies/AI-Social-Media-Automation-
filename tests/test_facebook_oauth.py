import base64
import json
import os
import secrets
import unittest
from http.cookies import SimpleCookie
import time
from datetime import datetime, timezone
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

import authentication
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
import facebook_oauth
import jwt
import main
from authentication import AuthenticatedUser
from database import Base
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from fastapi.testclient import TestClient
from models import BackendSessionRecord, FacebookPageCredential, User, UserIdentity
from schma import PostCreate
from starlette.requests import Request


TEST_ENV = {
    "FACEBOOK_APP_ID": "test-meta-app-id",
    "FACEBOOK_APP_SECRET": "test-meta-app-secret",
    "FACEBOOK_OAUTH_REDIRECT_URI": "https://api.example.test/auth/facebook/callback",
    "FACEBOOK_PAGE_CONNECTION_REDIRECT_URI": (
        "https://api.example.test/integrations/facebook/callback"
    ),
    "FACEBOOK_GRAPH_API_VERSION": "v27.0",
    "FACEBOOK_LOGIN_CONFIG_ID": "",
    "FACEBOOK_PAGE_CONNECTION_LOGIN_CONFIG_ID": "",
    "FACEBOOK_PAGE_ID": "test-page-id",
    "FACEBOOK_PAGE_TOKEN_ENCRYPTION_KEY": base64.b64encode(bytes(range(32))).decode(
        "ascii"
    ),
    "BACKEND_SESSION_SIGNING_KEY": "test-session-signing-key-that-is-at-least-32-bytes",
}


class FakeResponse:
    status = 200

    def __init__(self, payload):
        self.payload = json.dumps(payload).encode("utf-8")
        self.offset = 0

    def read(self, size=-1):
        if size < 0:
            size = len(self.payload) - self.offset
        result = self.payload[self.offset:self.offset + size]
        self.offset += len(result)
        return result

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


def make_request(method="GET", path="/", query="", cookies=None, headers=None):
    request_headers = []
    cookie_header = "; ".join(
        "{}={}".format(name, value) for name, value in (cookies or {}).items()
    )
    if cookie_header:
        request_headers.append((b"cookie", cookie_header.encode("ascii")))
    for name, value in (headers or {}).items():
        request_headers.append(
            (name.lower().encode("ascii"), value.encode("ascii"))
        )
    raw_path = path.encode("ascii")
    return Request(
        {
            "type": "http",
            "method": method,
            "scheme": "https",
            "path": path,
            "raw_path": raw_path,
            "query_string": query.encode("ascii"),
            "headers": request_headers,
        }
    )


class FacebookOAuthTests(unittest.TestCase):
    def valid_state(self):
        return "{}.{}".format(int(time.time()), secrets.token_urlsafe(32))

    def test_login_url_requests_page_list_permission(self):
        with patch.dict(os.environ, TEST_ENV, clear=False):
            authorization_url, state = facebook_oauth.begin_facebook_login()

        params = parse_qs(urlsplit(authorization_url).query)
        self.assertEqual(params["client_id"], ["test-meta-app-id"])
        self.assertEqual(
            params["redirect_uri"],
            [TEST_ENV["FACEBOOK_OAUTH_REDIRECT_URI"]],
        )
        self.assertEqual(params["scope"], ["public_profile,pages_show_list"])
        self.assertEqual(params["response_type"], ["code"])
        self.assertNotIn("config_id", params)
        self.assertNotIn("override_default_response_type", params)
        self.assertEqual(params["state"], [state])
        self.assertGreaterEqual(len(state), 40)

    def test_business_login_url_uses_config_without_scope(self):
        test_config_id = "test-business-login-config-id"
        with patch.dict(
            os.environ,
            {**TEST_ENV, "FACEBOOK_LOGIN_CONFIG_ID": test_config_id},
            clear=False,
        ):
            authorization_url, state = facebook_oauth.begin_facebook_login()

        params = parse_qs(urlsplit(authorization_url).query)
        self.assertEqual(params["config_id"], [test_config_id])
        self.assertEqual(params["response_type"], ["code"])
        self.assertEqual(params["override_default_response_type"], ["true"])
        self.assertNotIn("scope", params)
        self.assertEqual(params["state"], [state])

    def test_page_connection_uses_separate_login_configuration(self):
        page_config_id = "test-page-connection-config"
        with patch.dict(
            os.environ,
            {
                **TEST_ENV,
                "FACEBOOK_LOGIN_CONFIG_ID": "facebook-auth-config",
                "FACEBOOK_PAGE_CONNECTION_LOGIN_CONFIG_ID": page_config_id,
            },
            clear=False,
        ):
            settings = facebook_oauth.get_facebook_page_connection_settings()
            authorization_url = facebook_oauth.begin_facebook_page_connection(
                "one-time-state",
                settings,
            )

        params = parse_qs(urlsplit(authorization_url).query)
        self.assertEqual(params["config_id"], [page_config_id])
        self.assertNotIn("scope", params)
        self.assertEqual(
            params["redirect_uri"],
            [TEST_ENV["FACEBOOK_PAGE_CONNECTION_REDIRECT_URI"]],
        )

    def test_page_connection_requests_feed_read_permission(self):
        with patch.dict(
            os.environ,
            {
                **TEST_ENV,
                "FACEBOOK_LOGIN_CONFIG_ID": "",
                "FACEBOOK_PAGE_CONNECTION_LOGIN_CONFIG_ID": "",
            },
            clear=False,
        ):
            settings = facebook_oauth.get_facebook_page_connection_settings()
            authorization_url = facebook_oauth.begin_facebook_page_connection(
                "one-time-state",
                settings,
            )

        params = parse_qs(urlsplit(authorization_url).query)
        self.assertEqual(
            params["scope"],
            [
                "pages_show_list,pages_read_engagement,pages_manage_posts,"
                "pages_read_user_content"
            ],
        )

    def test_login_rejects_non_https_callback_or_weak_session_key(self):
        with patch.dict(
            os.environ,
            {
                **TEST_ENV,
                "FACEBOOK_OAUTH_REDIRECT_URI": "http://api.example.test/callback",
            },
            clear=False,
        ):
            with self.assertRaises(facebook_oauth.FacebookOAuthError):
                facebook_oauth.begin_facebook_login()

        with patch.dict(
            os.environ,
            {**TEST_ENV, "BACKEND_SESSION_SIGNING_KEY": "short"},
            clear=False,
        ):
            with self.assertRaises(facebook_oauth.FacebookOAuthError):
                facebook_oauth.begin_facebook_login()

    def test_state_mismatch_is_rejected_before_meta_api_request(self):
        with (
            patch.dict(os.environ, TEST_ENV, clear=False),
            patch.object(facebook_oauth, "_open_meta_request") as meta_request,
        ):
            with self.assertRaises(facebook_oauth.FacebookOAuthError) as raised:
                facebook_oauth.complete_facebook_login(
                    "authorization-code",
                    "query-state",
                    "different-cookie-state",
                )

        self.assertEqual(raised.exception.status_code, 400)
        meta_request.assert_not_called()

    def test_expired_state_is_rejected_before_meta_api_request(self):
        state = "{}.{}".format(
            int(time.time()) - facebook_oauth.OAUTH_STATE_TTL_SECONDS - 1,
            "old-state",
        )
        with (
            patch.dict(os.environ, TEST_ENV, clear=False),
            patch.object(facebook_oauth, "_open_meta_request") as meta_request,
        ):
            with self.assertRaises(facebook_oauth.FacebookOAuthError) as raised:
                facebook_oauth.complete_facebook_login("code", state, state)

        self.assertEqual(raised.exception.status_code, 400)
        meta_request.assert_not_called()

    def test_code_exchange_and_profile_lookup_use_mocked_meta_responses(self):
        requests = []
        responses = [
            FakeResponse(
                {
                    "access_token": "mock-user-access-token",
                    "token_type": "bearer",
                    "expires_in": 3600,
                }
            ),
            FakeResponse({"id": "meta-user-42", "name": "Test Meta User"}),
        ]

        def fake_urlopen(request, timeout):
            requests.append(request)
            self.assertEqual(timeout, facebook_oauth.OAUTH_TIMEOUT_SECONDS)
            return responses.pop(0)

        with (
            patch.dict(os.environ, TEST_ENV, clear=False),
            patch.object(
                facebook_oauth,
                "_open_meta_request",
                side_effect=fake_urlopen,
            ),
        ):
            state = self.valid_state()
            profile = facebook_oauth.complete_facebook_login(
                "mock-authorization-code",
                state,
                state,
            )

        self.assertEqual(
            profile,
            facebook_oauth.FacebookProfile(
                user_id="facebook:test-meta-app-id:meta-user-42",
                user_name="Test Meta User",
                authority="test-meta-app-id",
                subject="meta-user-42",
            ),
        )
        self.assertEqual(len(requests), 2)

        exchange_request = requests[0]
        exchange_url = urlsplit(exchange_request.full_url)
        self.assertTrue(exchange_url.path.endswith("/v27.0/oauth/access_token"))
        self.assertEqual(exchange_request.get_method(), "GET")
        exchange_params = parse_qs(exchange_url.query)
        self.assertEqual(exchange_params["code"], ["mock-authorization-code"])
        self.assertEqual(
            exchange_params["client_secret"],
            ["test-meta-app-secret"],
        )

        profile_request = requests[1]
        self.assertTrue(profile_request.full_url.endswith("/v27.0/me?fields=id%2Cname"))
        self.assertEqual(
            profile_request.get_header("Authorization"),
            "Bearer mock-user-access-token",
        )
        self.assertNotIn("mock-user-access-token", profile_request.full_url)

    def test_configured_page_is_found_after_safe_cursor_pagination(self):
        requests = []
        responses = [
            FakeResponse(
                {"access_token": "mock-user-access-token", "token_type": "bearer"}
            ),
            FakeResponse({"id": "meta-user-42", "name": "Test Meta User"}),
            FakeResponse(
                {
                    "data": [{"id": "another-page", "access_token": "other-token"}],
                    "paging": {
                        "cursors": {"after": "next / cursor"},
                        "next": "https://graph.facebook.com/untrusted-next-link",
                    },
                }
            ),
            FakeResponse(
                {
                    "data": [
                        {
                            "id": "test-page-id",
                            "access_token": "matching-page-access-token",
                        }
                    ]
                }
            ),
        ]

        def fake_urlopen(request, timeout):
            requests.append(request)
            self.assertEqual(timeout, facebook_oauth.OAUTH_TIMEOUT_SECONDS)
            return responses.pop(0)

        with (
            patch.dict(os.environ, TEST_ENV, clear=False),
            patch.object(
                facebook_oauth,
                "_open_meta_request",
                side_effect=fake_urlopen,
            ),
        ):
            state = self.valid_state()
            profile, page_token = facebook_oauth.complete_facebook_login_with_page(
                "mock-authorization-code",
                state,
                state,
                "test-page-id",
            )

        self.assertEqual(profile.subject, "meta-user-42")
        self.assertEqual(page_token, "matching-page-access-token")
        self.assertEqual(len(requests), 4)
        first_page_request, second_page_request = requests[2:]
        first_page_url = urlsplit(first_page_request.full_url)
        second_page_url = urlsplit(second_page_request.full_url)
        self.assertEqual(first_page_url.path, "/v27.0/me/accounts")
        self.assertEqual(
            parse_qs(first_page_url.query),
            {"fields": ["id,access_token"], "limit": ["100"]},
        )
        self.assertEqual(
            parse_qs(second_page_url.query)["after"],
            ["next / cursor"],
        )
        for request in (first_page_request, second_page_request):
            self.assertEqual(
                request.get_header("Authorization"),
                "Bearer mock-user-access-token",
            )
            self.assertNotIn(
                "matching-page-access-token",
                request.full_url,
            )
        self.assertNotIn(
            "untrusted-next-link",
            second_page_request.full_url,
        )

    def test_connection_page_listing_filters_tasks_and_uses_safe_pagination(self):
        requests = []
        responses = [
            FakeResponse(
                {
                    "data": [
                        {
                            "id": "page-create",
                            "name": "Create Page",
                            "access_token": "mock-create-page-token",
                            "tasks": ["CREATE_CONTENT"],
                        },
                        {
                            "id": "page-read-only",
                            "name": "Read Only Page",
                            "access_token": "mock-read-only-token",
                            "tasks": ["ANALYZE"],
                        },
                    ],
                    "paging": {
                        "cursors": {"after": "cursor-2"},
                        "next": "https://graph.facebook.com/untrusted",
                    },
                }
            ),
            FakeResponse(
                {
                    "data": [
                        {
                            "id": "page-manage",
                            "name": "Manage Page",
                            "access_token": "mock-manage-page-token",
                            "tasks": ["MANAGE"],
                        }
                    ]
                }
            ),
        ]

        def fake_urlopen(request, timeout):
            requests.append(request)
            self.assertEqual(timeout, facebook_oauth.OAUTH_TIMEOUT_SECONDS)
            return responses.pop(0)

        with (
            patch.dict(os.environ, TEST_ENV, clear=False),
            patch.object(
                facebook_oauth,
                "_open_meta_request",
                side_effect=fake_urlopen,
            ),
        ):
            pages = facebook_oauth.get_facebook_pages_for_connection(
                "mock-user-access-token"
            )

        self.assertEqual(
            [(page.page_id, page.page_name, page.tasks) for page in pages],
            [
                ("page-create", "Create Page", ("CREATE_CONTENT",)),
                ("page-manage", "Manage Page", ("MANAGE",)),
            ],
        )
        self.assertEqual(len(requests), 2)
        first_url = urlsplit(requests[0].full_url)
        second_url = urlsplit(requests[1].full_url)
        self.assertEqual(first_url.path, "/v27.0/me/accounts")
        self.assertEqual(
            parse_qs(first_url.query),
            {"fields": ["id,name,access_token,tasks"], "limit": ["100"]},
        )
        self.assertEqual(parse_qs(second_url.query)["after"], ["cursor-2"])
        for request in requests:
            self.assertEqual(
                request.get_header("Authorization"),
                "Bearer mock-user-access-token",
            )
            self.assertNotIn("mock-user-access-token", request.full_url)
            self.assertNotIn("mock-create-page-token", request.full_url)
            self.assertNotIn("mock-manage-page-token", request.full_url)
        self.assertNotIn("untrusted", requests[1].full_url)

    def test_page_connection_diagnostics_aggregates_only_permission_and_task_counts(self):
        requests = []
        responses = [
            FakeResponse(
                {
                    "data": [
                        {"permission": "pages_show_list", "status": "granted"},
                        {
                            "permission": "pages_read_engagement",
                            "status": "declined",
                        },
                        {"permission": "pages_manage_posts", "status": "granted"},
                        {
                            "permission": "pages_read_user_content",
                            "status": "granted",
                        },
                    ]
                }
            ),
            FakeResponse(
                {
                    "data": [
                        {
                            "id": "private-page-1",
                            "name": "Private Page One",
                            "access_token": "private-page-token-1",
                            "tasks": ["CREATE_CONTENT"],
                        },
                        {
                            "id": "private-page-2",
                            "name": "Private Page Two",
                            "access_token": "private-page-token-2",
                        },
                        {
                            "id": "private-page-3",
                            "name": "Private Page Three",
                            "access_token": "private-page-token-3",
                            "tasks": ["ANALYZE"],
                        },
                    ],
                    "paging": {
                        "cursors": {"after": "next-cursor"},
                        "next": "https://graph.facebook.com/untrusted",
                    },
                }
            ),
            FakeResponse(
                {
                    "data": [
                        {
                            "id": "private-page-4",
                            "name": "Private Page Four",
                            "access_token": "private-page-token-4",
                            "tasks": ["MANAGE"],
                        }
                    ]
                }
            ),
        ]

        def fake_urlopen(request, timeout):
            requests.append(request)
            self.assertEqual(timeout, facebook_oauth.OAUTH_TIMEOUT_SECONDS)
            return responses.pop(0)

        with (
            patch.dict(os.environ, TEST_ENV, clear=False),
            patch.object(
                facebook_oauth,
                "_open_meta_request",
                side_effect=fake_urlopen,
            ),
        ):
            diagnostics = facebook_oauth.get_facebook_page_connection_diagnostics(
                "private-user-access-token"
            )

        self.assertEqual(
            diagnostics,
            facebook_oauth.FacebookPageConnectionDiagnostics(
                pages_show_list="granted",
                pages_read_engagement="declined",
                pages_manage_posts="granted",
                pages_read_user_content="granted",
                total_raw_pages=4,
                pages_with_valid_tasks=3,
                pages_with_publish_tasks=2,
                pages_excluded_by_eligibility=2,
            ),
        )
        self.assertEqual(len(requests), 3)
        permission_url = urlsplit(requests[0].full_url)
        pages_url = urlsplit(requests[1].full_url)
        next_pages_url = urlsplit(requests[2].full_url)
        self.assertEqual(permission_url.path, "/v27.0/me/permissions")
        self.assertEqual(
            parse_qs(permission_url.query),
            {"fields": ["permission,status"], "limit": ["100"]},
        )
        self.assertEqual(pages_url.path, "/v27.0/me/accounts")
        self.assertEqual(
            parse_qs(pages_url.query),
            {"fields": ["id,name,access_token,tasks"], "limit": ["100"]},
        )
        self.assertEqual(
            parse_qs(next_pages_url.query)["after"],
            ["next-cursor"],
        )
        for request in requests:
            self.assertEqual(
                request.get_header("Authorization"),
                "Bearer private-user-access-token",
            )
            self.assertNotIn("private-user-access-token", request.full_url)
            self.assertNotIn("private-page-token", request.full_url)
        self.assertNotIn("untrusted", requests[2].full_url)

    def test_page_connection_diagnostics_report_missing_feed_read_permission(self):
        responses = [
            FakeResponse(
                {
                    "data": [
                        {"permission": "pages_show_list", "status": "granted"},
                    ]
                }
            ),
            FakeResponse({"data": []}),
        ]

        def fake_urlopen(_request, timeout):
            self.assertEqual(timeout, facebook_oauth.OAUTH_TIMEOUT_SECONDS)
            return responses.pop(0)

        with (
            patch.dict(os.environ, TEST_ENV, clear=False),
            patch.object(
                facebook_oauth,
                "_open_meta_request",
                side_effect=fake_urlopen,
            ),
        ):
            diagnostics = facebook_oauth.get_facebook_page_connection_diagnostics(
                "private-user-access-token"
            )

        self.assertEqual(diagnostics.pages_read_user_content, "not_returned")

    def test_page_connection_diagnostics_surfaces_meta_errors_without_raw_details(self):
        response = FakeResponse(
            {
                "error": {
                    "message": "private token diagnostic detail",
                    "type": "OAuthException",
                }
            }
        )
        with (
            patch.dict(os.environ, TEST_ENV, clear=False),
            patch.object(
                facebook_oauth,
                "_open_meta_request",
                return_value=response,
            ),
        ):
            with self.assertRaises(facebook_oauth.FacebookOAuthError) as raised:
                facebook_oauth.get_facebook_page_connection_diagnostics(
                    "private-user-access-token"
                )

        self.assertEqual(raised.exception.status_code, 403)
        self.assertNotIn("private token", raised.exception.message)

    def test_missing_configured_page_returns_safe_permission_error(self):
        responses = [
            FakeResponse(
                {"access_token": "mock-user-access-token", "token_type": "bearer"}
            ),
            FakeResponse({"id": "meta-user-42", "name": "Test Meta User"}),
            FakeResponse({"data": [{"id": "different-page", "access_token": "token"}]}),
        ]
        with (
            patch.dict(os.environ, TEST_ENV, clear=False),
            patch.object(
                facebook_oauth,
                "_open_meta_request",
                side_effect=responses,
            ),
        ):
            state = self.valid_state()
            with self.assertRaises(facebook_oauth.FacebookOAuthError) as raised:
                facebook_oauth.complete_facebook_login_with_page(
                    "mock-authorization-code",
                    state,
                    state,
                    "test-page-id",
                )

        self.assertEqual(raised.exception.status_code, 403)
        self.assertIn("required Page permissions", raised.exception.message)
        self.assertNotIn("mock-user-access-token", raised.exception.message)
        self.assertNotIn("token", raised.exception.message)

    def test_missing_page_permissions_return_safe_error(self):
        requests = []
        responses = [
            FakeResponse(
                {"access_token": "mock-user-access-token", "token_type": "bearer"}
            ),
            FakeResponse({"id": "meta-user-42", "name": "Test Meta User"}),
        ]

        def fake_urlopen(request, timeout):
            requests.append(request)
            if responses:
                return responses.pop(0)
            raise facebook_oauth.HTTPError(
                request.full_url,
                400,
                "Bad Request",
                {},
                None,
            )

        with (
            patch.dict(os.environ, TEST_ENV, clear=False),
            patch.object(
                facebook_oauth,
                "_open_meta_request",
                side_effect=fake_urlopen,
            ),
        ):
            state = self.valid_state()
            with self.assertRaises(facebook_oauth.FacebookOAuthError) as raised:
                facebook_oauth.complete_facebook_login_with_page(
                    "mock-authorization-code",
                    state,
                    state,
                    "test-page-id",
                )

        self.assertEqual(raised.exception.status_code, 403)
        self.assertIn("required Page permissions", raised.exception.message)
        self.assertNotIn("mock-user-access-token", raised.exception.message)
        self.assertEqual(
            requests[-1].get_header("Authorization"),
            "Bearer mock-user-access-token",
        )

    def test_oauth_exchange_diagnostics_redact_secret_query_values(self):
        oauth_url = (
            "https://graph.facebook.com/v27.0/oauth/access_token?"
            "client_id=test-app&client_secret=private-app-secret&"
            "redirect_uri=https%3A%2F%2Fapi.example.test%2Fcallback&"
            "code=private-authorization-code"
        )
        redacted = facebook_oauth._redact_oauth_url_for_logging(oauth_url)

        self.assertIn("client_secret=%5BREDACTED%5D", redacted)
        self.assertIn("code=%5BREDACTED%5D", redacted)
        self.assertNotIn("private-app-secret", redacted)
        self.assertNotIn("private-authorization-code", redacted)

    def test_oauth_exchange_failure_logs_only_redacted_url(self):
        settings = facebook_oauth.FacebookOAuthSettings(
            app_id="test-app",
            app_secret="private-app-secret",
            redirect_uri="https://api.example.test/auth/facebook/callback",
            graph_api_version="v27.0",
        )

        def raise_http_error(request, timeout):
            raise facebook_oauth.HTTPError(
                request.full_url,
                401,
                "Unauthorized",
                {},
                None,
            )

        with (
            patch.object(facebook_oauth, "_open_meta_request", side_effect=raise_http_error),
            self.assertLogs(facebook_oauth.logger, level="WARNING") as captured,
        ):
            with self.assertRaises(facebook_oauth.FacebookOAuthError):
                facebook_oauth._exchange_authorization_code(
                    "private-authorization-code",
                    settings,
                )

        logged = "\n".join(captured.output)
        self.assertIn("%5BREDACTED%5D", logged)
        self.assertNotIn("private-app-secret", logged)
        self.assertNotIn("private-authorization-code", logged)

    def test_invalid_meta_profile_is_not_authenticated(self):
        responses = [
            FakeResponse(
                {"access_token": "mock-user-access-token", "token_type": "bearer"}
            ),
            FakeResponse({"id": "meta-user-42", "name": ""}),
        ]
        with (
            patch.dict(os.environ, TEST_ENV, clear=False),
            patch.object(
                facebook_oauth,
                "_open_meta_request",
                side_effect=responses,
            ),
        ):
            state = self.valid_state()
            with self.assertRaises(facebook_oauth.FacebookOAuthError) as raised:
                facebook_oauth.complete_facebook_login(
                    "authorization-code",
                    state,
                    state,
                )

        self.assertEqual(raised.exception.status_code, 401)


    def test_login_and_callback_set_secure_session_cookies(self):
        engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(engine)
        db = sessionmaker(bind=engine)()
        responses = [
            FakeResponse(
                {"access_token": "mock-user-access-token", "token_type": "bearer"}
            ),
            FakeResponse({"id": "meta-user-42", "name": "Test Meta User"}),
        ]
        with (
            patch.dict(
                os.environ,
                {**TEST_ENV, "FACEBOOK_PAGE_ID": ""},
                clear=False,
            ),
            patch.object(
                facebook_oauth,
                "_open_meta_request",
                side_effect=responses,
            ) as meta_request,
        ):
            login_response = main.facebook_login()
            authorization_params = parse_qs(
                urlsplit(login_response.headers["location"]).query
            )
            state = authorization_params["state"][0]
            state_cookie = SimpleCookie()
            state_cookie.load(login_response.headers["set-cookie"])

            callback_request = make_request(
                path="/auth/facebook/callback",
                query=urlencode({"code": "mock-code", "state": state}),
                cookies={
                    facebook_oauth.OAUTH_STATE_COOKIE: state_cookie[
                        facebook_oauth.OAUTH_STATE_COOKIE
                    ].value
                },
            )
            callback_response = main.facebook_callback(callback_request, db)

        self.assertEqual(callback_response.status_code, 200)
        self.assertEqual(meta_request.call_count, 2)
        self.assertEqual(
            [
                urlsplit(call.args[0].full_url).path
                for call in meta_request.call_args_list
            ],
            ["/v27.0/oauth/access_token", "/v27.0/me"],
        )
        self.assertEqual(
            json.loads(callback_response.body.decode("utf-8"))["user_id"],
            "facebook:test-meta-app-id:meta-user-42",
        )
        set_cookie_headers = [
            value.decode("latin-1")
            for name, value in callback_response.raw_headers
            if name.lower() == b"set-cookie"
        ]
        session_cookie = next(
            header
            for header in set_cookie_headers
            if header.startswith(f"{facebook_oauth.BACKEND_SESSION_COOKIE}=")
        )
        csrf_cookie = next(
            header
            for header in set_cookie_headers
            if header.startswith(f"{facebook_oauth.BACKEND_CSRF_COOKIE}=")
        )
        self.assertIn("httponly", session_cookie.casefold())
        self.assertIn("secure", session_cookie.casefold())
        self.assertIn("samesite=lax", session_cookie.casefold())
        self.assertNotIn("httponly", csrf_cookie.casefold())
        self.assertIn("secure", csrf_cookie.casefold())
        self.assertTrue(
            any(
                header.startswith(f"{facebook_oauth.OAUTH_STATE_COOKIE}=")
                and "max-age=0" in header.casefold()
                for header in set_cookie_headers
            )
        )
        persisted_sessions = db.query(BackendSessionRecord).all()
        self.assertEqual(len(persisted_sessions), 1)
        self.assertEqual(
            persisted_sessions[0].user_id,
            "facebook:test-meta-app-id:meta-user-42",
        )
        self.assertIsNotNone(persisted_sessions[0].internal_user_id)
        self.assertEqual(db.query(FacebookPageCredential).count(), 0)
        db.close()
        engine.dispose()


class BackendSessionAuthenticationTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(self.engine)
        self.session_factory = sessionmaker(bind=self.engine)
        self.session_local_patcher = patch.object(
            authentication,
            "SessionLocal",
            self.session_factory,
        )
        self.session_local_patcher.start()

    def tearDown(self):
        self.session_local_patcher.stop()
        self.engine.dispose()

    def request_with_session(self, token, csrf_token, method="GET", csrf_header=None):
        cookies = {facebook_oauth.BACKEND_SESSION_COOKIE: token}
        headers = {}
        if csrf_token:
            cookies[facebook_oauth.BACKEND_CSRF_COOKIE] = csrf_token
        if csrf_header:
            headers["X-CSRF-Token"] = csrf_header
        return make_request(method=method, cookies=cookies, headers=headers)

    def create_session(self, profile):
        with self.session_factory() as db:
            internal_user_id = authentication.resolve_internal_user_id(
                db,
                provider="facebook",
                authority=profile.authority,
                subject=profile.subject,
            )
            token, csrf_token, session_id, expires_at = (
                facebook_oauth.create_backend_session(profile, internal_user_id)
            )
            db.add(
                BackendSessionRecord(
                    session_id_hash=facebook_oauth.backend_session_id_hash(session_id),
                    user_id=profile.user_id,
                    internal_user_id=internal_user_id,
                    expires_at=datetime.fromtimestamp(expires_at, timezone.utc),
                )
            )
            db.commit()
        return token, csrf_token, session_id, internal_user_id

    def test_missing_credentials_returns_401_when_oidc_is_unconfigured(self):
        with (
            patch.dict(
                os.environ,
                {"OIDC_ISSUER": "", "OIDC_AUDIENCE": ""},
                clear=False,
            ),
            patch.object(
                authentication,
                "_oidc_settings",
                side_effect=AssertionError("OIDC settings must not be checked."),
            ),
        ):
            with self.assertRaises(HTTPException) as raised:
                main.get_current_user(make_request(), credentials=None)

        self.assertEqual(raised.exception.status_code, 401)
        self.assertEqual(raised.exception.detail, "Authentication required.")

    def test_bearer_token_still_requires_oidc_configuration(self):
        credentials = HTTPAuthorizationCredentials(
            scheme="Bearer",
            credentials="test-bearer-token",
        )
        with patch.dict(
            os.environ,
            {"OIDC_ISSUER": "", "OIDC_AUDIENCE": ""},
            clear=False,
        ):
            with self.assertRaises(HTTPException) as raised:
                main.get_current_user(make_request(), credentials=credentials)

        self.assertEqual(raised.exception.status_code, 503)
        self.assertEqual(
            raised.exception.detail,
            "OIDC authentication is not configured.",
        )

    def test_two_facebook_users_have_isolated_posts_across_sessions(self):
        responses = [
            FakeResponse(
                {"access_token": "mock-user-token-a-1", "token_type": "bearer"}
            ),
            FakeResponse({"id": "meta-user-a", "name": "Facebook User A"}),
            FakeResponse(
                {"access_token": "mock-user-token-b", "token_type": "bearer"}
            ),
            FakeResponse({"id": "meta-user-b", "name": "Facebook User B"}),
            FakeResponse(
                {"access_token": "mock-user-token-a-2", "token_type": "bearer"}
            ),
            FakeResponse({"id": "meta-user-a", "name": "Facebook User A"}),
        ]

        def login():
            login_response = main.facebook_login()
            authorization_params = parse_qs(
                urlsplit(login_response.headers["location"]).query
            )
            state = authorization_params["state"][0]
            state_cookie = SimpleCookie()
            state_cookie.load(login_response.headers["set-cookie"])

            callback_response = main.facebook_callback(
                make_request(
                    path="/auth/facebook/callback",
                    query=urlencode({"code": "mock-code", "state": state}),
                    cookies={
                        facebook_oauth.OAUTH_STATE_COOKIE: state_cookie[
                            facebook_oauth.OAUTH_STATE_COOKIE
                        ].value
                    },
                ),
                db,
            )
            self.assertEqual(callback_response.status_code, 200)

            callback_cookies = SimpleCookie()
            for name, value in callback_response.raw_headers:
                if name.lower() == b"set-cookie":
                    callback_cookies.load(value.decode("latin-1"))

            payload = json.loads(callback_response.body.decode("utf-8"))
            return payload, {
                facebook_oauth.BACKEND_SESSION_COOKIE: callback_cookies[
                    facebook_oauth.BACKEND_SESSION_COOKIE
                ].value,
                facebook_oauth.BACKEND_CSRF_COOKIE: callback_cookies[
                    facebook_oauth.BACKEND_CSRF_COOKIE
                ].value,
            }

        def authenticate(cookies, method="GET"):
            session_token = cookies[facebook_oauth.BACKEND_SESSION_COOKIE]
            csrf_token = cookies[facebook_oauth.BACKEND_CSRF_COOKIE]
            return main.get_current_user(
                self.request_with_session(
                    session_token,
                    csrf_token,
                    method=method,
                    csrf_header=csrf_token if method == "POST" else None,
                ),
                credentials=None,
            )

        def create_post(user, caption):
            return main.create_post(
                PostCreate(
                    caption=caption,
                    platform="instagram",
                    media_type="image",
                    media_url="https://cdn.example.com/test-image.jpg",
                ),
                db=db,
                current_user=user,
            )["post_id"]

        with (
            patch.dict(
                os.environ,
                {**TEST_ENV, "FACEBOOK_PAGE_ID": ""},
                clear=False,
            ),
            patch.object(
                facebook_oauth,
                "_open_meta_request",
                side_effect=responses,
            ) as meta_request,
            self.session_factory() as db,
        ):
            payload_a, cookies_a = login()
            user_a = authenticate(cookies_a, method="POST")
            post_a_id = create_post(user_a, "User A's post")

            payload_b, cookies_b = login()
            user_b = authenticate(cookies_b, method="POST")
            post_b_id = create_post(user_b, "User B's post")

            self.assertNotEqual(
                cookies_a[facebook_oauth.BACKEND_SESSION_COOKIE],
                cookies_b[facebook_oauth.BACKEND_SESSION_COOKIE],
            )
            self.assertNotEqual(
                cookies_a[facebook_oauth.BACKEND_CSRF_COOKIE],
                cookies_b[facebook_oauth.BACKEND_CSRF_COOKIE],
            )
            self.assertNotEqual(user_a.internal_user_id, user_b.internal_user_id)
            self.assertNotEqual(payload_a["user_id"], payload_b["user_id"])
            self.assertEqual(
                [
                    urlsplit(call.args[0].full_url).path
                    for call in meta_request.call_args_list
                ],
                [
                    "/v27.0/oauth/access_token",
                    "/v27.0/me",
                ]
                * 2,
            )

            logout_response = main.logout(
                self.request_with_session(
                    cookies_a[facebook_oauth.BACKEND_SESSION_COOKIE],
                    cookies_a[facebook_oauth.BACKEND_CSRF_COOKIE],
                    method="POST",
                    csrf_header=cookies_a[facebook_oauth.BACKEND_CSRF_COOKIE],
                ),
                db,
                user_a,
            )
            self.assertEqual(logout_response.status_code, 200)
            with self.assertRaises(HTTPException) as revoked_session:
                authenticate(cookies_a)
            self.assertEqual(revoked_session.exception.status_code, 401)

            user_b_after_logout = authenticate(cookies_b)
            self.assertEqual(
                user_b_after_logout.internal_user_id,
                user_b.internal_user_id,
            )

            history_b = main.get_post_history(
                page=1,
                page_size=20,
                db=db,
                current_user=user_b,
            )
            self.assertEqual(history_b["total"], 1)
            self.assertEqual(
                [item["post_id"] for item in history_b["items"]],
                [post_b_id],
            )
            self.assertEqual(
                main.get_post_by_id(post_b_id, db=db, current_user=user_b)["post_id"],
                post_b_id,
            )
            with self.assertRaises(HTTPException) as user_b_detail:
                main.get_post_by_id(post_a_id, db=db, current_user=user_b)
            self.assertEqual(user_b_detail.exception.status_code, 404)
            with self.assertRaises(HTTPException) as user_b_history:
                main.get_posts_by_user(
                    payload_a["user_id"],
                    page=1,
                    page_size=20,
                    db=db,
                    current_user=user_b,
                )
            self.assertEqual(user_b_history.exception.status_code, 404)

            payload_a_again, cookies_a_again = login()
            user_a_again = authenticate(cookies_a_again)
            self.assertEqual(payload_a_again["user_id"], payload_a["user_id"])
            self.assertEqual(user_a_again.internal_user_id, user_a.internal_user_id)
            self.assertEqual(db.query(User).count(), 2)
            self.assertEqual(db.query(UserIdentity).count(), 2)
            self.assertEqual(db.query(FacebookPageCredential).count(), 0)
            self.assertEqual(meta_request.call_count, 6)
            self.assertEqual(
                [
                    urlsplit(call.args[0].full_url).path
                    for call in meta_request.call_args_list
                ],
                [
                    "/v27.0/oauth/access_token",
                    "/v27.0/me",
                ]
                * 3,
            )
            self.assertNotEqual(
                cookies_a_again[facebook_oauth.BACKEND_SESSION_COOKIE],
                cookies_a[facebook_oauth.BACKEND_SESSION_COOKIE],
            )
            self.assertNotEqual(
                cookies_a_again[facebook_oauth.BACKEND_CSRF_COOKIE],
                cookies_a[facebook_oauth.BACKEND_CSRF_COOKIE],
            )
            self.assertEqual(
                authenticate(cookies_b).internal_user_id,
                user_b.internal_user_id,
            )

            history_a = main.get_post_history(
                page=1,
                page_size=20,
                db=db,
                current_user=user_a_again,
            )
            self.assertEqual(history_a["total"], 1)
            self.assertEqual(
                [item["post_id"] for item in history_a["items"]],
                [post_a_id],
            )
            self.assertEqual(
                main.get_post_by_id(
                    post_a_id,
                    db=db,
                    current_user=user_a_again,
                )["post_id"],
                post_a_id,
            )
            with self.assertRaises(HTTPException) as user_a_detail:
                main.get_post_by_id(post_b_id, db=db, current_user=user_a_again)
            self.assertEqual(user_a_detail.exception.status_code, 404)
            with self.assertRaises(HTTPException) as user_a_history:
                main.get_posts_by_user(
                    payload_b["user_id"],
                    page=1,
                    page_size=20,
                    db=db,
                    current_user=user_a_again,
                )
            self.assertEqual(user_a_history.exception.status_code, 404)

    def test_independent_testclient_cookie_jars_survive_other_users_logout(self):
        profile_a = facebook_oauth.FacebookProfile(
            user_id="facebook:test-meta-app-id:meta-user-a",
            user_name="Facebook User A",
            authority="test-meta-app-id",
            subject="meta-user-a",
        )
        profile_b = facebook_oauth.FacebookProfile(
            user_id="facebook:test-meta-app-id:meta-user-b",
            user_name="Facebook User B",
            authority="test-meta-app-id",
            subject="meta-user-b",
        )

        def test_db_dependency():
            with self.session_factory() as db:
                yield db

        previous_override = main.app.dependency_overrides.get(main.get_db)
        main.app.dependency_overrides[main.get_db] = test_db_dependency
        try:
            with patch.dict(os.environ, TEST_ENV, clear=False):
                token_a, csrf_a, _, _ = self.create_session(profile_a)
                token_b, csrf_b, _, _ = self.create_session(profile_b)

                with (
                    TestClient(main.app, base_url="https://testserver") as client_a,
                    TestClient(main.app, base_url="https://testserver") as client_b,
                ):
                    client_a.cookies.set(
                        facebook_oauth.BACKEND_SESSION_COOKIE,
                        token_a,
                        path="/",
                    )
                    client_a.cookies.set(
                        facebook_oauth.BACKEND_CSRF_COOKIE,
                        csrf_a,
                        path="/",
                    )
                    client_b.cookies.set(
                        facebook_oauth.BACKEND_SESSION_COOKIE,
                        token_b,
                        path="/",
                    )
                    client_b.cookies.set(
                        facebook_oauth.BACKEND_CSRF_COOKIE,
                        csrf_b,
                        path="/",
                    )

                    self.assertNotEqual(token_a, token_b)
                    history_a = client_a.get("/posts/history")
                    history_b = client_b.get("/posts/history")
                    self.assertEqual(history_a.status_code, 200, history_a.text)
                    self.assertEqual(history_b.status_code, 200, history_b.text)

                    logout_response = client_a.post(
                        "/auth/logout",
                        headers={"X-CSRF-Token": csrf_a},
                    )
                    self.assertEqual(logout_response.status_code, 200)
                    self.assertEqual(
                        client_a.get("/posts/history").status_code,
                        401,
                    )
                    self.assertEqual(client_b.get("/posts/history").status_code, 200)
        finally:
            if previous_override is None:
                main.app.dependency_overrides.pop(main.get_db, None)
            else:
                main.app.dependency_overrides[main.get_db] = previous_override

    def test_cookie_session_authenticates_safe_request(self):
        profile = facebook_oauth.FacebookProfile(
            user_id="facebook:test-meta-app-id:meta-user-42",
            user_name="Test Meta User",
            authority="test-meta-app-id",
            subject="meta-user-42",
        )
        with patch.dict(os.environ, TEST_ENV, clear=False):
            token, csrf_token, session_id, internal_user_id = self.create_session(profile)
            user = main.get_current_user(
                self.request_with_session(token, csrf_token),
                credentials=None,
            )

        self.assertEqual(
            user,
            AuthenticatedUser(
                user_id=profile.user_id,
                user_name=profile.user_name,
                internal_user_id=internal_user_id,
                session_id=session_id,
            ),
        )

    def test_cookie_session_requires_matching_csrf_for_post(self):
        profile = facebook_oauth.FacebookProfile(
            user_id="facebook:test-meta-app-id:meta-user-42",
            user_name="Test Meta User",
            authority="test-meta-app-id",
            subject="meta-user-42",
        )
        with patch.dict(os.environ, TEST_ENV, clear=False):
            token, csrf_token, _, _ = self.create_session(profile)
            with self.assertRaises(HTTPException) as missing_csrf:
                main.get_current_user(
                    self.request_with_session(token, csrf_token, method="POST"),
                    credentials=None,
                )
            with self.assertRaises(HTTPException) as missing_put_csrf:
                main.get_current_user(
                    self.request_with_session(token, csrf_token, method="PUT"),
                    credentials=None,
                )
            with self.assertRaises(HTTPException) as mismatched_csrf:
                main.get_current_user(
                    self.request_with_session(
                        token,
                        csrf_token,
                        method="POST",
                        csrf_header="incorrect",
                    ),
                    credentials=None,
                )
            user = main.get_current_user(
                self.request_with_session(
                    token,
                    csrf_token,
                    method="POST",
                    csrf_header=csrf_token,
                ),
                credentials=None,
            )
            with self.session_factory() as db:
                response = main.start_facebook_page_connection(
                    db=db,
                    current_user=user,
                )

        self.assertEqual(missing_csrf.exception.status_code, 403)
        self.assertEqual(missing_put_csrf.exception.status_code, 403)
        self.assertEqual(mismatched_csrf.exception.status_code, 403)
        self.assertEqual(user.user_id, profile.user_id)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            json.loads(response.body),
            {"continuation_url": "/integrations/facebook/continue"},
        )

    def test_tampered_session_is_rejected(self):
        profile = facebook_oauth.FacebookProfile(
            user_id="facebook:test-meta-app-id:meta-user-42",
            user_name="Test Meta User",
            authority="test-meta-app-id",
            subject="meta-user-42",
        )
        with patch.dict(os.environ, TEST_ENV, clear=False):
            token, csrf_token, _, _ = self.create_session(profile)
            tampered_token = token[:-1] + ("a" if token[-1] != "a" else "b")
            with self.assertRaises(HTTPException) as raised:
                main.get_current_user(
                    self.request_with_session(tampered_token, csrf_token),
                    credentials=None,
                )

        self.assertEqual(raised.exception.status_code, 401)


    def test_logout_revokes_server_side_session_immediately(self):
        profile = facebook_oauth.FacebookProfile(
            user_id="facebook:test-meta-app-id:meta-user-42",
            user_name="Test Meta User",
            authority="test-meta-app-id",
            subject="meta-user-42",
        )
        with patch.dict(os.environ, TEST_ENV, clear=False):
            token, csrf_token, _, _ = self.create_session(profile)
            request = self.request_with_session(token, csrf_token)
            authenticated_user = main.get_current_user(request, credentials=None)
            self.assertEqual(authenticated_user.user_id, profile.user_id)

            with self.session_factory() as db:
                response = main.logout(
                    self.request_with_session(token, csrf_token, method="POST"),
                    db,
                    authenticated_user,
                )
                self.assertEqual(response.status_code, 200)

            with self.assertRaises(HTTPException) as raised:
                main.get_current_user(request, credentials=None)

        self.assertEqual(raised.exception.status_code, 401)

    def test_mixed_auth_logout_revokes_matching_facebook_session(self):
        profile = facebook_oauth.FacebookProfile(
            user_id="facebook:test-meta-app-id:meta-user-42",
            user_name="Test Meta User",
            authority="test-meta-app-id",
            subject="meta-user-42",
        )
        bearer = HTTPAuthorizationCredentials(
            scheme="Bearer",
            credentials="oidc-token",
        )

        with patch.dict(os.environ, TEST_ENV, clear=False):
            token, csrf_token, session_id, internal_user_id = self.create_session(profile)
            request = self.request_with_session(token, csrf_token, method="POST")
            with patch.object(
                authentication,
                "_authenticate_oidc",
                return_value=AuthenticatedUser(
                    "oidc-subject-for-same-internal-user",
                    "OIDC User",
                    internal_user_id,
                ),
            ):
                current_user = main.get_current_user(request, credentials=bearer)
                self.assertIsNone(current_user.session_id)
                with self.session_factory() as db:
                    response = main.logout(request, db, current_user)
                    self.assertEqual(response.status_code, 200)

        with self.session_factory() as db:
            record = db.get(
                BackendSessionRecord,
                facebook_oauth.backend_session_id_hash(session_id),
            )
        self.assertIsNotNone(record.revoked_at)

    def test_mixed_auth_logout_does_not_revoke_another_users_session(self):
        profile = facebook_oauth.FacebookProfile(
            user_id="facebook:test-meta-app-id:meta-user-42",
            user_name="Test Meta User",
            authority="test-meta-app-id",
            subject="meta-user-42",
        )
        bearer = HTTPAuthorizationCredentials(
            scheme="Bearer",
            credentials="oidc-token",
        )

        with patch.dict(os.environ, TEST_ENV, clear=False):
            token, csrf_token, session_id, _ = self.create_session(profile)
            request = self.request_with_session(token, csrf_token, method="POST")
            with patch.object(
                authentication,
                "_authenticate_oidc",
                return_value=AuthenticatedUser(
                    "different-user",
                    "Other User",
                    "00000000-0000-4000-8000-000000000099",
                ),
            ):
                current_user = main.get_current_user(request, credentials=bearer)
                with self.session_factory() as db:
                    response = main.logout(request, db, current_user)
                    self.assertEqual(response.status_code, 200)

        with self.session_factory() as db:
            record = db.get(
                BackendSessionRecord,
                facebook_oauth.backend_session_id_hash(session_id),
            )
        self.assertIsNone(record.revoked_at)

    def test_oidc_bearer_still_takes_precedence_over_cookie_session(self):
        with patch.dict(os.environ, TEST_ENV, clear=False):
            profile = facebook_oauth.FacebookProfile(
                user_id="facebook:test-meta-app-id:meta-user-42",
                user_name="Test Meta User",
                authority="test-meta-app-id",
                subject="meta-user-42",
            )
            token, csrf_token, _, _ = self.create_session(profile)
            request = make_request(
                cookies={
                    facebook_oauth.BACKEND_SESSION_COOKIE: token,
                    facebook_oauth.BACKEND_CSRF_COOKIE: csrf_token,
                }
            )
            with patch.object(
                authentication,
                "_authenticate_oidc",
                return_value=AuthenticatedUser(
                    "oidc-subject",
                    "OIDC User",
                    "00000000-0000-4000-8000-000000000005",
                ),
            ) as oidc_auth:
                user = main.get_current_user(
                    request,
                    credentials=HTTPAuthorizationCredentials(
                        scheme="Bearer",
                        credentials="oidc-token",
                    ),
                )

        self.assertEqual(user.user_id, "oidc-subject")
        oidc_auth.assert_called_once()

    def test_expired_session_is_rejected(self):
        key = TEST_ENV["BACKEND_SESSION_SIGNING_KEY"]
        expired_token = jwt.encode(
            {
                "iss": facebook_oauth.BACKEND_SESSION_ISSUER,
                "aud": facebook_oauth.BACKEND_SESSION_AUDIENCE,
                "sub": "facebook:test-meta-app-id:meta-user-42",
                "name": "Test Meta User",
                "csrf": "csrf-value",
                "jti": secrets.token_urlsafe(32),
                "iat": int(time.time()) - 120,
                "exp": int(time.time()) - 60,
            },
            key,
            algorithm="HS256",
        )
        with patch.dict(os.environ, TEST_ENV, clear=False):
            with self.assertRaises(HTTPException) as raised:
                main.get_current_user(
                    self.request_with_session(expired_token, "csrf-value"),
                    credentials=None,
                )

        self.assertEqual(raised.exception.status_code, 401)


class SwaggerDocumentationTests(unittest.TestCase):
    def test_swagger_docs_configure_same_origin_csrf_interceptor(self):
        response = main.swagger_ui_html()
        html = response.body.decode("utf-8")

        self.assertEqual(response.status_code, 200)
        self.assertIn("requestInterceptor: function(request)", html)
        self.assertNotIn('"requestInterceptor":', html)
        self.assertIn('["POST", "PUT", "PATCH", "DELETE"]', html)
        self.assertIn(
            "requestUrl.origin !== window.location.origin",
            html,
        )
        self.assertIn("document.cookie", html)
        self.assertIn('request.headers["X-CSRF-Token"] = csrfToken;', html)

        route_paths = {route.path for route in main.app.routes if hasattr(route, "path")}
        self.assertIn("/docs", route_paths)
        self.assertIn("/openapi.json", route_paths)
        self.assertIn("/auth/facebook/callback", route_paths)

        openapi = main.app.openapi()
        post_create_schema_ref = openapi["paths"]["/posts/create"]["post"][
            "requestBody"
        ]["content"]["application/json"]["schema"]["$ref"]
        post_create_schema_name = post_create_schema_ref.rsplit("/", 1)[-1]
        post_create_schema = openapi["components"]["schemas"][
            post_create_schema_name
        ]
        self.assertIn("platform", post_create_schema["required"])
        self.assertEqual(
            post_create_schema["properties"]["platform"]["enum"],
            ["instagram", "facebook"],
        )
