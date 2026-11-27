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
import facebook_oauth
import jwt
import main
from authentication import AuthenticatedUser
from database import Base
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from models import BackendSessionRecord
from starlette.requests import Request


TEST_ENV = {
    "FACEBOOK_APP_ID": "test-meta-app-id",
    "FACEBOOK_APP_SECRET": "test-meta-app-secret",
    "FACEBOOK_OAUTH_REDIRECT_URI": "https://api.example.test/auth/facebook/callback",
    "FACEBOOK_GRAPH_API_VERSION": "v27.0",
    "BACKEND_SESSION_SIGNING_KEY": "test-session-signing-key-that-is-at-least-32-bytes",
}


class FakeResponse:
    status = 200

    def __init__(self, payload):
        self.payload = json.dumps(payload).encode("utf-8")

    def read(self):
        return self.payload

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

    def test_login_url_uses_configured_callback_and_public_profile_scope(self):
        with patch.dict(os.environ, TEST_ENV, clear=False):
            authorization_url, state = facebook_oauth.begin_facebook_login()

        params = parse_qs(urlsplit(authorization_url).query)
        self.assertEqual(params["client_id"], ["test-meta-app-id"])
        self.assertEqual(
            params["redirect_uri"],
            [TEST_ENV["FACEBOOK_OAUTH_REDIRECT_URI"]],
        )
        self.assertEqual(params["scope"], ["public_profile"])
        self.assertEqual(params["response_type"], ["code"])
        self.assertEqual(params["state"], [state])
        self.assertGreaterEqual(len(state), 40)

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
            patch.dict(os.environ, TEST_ENV, clear=False),
            patch.object(
                facebook_oauth,
                "_open_meta_request",
                side_effect=responses,
            ),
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
        db.close()
        engine.dispose()


class BackendSessionAuthenticationTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")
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
        token, csrf_token, session_id, expires_at = (
            facebook_oauth.create_backend_session(profile)
        )
        with self.session_factory() as db:
            db.add(
                BackendSessionRecord(
                    session_id_hash=facebook_oauth.backend_session_id_hash(session_id),
                    user_id=profile.user_id,
                    expires_at=datetime.fromtimestamp(expires_at, timezone.utc),
                )
            )
            db.commit()
        return token, csrf_token, session_id

    def test_cookie_session_authenticates_safe_request(self):
        profile = facebook_oauth.FacebookProfile(
            user_id="facebook:test-meta-app-id:meta-user-42",
            user_name="Test Meta User",
        )
        with patch.dict(os.environ, TEST_ENV, clear=False):
            token, csrf_token, session_id = self.create_session(profile)
            user = main.get_current_user(
                self.request_with_session(token, csrf_token),
                credentials=None,
            )

        self.assertEqual(
            user,
            AuthenticatedUser(
                user_id=profile.user_id,
                user_name=profile.user_name,
                session_id=session_id,
            ),
        )

    def test_cookie_session_requires_matching_csrf_for_post(self):
        profile = facebook_oauth.FacebookProfile(
            user_id="facebook:test-meta-app-id:meta-user-42",
            user_name="Test Meta User",
        )
        with patch.dict(os.environ, TEST_ENV, clear=False):
            token, csrf_token, _ = self.create_session(profile)
            with self.assertRaises(HTTPException) as missing_csrf:
                main.get_current_user(
                    self.request_with_session(token, csrf_token, method="POST"),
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

        self.assertEqual(missing_csrf.exception.status_code, 403)
        self.assertEqual(mismatched_csrf.exception.status_code, 403)
        self.assertEqual(user.user_id, profile.user_id)

    def test_tampered_session_is_rejected(self):
        profile = facebook_oauth.FacebookProfile(
            user_id="facebook:test-meta-app-id:meta-user-42",
            user_name="Test Meta User",
        )
        with patch.dict(os.environ, TEST_ENV, clear=False):
            token, csrf_token, _ = self.create_session(profile)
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
        )
        with patch.dict(os.environ, TEST_ENV, clear=False):
            token, csrf_token, _ = self.create_session(profile)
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
        )
        bearer = HTTPAuthorizationCredentials(
            scheme="Bearer",
            credentials="oidc-token",
        )

        with patch.dict(os.environ, TEST_ENV, clear=False):
            token, csrf_token, session_id = self.create_session(profile)
            request = self.request_with_session(token, csrf_token, method="POST")
            with patch.object(
                authentication,
                "_authenticate_oidc",
                return_value=AuthenticatedUser(profile.user_id, profile.user_name),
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
        )
        bearer = HTTPAuthorizationCredentials(
            scheme="Bearer",
            credentials="oidc-token",
        )

        with patch.dict(os.environ, TEST_ENV, clear=False):
            token, csrf_token, session_id = self.create_session(profile)
            request = self.request_with_session(token, csrf_token, method="POST")
            with patch.object(
                authentication,
                "_authenticate_oidc",
                return_value=AuthenticatedUser("different-user", "Other User"),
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
            request = make_request(
                cookies={facebook_oauth.BACKEND_SESSION_COOKIE: "invalid-cookie"}
            )
            with patch.object(
                authentication,
                "_authenticate_oidc",
                return_value=AuthenticatedUser("oidc-subject", "OIDC User"),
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
