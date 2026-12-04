import base64
import json
import os
import unittest
from datetime import datetime, timedelta, timezone
from http.cookies import SimpleCookie
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import uuid4
from unittest.mock import patch

from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker
from starlette.requests import Request
from fastapi import HTTPException

import facebook_oauth
import main
from authentication import AuthenticatedUser
from database import Base
from facebook_credentials import get_facebook_page_access_token, store_facebook_page_credential
from models import (
    BackendSessionRecord,
    FacebookOAuthConnectionState,
    FacebookOAuthPendingConnection,
    FacebookPageCredential,
    Post,
    User,
)


TEST_ENV = {
    "FACEBOOK_APP_ID": "test-meta-app-id",
    "FACEBOOK_APP_SECRET": "test-meta-app-secret",
    "FACEBOOK_OAUTH_REDIRECT_URI": "https://api.example.test/auth/facebook/callback",
    "FACEBOOK_LOGIN_CONFIG_ID": "",
    "FACEBOOK_PAGE_CONNECTION_LOGIN_CONFIG_ID": "",
    "FACEBOOK_PAGE_CONNECTION_DIAGNOSTICS_ENABLED": "",
    "FACEBOOK_PAGE_CONNECTION_REDIRECT_URI": (
        "https://api.example.test/integrations/facebook/callback"
    ),
    "FACEBOOK_GRAPH_API_VERSION": "v27.0",
    "FACEBOOK_PAGE_TOKEN_ENCRYPTION_KEY": base64.b64encode(bytes(range(32))).decode(
        "ascii"
    ),
    "BACKEND_SESSION_SIGNING_KEY": "test-session-signing-key-that-is-at-least-32-bytes",
}
STATE_COOKIE = facebook_oauth.FACEBOOK_PAGE_CONNECTION_STATE_COOKIE


def make_request(method="GET", path="/", query="", cookies=None):
    headers = []
    cookie_header = "; ".join(
        "{}={}".format(name, value) for name, value in (cookies or {}).items()
    )
    if cookie_header:
        headers.append((b"cookie", cookie_header.encode("ascii")))
    return Request(
        {
            "type": "http",
            "method": method,
            "scheme": "https",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": query.encode("ascii"),
            "headers": headers,
        }
    )


class FacebookConnectionAPITests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")

        @event.listens_for(self.engine, "connect")
        def enable_foreign_keys(connection, _record):
            cursor = connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        Base.metadata.create_all(self.engine)
        self.session_factory = sessionmaker(bind=self.engine)
        self.db = self.session_factory()
        self.owner_id = self.add_user()
        self.session_id = "backend-session-owner-a"
        self.add_backend_session(self.owner_id, self.session_id)
        self.user = self.authenticated_user(self.owner_id, self.session_id)

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def add_user(self):
        user_id = str(uuid4())
        self.db.add(User(id=user_id))
        self.db.flush()
        return user_id

    def add_backend_session(self, owner_id, session_id):
        self.db.add(
            BackendSessionRecord(
                session_id_hash=facebook_oauth.backend_session_id_hash(session_id),
                user_id="facebook:test-app:subject",
                internal_user_id=owner_id,
                expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            )
        )
        self.db.commit()

    def authenticated_user(self, owner_id, session_id):
        return AuthenticatedUser(
            user_id="facebook:test-app:subject",
            user_name="Test User",
            internal_user_id=owner_id,
            session_id=session_id,
        )

    def start_flow(self, user=None):
        response = main.start_facebook_page_connection(
            db=self.db,
            current_user=user or self.user,
        )
        self.assertEqual(response.status_code, 200)
        payload = json.loads(response.body)
        self.assertEqual(
            payload,
            {"continuation_url": "/integrations/facebook/continue"},
        )
        cookies = SimpleCookie()
        for name, value in response.raw_headers:
            if name.lower() == b"set-cookie":
                cookies.load(value.decode("latin-1"))
        self.assertIn(STATE_COOKIE, cookies)
        self.assertTrue(cookies[STATE_COOKIE]["httponly"])
        self.assertTrue(cookies[STATE_COOKIE]["secure"])
        self.assertEqual(cookies[STATE_COOKIE]["samesite"], "lax")
        state_cookie = cookies[STATE_COOKIE].value
        self.assertNotIn(state_cookie.encode("ascii"), response.body)
        return state_cookie, state_cookie

    def continue_flow(self, state_cookie, user=None, query=""):
        return main.continue_facebook_page_connection(
            request=make_request(
                path="/integrations/facebook/continue",
                query=query,
                cookies={STATE_COOKIE: state_cookie},
            ),
            db=self.db,
            current_user=user or self.user,
        )

    def complete_flow(self, state, state_cookie, user=None, code="mock-code"):
        request = make_request(
            path="/integrations/facebook/callback",
            query=urlencode({"code": code, "state": state}),
            cookies={STATE_COOKIE: state_cookie},
        )
        response = main.facebook_page_connection_callback(
            request=request,
            db=self.db,
            current_user=user or self.user,
        )
        self.assertEqual(request.scope["query_string"], b"")
        return response

    @patch.dict(os.environ, TEST_ENV, clear=False)
    def test_start_returns_json_and_continue_redirects_to_fixed_meta_origin(self):
        state, state_cookie = self.start_flow()
        self.assertEqual(state, state_cookie)

        response = self.continue_flow(
            state_cookie,
            query=urlencode({"next": "https://attacker.example"}),
        )
        self.assertEqual(response.status_code, 302)
        redirect_url = urlsplit(response.headers["location"])
        self.assertEqual(
            (redirect_url.scheme, redirect_url.netloc),
            ("https", "www.facebook.com"),
        )
        self.assertEqual(
            parse_qs(redirect_url.query)["state"],
            [state_cookie],
        )
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(response.headers["referrer-policy"], "no-referrer")

    @patch.dict(os.environ, TEST_ENV, clear=False)
    def test_continue_rejects_missing_cookie_and_sessionless_user(self):
        missing_cookie = main.continue_facebook_page_connection(
            request=make_request(path="/integrations/facebook/continue"),
            db=self.db,
            current_user=self.user,
        )
        self.assertEqual(missing_cookie.status_code, 400)
        self.assertTrue(
            any(
                name.lower() == b"set-cookie"
                and STATE_COOKIE.encode("ascii") in value
                and b"Max-Age=0" in value
                for name, value in missing_cookie.raw_headers
            )
        )

        with self.assertRaises(HTTPException) as no_session:
            self.continue_flow(
                "synthetic-invalid-state",
                user=self.authenticated_user(self.owner_id, None),
            )
        self.assertEqual(no_session.exception.status_code, 401)

    @patch.dict(os.environ, TEST_ENV, clear=False)
    def test_continue_rejects_cross_user_expired_and_consumed_state(self):
        state, state_cookie = self.start_flow()
        owner_b = self.add_user()
        self.add_backend_session(owner_b, "backend-session-owner-b")
        user_b = self.authenticated_user(owner_b, "backend-session-owner-b")
        cross_user = self.continue_flow(state_cookie, user=user_b)
        self.assertEqual(cross_user.status_code, 410)

        record = self.db.scalar(select(FacebookOAuthConnectionState))
        now = datetime.now(timezone.utc)
        record.created_at = now - timedelta(minutes=2)
        record.expires_at = now - timedelta(seconds=1)
        self.db.commit()
        expired = self.continue_flow(state_cookie)
        self.assertEqual(expired.status_code, 410)

        state, state_cookie = self.start_flow()
        with patch.object(
            main,
            "exchange_facebook_page_connection_code",
            return_value="mock-user-access-token",
        ):
            callback = self.complete_flow(state, state_cookie)
        self.assertEqual(callback.status_code, 200)
        consumed = self.continue_flow(state_cookie)
        self.assertEqual(consumed.status_code, 410)

    @patch.dict(os.environ, TEST_ENV, clear=False)
    def test_start_and_continue_do_not_return_or_log_sensitive_state(self):
        with (
            self.assertNoLogs(main.logger, level="DEBUG"),
            self.assertNoLogs(facebook_oauth.logger, level="DEBUG"),
        ):
            state, state_cookie = self.start_flow()
            continuation = self.continue_flow(state_cookie)

        start_body = json.dumps(
            {"continuation_url": "/integrations/facebook/continue"}
        ).encode("utf-8")
        self.assertNotIn(state.encode("ascii"), start_body)
        self.assertNotIn(b"mock-user-access-token", start_body)
        self.assertNotIn(b"authorization-code", start_body)
        self.assertEqual(state, state_cookie)
        self.assertEqual(continuation.status_code, 302)
        self.assertEqual(continuation.body, b"")

    @patch.dict(os.environ, TEST_ENV, clear=False)
    def test_multi_page_connection_flow_never_returns_tokens(self):
        state, state_cookie = self.start_flow()
        with patch.object(
            main,
            "exchange_facebook_page_connection_code",
            return_value="mock-user-access-token",
        ) as exchange:
            callback = self.complete_flow(state, state_cookie)
        exchange.assert_called_once_with("mock-code")
        self.assertEqual(callback.status_code, 200)
        self.assertNotIn(b"mock-user-access-token", callback.body)
        self.assertEqual(
            json.loads(callback.body),
            {
                "authorized": True,
                "next": "/integrations/facebook/pages/available",
            },
        )
        pending = self.db.scalar(select(FacebookOAuthPendingConnection))
        self.assertIsNotNone(pending)
        self.assertNotIn(
            b"mock-user-access-token",
            pending.encrypted_user_access_token,
        )

        pages = [
            facebook_oauth.FacebookPageAccess(
                "page-1",
                "Page One",
                "mock-page-token-one",
                ("CREATE_CONTENT",),
            ),
            facebook_oauth.FacebookPageAccess(
                "page-2",
                "Page Two",
                "mock-page-token-two",
                ("MANAGE",),
            ),
        ]
        with patch.object(
            main,
            "get_facebook_pages_for_connection",
            return_value=pages,
        ) as get_pages:
            available = main.get_available_facebook_pages(
                request=make_request(cookies={STATE_COOKIE: state_cookie}),
                db=self.db,
                current_user=self.user,
            )
            self.assertEqual(
                json.loads(available.body)["pages"],
                [
                    {"page_id": "page-1", "page_name": "Page One"},
                    {"page_id": "page-2", "page_name": "Page Two"},
                ],
            )
            request = make_request(
                method="POST",
                path="/integrations/facebook/connections",
                cookies={STATE_COOKIE: state_cookie},
            )
            connected = main.connect_facebook_pages(
                selection=main.FacebookPageSelection(
                    page_ids=["page-1", "page-2"]
                ),
                request=request,
                db=self.db,
                current_user=self.user,
            )

        self.assertEqual(get_pages.call_count, 2)
        self.assertEqual(connected.status_code, 200)
        self.assertNotIn(b"mock-page-token", connected.body)
        self.assertIn(b"max-age=0", b";".join(
            value for name, value in connected.raw_headers if name.lower() == b"set-cookie"
        ).lower())
        credentials = self.db.scalars(
            select(FacebookPageCredential).order_by(FacebookPageCredential.page_id)
        ).all()
        self.assertEqual([credential.page_id for credential in credentials], ["page-1", "page-2"])
        self.assertEqual(
            get_facebook_page_access_token(self.db, self.owner_id, "page-1"),
            "mock-page-token-one",
        )
        listing = main.get_facebook_connections(
            db=self.db,
            current_user=self.user,
        )
        self.assertNotIn(b"mock-page-token", listing.body)
        self.assertEqual(len(json.loads(listing.body)["connections"]), 2)

    @patch.dict(os.environ, TEST_ENV, clear=False)
    def test_unauthorized_page_selection_consumes_flow_without_storing(self):
        state, state_cookie = self.start_flow()
        with patch.object(
            main,
            "exchange_facebook_page_connection_code",
            return_value="mock-user-access-token",
        ):
            self.complete_flow(state, state_cookie)
        authorized_page = facebook_oauth.FacebookPageAccess(
            "authorized-page",
            "Authorized Page",
            "mock-page-token",
            ("CREATE_CONTENT",),
        )
        with patch.object(
            main,
            "get_facebook_pages_for_connection",
            return_value=[authorized_page],
        ):
            response = main.connect_facebook_pages(
                selection=main.FacebookPageSelection(page_ids=["other-users-page"]),
                request=make_request(cookies={STATE_COOKIE: state_cookie}),
                db=self.db,
                current_user=self.user,
            )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.db.query(FacebookPageCredential).count(), 0)
        replay = main.connect_facebook_pages(
            selection=main.FacebookPageSelection(page_ids=["authorized-page"]),
            request=make_request(cookies={STATE_COOKIE: state_cookie}),
            db=self.db,
            current_user=self.user,
        )
        self.assertEqual(replay.status_code, 410)

    @patch.dict(os.environ, TEST_ENV, clear=False)
    def test_state_expiry_and_replay_are_rejected_before_code_exchange(self):
        state, state_cookie = self.start_flow()
        record = self.db.get(
            FacebookOAuthConnectionState,
            self.db.scalar(select(FacebookOAuthConnectionState.state_hash)),
        )
        now = datetime.now(timezone.utc)
        record.created_at = now - timedelta(minutes=2)
        record.expires_at = now - timedelta(seconds=1)
        self.db.commit()
        with patch.object(
            main,
            "exchange_facebook_page_connection_code",
        ) as exchange:
            expired = self.complete_flow(state, state_cookie)
        self.assertEqual(expired.status_code, 400)
        exchange.assert_not_called()

        state, state_cookie = self.start_flow()
        with patch.object(
            main,
            "exchange_facebook_page_connection_code",
            return_value="mock-user-access-token",
        ) as exchange:
            first = self.complete_flow(state, state_cookie)
            replay = self.complete_flow(state, state_cookie)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(replay.status_code, 400)
        exchange.assert_called_once_with("mock-code")

    @patch.dict(os.environ, TEST_ENV, clear=False)
    def test_revoked_session_and_cross_user_access_are_rejected(self):
        state, state_cookie = self.start_flow()
        session_record = self.db.get(
            BackendSessionRecord,
            facebook_oauth.backend_session_id_hash(self.session_id),
        )
        session_record.revoked_at = datetime.now(timezone.utc)
        self.db.commit()
        with patch.object(
            main,
            "exchange_facebook_page_connection_code",
        ) as exchange:
            response = self.complete_flow(state, state_cookie)
        self.assertEqual(response.status_code, 400)
        exchange.assert_not_called()

        owner_b = self.add_user()
        self.add_backend_session(owner_b, "backend-session-owner-b")
        with patch.dict(os.environ, TEST_ENV, clear=False):
            store_facebook_page_credential(
                self.db,
                self.owner_id,
                "private-page",
                "mock-page-token",
                page_name="Private Page",
            )
        self.db.commit()
        user_b = self.authenticated_user(owner_b, "backend-session-owner-b")
        listed = main.get_facebook_connections(db=self.db, current_user=user_b)
        self.assertEqual(json.loads(listed.body)["connections"], [])
        with self.assertRaises(HTTPException) as missing:
            main.disconnect_facebook_page(
                "private-page",
                db=self.db,
                current_user=user_b,
            )
        self.assertEqual(getattr(missing.exception, "status_code", None), 404)

    @patch.dict(os.environ, TEST_ENV, clear=False)
    def test_another_users_session_cannot_consume_or_select_pending_pages(self):
        state, state_cookie = self.start_flow()
        with patch.object(
            main,
            "exchange_facebook_page_connection_code",
            return_value="mock-user-access-token",
        ):
            callback = self.complete_flow(state, state_cookie)
        self.assertEqual(callback.status_code, 200)

        owner_b = self.add_user()
        self.add_backend_session(owner_b, "backend-session-owner-b")
        user_b = self.authenticated_user(owner_b, "backend-session-owner-b")
        page = facebook_oauth.FacebookPageAccess(
            "page-owned-by-a",
            "Owner A Page",
            "mock-page-token",
            ("CREATE_CONTENT",),
        )
        with patch.object(
            main,
            "get_facebook_pages_for_connection",
            return_value=[page],
        ) as get_pages:
            response_b = main.connect_facebook_pages(
                selection=main.FacebookPageSelection(page_ids=["page-owned-by-a"]),
                request=make_request(cookies={STATE_COOKIE: state_cookie}),
                db=self.db,
                current_user=user_b,
            )
            self.assertEqual(response_b.status_code, 410)
            get_pages.assert_not_called()

            response_a = main.connect_facebook_pages(
                selection=main.FacebookPageSelection(page_ids=["page-owned-by-a"]),
                request=make_request(cookies={STATE_COOKIE: state_cookie}),
                db=self.db,
                current_user=self.user,
            )

        self.assertEqual(response_a.status_code, 200)
        self.assertIsNotNone(
            self.db.scalar(
                select(FacebookPageCredential).where(
                    FacebookPageCredential.internal_user_id == self.owner_id,
                    FacebookPageCredential.page_id == "page-owned-by-a",
                )
            )
        )
        self.assertIsNone(
            self.db.scalar(
                select(FacebookPageCredential).where(
                    FacebookPageCredential.internal_user_id == owner_b,
                    FacebookPageCredential.page_id == "page-owned-by-a",
                )
            )
        )

    @patch.dict(os.environ, TEST_ENV, clear=False)
    def test_page_diagnostics_are_disabled_by_default(self):
        with self.assertRaises(HTTPException) as disabled:
            main.diagnose_facebook_page_connection(
                request=make_request(path="/integrations/facebook/pages/diagnostics"),
                db=self.db,
                current_user=self.user,
            )
        self.assertEqual(disabled.exception.status_code, 404)

    @patch.dict(os.environ, TEST_ENV, clear=False)
    def test_page_diagnostics_use_pending_token_and_return_only_sanitized_counts(self):
        state, state_cookie = self.start_flow()
        with patch.object(
            main,
            "exchange_facebook_page_connection_code",
            return_value="private-user-token",
        ):
            callback = self.complete_flow(state, state_cookie)
        self.assertEqual(callback.status_code, 200)

        diagnostic = facebook_oauth.FacebookPageConnectionDiagnostics(
            pages_show_list="granted",
            pages_read_engagement="declined",
            pages_manage_posts="granted",
            pages_read_user_content="not_returned",
            total_raw_pages=7,
            pages_with_valid_tasks=6,
            pages_with_publish_tasks=2,
            pages_excluded_by_eligibility=5,
        )
        with (
            patch.dict(
                os.environ,
                {"FACEBOOK_PAGE_CONNECTION_DIAGNOSTICS_ENABLED": "true"},
                clear=False,
            ),
            patch.object(
                main,
                "get_facebook_page_connection_diagnostics",
                return_value=diagnostic,
            ) as diagnose,
        ):
            response = main.diagnose_facebook_page_connection(
                request=make_request(
                    method="POST",
                    path="/integrations/facebook/pages/diagnostics",
                    cookies={STATE_COOKIE: state_cookie},
                ),
                db=self.db,
                current_user=self.user,
            )

        diagnose.assert_called_once_with("private-user-token")
        self.assertEqual(
            json.loads(response.body),
            {
                "permissions": {
                    "pages_show_list": "granted",
                    "pages_read_engagement": "declined",
                    "pages_manage_posts": "granted",
                    "pages_read_user_content": "not_returned",
                },
                "total_raw_pages": 7,
                "pages_with_valid_tasks": 6,
                "pages_with_publish_tasks": 2,
                "pages_excluded_by_eligibility": 5,
            },
        )
        for sensitive_value in (
            state,
            "private-user-token",
            "private-page-token",
            "private-page-id",
            "private-page-name",
            "private-app-secret",
        ):
            self.assertNotIn(sensitive_value.encode("utf-8"), response.body)
        self.assertEqual(response.headers["cache-control"], "no-store")

    @patch.dict(os.environ, TEST_ENV, clear=False)
    def test_page_diagnostics_cannot_read_another_users_pending_token(self):
        state, state_cookie = self.start_flow()
        with patch.object(
            main,
            "exchange_facebook_page_connection_code",
            return_value="private-user-token",
        ):
            self.complete_flow(state, state_cookie)

        owner_b = self.add_user()
        self.add_backend_session(owner_b, "backend-session-owner-b")
        user_b = self.authenticated_user(owner_b, "backend-session-owner-b")
        with (
            patch.dict(
                os.environ,
                {"FACEBOOK_PAGE_CONNECTION_DIAGNOSTICS_ENABLED": "true"},
                clear=False,
            ),
            patch.object(main, "get_facebook_page_connection_diagnostics") as diagnose,
        ):
            response = main.diagnose_facebook_page_connection(
                request=make_request(
                    method="POST",
                    path="/integrations/facebook/pages/diagnostics",
                    cookies={STATE_COOKIE: state_cookie},
                ),
                db=self.db,
                current_user=user_b,
            )
        self.assertEqual(response.status_code, 410)
        diagnose.assert_not_called()

    @patch.dict(os.environ, TEST_ENV, clear=False)
    def test_session_revoked_during_code_exchange_does_not_store_pending_token(self):
        state, state_cookie = self.start_flow()

        def exchange_and_revoke(_code):
            session = self.db.get(
                BackendSessionRecord,
                facebook_oauth.backend_session_id_hash(self.session_id),
            )
            session.revoked_at = datetime.now(timezone.utc)
            self.db.commit()
            return "mock-user-access-token"

        with patch.object(
            main,
            "exchange_facebook_page_connection_code",
            side_effect=exchange_and_revoke,
        ):
            response = self.complete_flow(state, state_cookie)

        self.assertEqual(response.status_code, 401)
        self.assertEqual(self.db.query(FacebookOAuthPendingConnection).count(), 0)

    @patch.dict(os.environ, TEST_ENV, clear=False)
    def test_session_revoked_during_page_verification_does_not_store_credentials(self):
        state, state_cookie = self.start_flow()
        with patch.object(
            main,
            "exchange_facebook_page_connection_code",
            return_value="mock-user-access-token",
        ):
            callback = self.complete_flow(state, state_cookie)
        self.assertEqual(callback.status_code, 200)

        page = facebook_oauth.FacebookPageAccess(
            "page-1",
            "Page One",
            "mock-page-token",
            ("CREATE_CONTENT",),
        )

        def list_pages_and_revoke(_user_access_token):
            session = self.db.get(
                BackendSessionRecord,
                facebook_oauth.backend_session_id_hash(self.session_id),
            )
            session.revoked_at = datetime.now(timezone.utc)
            self.db.commit()
            return [page]

        with patch.object(
            main,
            "get_facebook_pages_for_connection",
            side_effect=list_pages_and_revoke,
        ):
            response = main.connect_facebook_pages(
                selection=main.FacebookPageSelection(page_ids=["page-1"]),
                request=make_request(cookies={STATE_COOKIE: state_cookie}),
                db=self.db,
                current_user=self.user,
            )

        self.assertEqual(response.status_code, 401)
        self.assertEqual(self.db.query(FacebookPageCredential).count(), 0)

    def test_bearer_only_user_cannot_start_connection_flow(self):
        bearer_user = self.authenticated_user(self.owner_id, None)
        with self.assertRaises(HTTPException) as unauthorized:
            main.start_facebook_page_connection(
                db=self.db,
                current_user=bearer_user,
            )
        self.assertEqual(getattr(unauthorized.exception, "status_code", None), 401)

    @patch.dict(os.environ, TEST_ENV, clear=False)
    def test_reconnecting_page_replaces_credential_without_duplicate_row(self):
        store_facebook_page_credential(
            self.db,
            self.owner_id,
            "page-1",
            "first-page-token",
            page_name="Page One",
        )
        self.db.commit()
        store_facebook_page_credential(
            self.db,
            self.owner_id,
            "page-1",
            "refreshed-page-token",
            page_name="Page One Renamed",
        )
        self.db.commit()

        credentials = self.db.scalars(
            select(FacebookPageCredential).where(
                FacebookPageCredential.internal_user_id == self.owner_id,
                FacebookPageCredential.page_id == "page-1",
            )
        ).all()
        self.assertEqual(len(credentials), 1)
        self.assertEqual(credentials[0].page_name, "Page One Renamed")
        self.assertEqual(
            get_facebook_page_access_token(self.db, self.owner_id, "page-1"),
            "refreshed-page-token",
        )

    @patch.dict(os.environ, TEST_ENV, clear=False)
    def test_disconnect_scrubs_token_but_preserves_post_and_is_owner_scoped(self):
        with patch.dict(os.environ, TEST_ENV, clear=False):
            credential = store_facebook_page_credential(
                self.db,
                self.owner_id,
                "page-history",
                "mock-page-token",
                page_name="History Page",
            )
        post = Post(
            owner_user_id=self.owner_id,
            facebook_page_id="page-history",
            platform="facebook",
            status="published",
        )
        self.db.add(post)
        self.db.commit()

        response = main.disconnect_facebook_page(
            "page-history",
            db=self.db,
            current_user=self.user,
        )
        self.assertEqual(response.status_code, 200)
        self.db.refresh(credential)
        self.db.refresh(post)
        self.assertFalse(credential.is_active)
        self.assertIsNone(credential.encrypted_access_token)
        self.assertEqual(post.facebook_page_id, "page-history")
        self.assertIsNotNone(self.db.get(Post, post.id))

        owner_b = self.add_user()
        user_b = self.authenticated_user(owner_b, "not-a-session")
        with self.assertRaises(HTTPException) as missing:
            main.disconnect_facebook_page(
                "page-history",
                db=self.db,
                current_user=user_b,
            )
        self.assertEqual(getattr(missing.exception, "status_code", None), 404)


if __name__ == "__main__":
    unittest.main()
