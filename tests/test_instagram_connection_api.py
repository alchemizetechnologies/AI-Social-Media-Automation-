import base64
import hashlib
import os
import unittest
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import uuid4
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import authentication
import facebook_oauth
import main
from database import Base
from instagram_business_credentials import (
    InstagramBusinessAccount,
    InstagramBusinessConnectionConcurrencyError,
    get_instagram_business_connection_token,
    store_instagram_business_connection,
)
from instagram_oauth import (
    INSTAGRAM_CONNECTION_STATE_COOKIE,
    INSTAGRAM_REQUIRED_PERMISSIONS,
    InstagramAssignedAccount,
    InstagramUnifiedLoginAuthorization,
    InstagramOAuthError,
)
from models import (
    BackendSessionRecord,
    InstagramAccountCredential,
    InstagramBusinessConnection,
    InstagramBusinessConnectionPermission,
    InstagramOAuthConnectionState,
    Post,
    User,
)


TEST_ENV = {
    "BACKEND_SESSION_SIGNING_KEY": (
        "test-instagram-session-signing-key-with-at-least-32-bytes"
    ),
    "INSTAGRAM_UNIFIED_LOGIN_APP_ID": "123456789012345",
    "INSTAGRAM_UNIFIED_LOGIN_APP_SECRET": "test-instagram-app-secret",
    "INSTAGRAM_UNIFIED_LOGIN_CONFIG_ID": "1093507137047407",
    "INSTAGRAM_UNIFIED_LOGIN_REDIRECT_URI": (
        "https://api.example.test/integrations/instagram/callback"
    ),
    "INSTAGRAM_UNIFIED_LOGIN_TOKEN_EXPIRY_KIND": "never",
    "INSTAGRAM_GRAPH_API_VERSION": "v27.0",
    # This scenario intentionally exercises many OAuth state transitions;
    # rate-limit behavior is covered by dedicated tests.
    "RATE_LIMIT_OAUTH_MAX": "100",
    "INSTAGRAM_ACCOUNT_TOKEN_ENCRYPTION_KEY": base64.b64encode(
        bytes(range(32))
    ).decode("ascii"),
}
HOST = "api.example.test"


class InstagramConnectionAPITests(unittest.TestCase):
    def setUp(self):
        self.environment_patcher = patch.dict(os.environ, TEST_ENV, clear=False)
        self.environment_patcher.start()
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )

        @event.listens_for(self.engine, "connect")
        def enable_foreign_keys(connection, _record):
            cursor = connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        Base.metadata.create_all(self.engine)
        self.session_factory = sessionmaker(bind=self.engine)
        self.authentication_patcher = patch.object(
            authentication,
            "SessionLocal",
            self.session_factory,
        )
        self.authentication_patcher.start()
        self.previous_overrides = main.app.dependency_overrides.copy()
        main.app.dependency_overrides[main.get_db] = self.override_get_db
        self.clients = []
        self.owner_a, self.client_a, self.csrf_a = self.create_client()

    def tearDown(self):
        for client in self.clients:
            client.close()
        main.app.dependency_overrides.clear()
        main.app.dependency_overrides.update(self.previous_overrides)
        self.authentication_patcher.stop()
        self.engine.dispose()
        self.environment_patcher.stop()

    def override_get_db(self):
        with self.session_factory() as db:
            yield db

    def create_client(self):
        owner_id = str(uuid4())
        session_id = "instagram-test-session-" + uuid4().hex
        profile = facebook_oauth.FacebookProfile(
            user_id="facebook:test:" + uuid4().hex,
            user_name="Instagram Test User",
            authority="https://login.example.test",
            subject=uuid4().hex,
        )
        session_token, csrf_token, session_id, expires_at = (
            facebook_oauth.create_backend_session(profile, owner_id)
        )
        with self.session_factory() as db:
            db.add(User(id=owner_id))
            db.flush()
            db.add(
                BackendSessionRecord(
                    session_id_hash=facebook_oauth.backend_session_id_hash(
                        session_id
                    ),
                    user_id=profile.user_id,
                    internal_user_id=owner_id,
                    expires_at=datetime.fromtimestamp(expires_at, timezone.utc),
                )
            )
            db.commit()
        client = TestClient(
            main.app,
            base_url="https://" + HOST,
            follow_redirects=False,
        )
        client.cookies.set(
            facebook_oauth.BACKEND_SESSION_COOKIE,
            session_token,
            domain=HOST,
            path="/",
        )
        client.cookies.set(
            facebook_oauth.BACKEND_CSRF_COOKIE,
            csrf_token,
            domain=HOST,
            path="/",
        )
        self.clients.append(client)
        return owner_id, client, csrf_token

    def begin_flow(self, client=None, csrf_token=None):
        client = client or self.client_a
        csrf_token = csrf_token or self.csrf_a
        started = client.post(
            "/integrations/instagram/connect",
            headers={"X-CSRF-Token": csrf_token},
        )
        self.assertEqual(started.status_code, 200, started.text)
        self.assertEqual(
            started.json(),
            {"continuation_url": "/integrations/instagram/continue"},
        )
        state_cookie = client.cookies.get(INSTAGRAM_CONNECTION_STATE_COOKIE)
        self.assertTrue(state_cookie)
        self.assertNotIn(state_cookie, started.text)

        continued = client.get("/integrations/instagram/continue")
        self.assertEqual(continued.status_code, 302, continued.text)
        authorization = urlsplit(continued.headers["location"])
        self.assertEqual(
            (authorization.scheme, authorization.netloc, authorization.path),
            ("https", "www.facebook.com", "/dialog/oauth"),
        )
        parameters = parse_qs(authorization.query)
        self.assertEqual(
            parameters["client_id"],
            [TEST_ENV["INSTAGRAM_UNIFIED_LOGIN_APP_ID"]],
        )
        self.assertEqual(
            parameters["config_id"],
            [TEST_ENV["INSTAGRAM_UNIFIED_LOGIN_CONFIG_ID"]],
        )
        self.assertEqual(
            parameters["redirect_uri"],
            [TEST_ENV["INSTAGRAM_UNIFIED_LOGIN_REDIRECT_URI"]],
        )
        self.assertEqual(parameters["response_type"], ["code"])
        self.assertEqual(
            parameters["override_default_response_type"],
            ["true"],
        )
        self.assertEqual(parameters["state"], [state_cookie])
        self.assertNotIn("scope", parameters)
        self.assertNotIn("instagram_business_content_publish", parameters)
        self.assertEqual(parameters["state"], [state_cookie])
        self.assertEqual(continued.headers["cache-control"], "no-store")
        self.assertEqual(continued.headers["referrer-policy"], "no-referrer")
        return state_cookie

    def callback(self, state, code="mock-authorization-code", client=None):
        client = client or self.client_a
        return client.get(
            "/integrations/instagram/callback?"
            + urlencode({"state": state, "code": code})
        )

    def authorization(
        self,
        client_business_id="1122334455",
        accounts=None,
        access_token="mock-system-user-token",
        granted_permissions=INSTAGRAM_REQUIRED_PERMISSIONS,
        token_expiry_kind="never",
        token_expires_at=None,
    ):
        accounts = accounts or [
            InstagramAssignedAccount(
                instagram_user_id="123456789",
                username="business_one",
            )
        ]
        return InstagramUnifiedLoginAuthorization(
            access_token=access_token,
            client_business_id=client_business_id,
            accounts=tuple(accounts),
            granted_permissions=granted_permissions,
            token_expiry_kind=token_expiry_kind,
            token_expires_at=token_expires_at,
        )

    def get_credential(self, owner_id, account_id):
        with self.session_factory() as db:
            return db.scalar(
                select(InstagramAccountCredential).where(
                    InstagramAccountCredential.internal_user_id == owner_id,
                    InstagramAccountCredential.instagram_user_id == account_id,
                )
            )

    def complete_callback(self, authorization, client=None, code="private-code"):
        state = self.begin_flow(client=client)
        with patch.object(
            main,
            "complete_instagram_unified_login",
            return_value=authorization,
        ) as complete:
            response = self.callback(state, code=code, client=client)
        return state, response, complete

    def test_success_persists_one_encrypted_shared_token_and_verified_permissions(self):
        authorization = self.authorization()
        state, response, complete = self.complete_callback(authorization)
        self.assertEqual(response.status_code, 200, response.text)
        complete.assert_called_once()
        self.assertEqual(
            complete.call_args.args,
            ("private-code",),
        )
        self.assertEqual(
            complete.call_args.kwargs["settings"].config_id,
            TEST_ENV["INSTAGRAM_UNIFIED_LOGIN_CONFIG_ID"],
        )
        payload = response.json()
        self.assertEqual(payload["connected"], True)
        self.assertEqual(len(payload["accounts"]), 1)
        self.assertEqual(payload["accounts"][0]["account_id"], "123456789")
        self.assertEqual(
            payload["accounts"][0]["granted_permissions"],
            list(INSTAGRAM_REQUIRED_PERMISSIONS),
        )
        self.assertEqual(payload["accounts"][0]["token_expiry_kind"], "never")
        connection_id = payload["business_connection_id"]
        for sensitive in (
            "private-code",
            "mock-system-user-token",
            TEST_ENV["INSTAGRAM_UNIFIED_LOGIN_APP_SECRET"],
            state,
        ):
            self.assertNotIn(sensitive, response.text)
        with self.session_factory() as db:
            connection = db.get(InstagramBusinessConnection, connection_id)
            credential = db.scalar(
                select(InstagramAccountCredential).where(
                    InstagramAccountCredential.internal_user_id == self.owner_a,
                    InstagramAccountCredential.instagram_user_id == "123456789",
                )
            )
            permissions = db.scalars(
                select(InstagramBusinessConnectionPermission.permission).where(
                    InstagramBusinessConnectionPermission.business_connection_id
                    == connection_id,
                    InstagramBusinessConnectionPermission.verified_granted_at.is_not(
                        None
                    ),
                )
            ).all()
            self.assertIsNotNone(connection.encrypted_system_user_token)
            self.assertNotIn(
                b"mock-system-user-token",
                connection.encrypted_system_user_token,
            )
            self.assertIsNone(credential.encrypted_access_token)
            self.assertEqual(set(permissions), set(INSTAGRAM_REQUIRED_PERMISSIONS))
            self.assertEqual(
                get_instagram_business_connection_token(
                    db,
                    self.owner_a,
                    "123456789",
                ),
                "mock-system-user-token",
            )
        listed = self.client_a.get("/integrations/instagram/connections")
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(len(listed.json()["connections"]), 1)
        self.assertEqual(
            listed.json()["connections"][0]["business_connection_id"],
            connection_id,
        )
        self.assertNotIn("access_token", listed.text)
        self.assertNotIn("mock-system-user-token", listed.text)
        self.assertEqual(response.headers["cache-control"], "no-store")

    def test_invalid_expired_replayed_and_cross_user_state_never_exchange_code(self):
        state = self.begin_flow()
        with patch.object(main, "complete_instagram_unified_login") as complete:
            invalid = self.callback("different-state")
        self.assertEqual(invalid.status_code, 400)
        complete.assert_not_called()

        with self.session_factory() as db:
            record = db.get(
                InstagramOAuthConnectionState,
                hashlib.sha256(state.encode("utf-8")).hexdigest(),
            )
            now = datetime.now(timezone.utc)
            record.created_at = now - timedelta(minutes=2)
            record.expires_at = now - timedelta(seconds=1)
            db.commit()
        self.client_a.cookies.set(
            INSTAGRAM_CONNECTION_STATE_COOKIE,
            state,
            domain=HOST,
            path="/",
        )
        with patch.object(main, "complete_instagram_unified_login") as complete:
            self.assertEqual(
                self.client_a.get("/integrations/instagram/continue").status_code,
                410,
            )
            self.client_a.cookies.set(
                INSTAGRAM_CONNECTION_STATE_COOKIE,
                state,
                domain=HOST,
                path="/",
            )
            self.assertEqual(self.callback(state).status_code, 400)
        complete.assert_not_called()

        successful_state, response, complete = self.complete_callback(
            self.authorization()
        )
        self.assertEqual(response.status_code, 200)
        complete.assert_called_once()
        self.client_a.cookies.set(
            INSTAGRAM_CONNECTION_STATE_COOKIE,
            successful_state,
            domain=HOST,
            path="/",
        )
        with patch.object(main, "complete_instagram_unified_login") as replay_exchange:
            replay = self.callback(successful_state)
        self.assertEqual(replay.status_code, 400)
        replay_exchange.assert_not_called()
        complete.assert_called_once()

        owner_b, client_b, _ = self.create_client()
        state_a = self.begin_flow()
        client_b.cookies.set(
            INSTAGRAM_CONNECTION_STATE_COOKIE,
            state_a,
            domain=HOST,
            path="/",
        )
        with patch.object(main, "complete_instagram_unified_login") as complete:
            crossed = self.callback(state_a, client=client_b)
        self.assertEqual(crossed.status_code, 400)
        complete.assert_not_called()
        self.assertNotEqual(owner_b, self.owner_a)

    def test_token_and_permission_failures_are_sanitized_and_not_persisted(self):
        for message in (
            "Meta token verification failed.",
            "The required Instagram permissions were not granted.",
        ):
            state = self.begin_flow()
            with patch.object(
                main,
                "complete_instagram_unified_login",
                side_effect=InstagramOAuthError(message, 403),
            ):
                response = self.callback(state, code="sensitive-code")
            self.assertEqual(response.status_code, 403)
            self.assertNotIn("sensitive-code", response.text)
            self.assertNotIn(TEST_ENV["INSTAGRAM_UNIFIED_LOGIN_APP_SECRET"], response.text)
            self.assertEqual(
                self.client_a.get("/integrations/instagram/connections").json()[
                    "connections"
                ],
                [],
            )

    def test_multiple_accounts_and_business_connections_use_one_token_per_connection(self):
        first = self.authorization(
            accounts=[
                InstagramAssignedAccount("123456789", "business_one"),
                InstagramAssignedAccount("987654321", "business_two"),
            ]
        )
        _, first_response, _ = self.complete_callback(first)
        self.assertEqual(first_response.status_code, 200, first_response.text)
        self.assertEqual(len(first_response.json()["accounts"]), 2)

        second = self.authorization(
            client_business_id="9988776655",
            accounts=[InstagramAssignedAccount("333222111", "business_three")],
            access_token="second-system-token",
        )
        _, second_response, _ = self.complete_callback(second)
        self.assertEqual(second_response.status_code, 200, second_response.text)
        with self.session_factory() as db:
            connections = db.scalars(
                select(InstagramBusinessConnection).where(
                    InstagramBusinessConnection.internal_user_id == self.owner_a
                )
            ).all()
            accounts = db.scalars(
                select(InstagramAccountCredential).where(
                    InstagramAccountCredential.internal_user_id == self.owner_a
                )
            ).all()
            self.assertEqual(len(connections), 2)
            self.assertEqual(len(accounts), 3)
            self.assertTrue(
                all(account.business_connection_id for account in accounts)
            )

    def test_reconnect_rotates_shared_token_without_reactivating_disconnected_accounts(self):
        initial = self.authorization(
            accounts=[
                InstagramAssignedAccount("123456789", "business_one"),
                InstagramAssignedAccount("987654321", "business_two"),
            ]
        )
        _, first_response, _ = self.complete_callback(initial)
        self.assertEqual(first_response.status_code, 200)
        disconnected = self.client_a.delete(
            "/integrations/instagram/connections/123456789",
            headers={"X-CSRF-Token": self.csrf_a},
        )
        self.assertEqual(disconnected.status_code, 200, disconnected.text)

        reconnected = self.authorization(
            accounts=[
                InstagramAssignedAccount("123456789", "business_one"),
                InstagramAssignedAccount("987654321", "business_two"),
            ],
            access_token="rotated-system-token",
        )
        _, response, complete = self.complete_callback(reconnected)
        self.assertEqual(response.status_code, 200, response.text)
        complete.assert_called_once()
        with self.session_factory() as db:
            first_account = db.scalar(
                select(InstagramAccountCredential).where(
                    InstagramAccountCredential.internal_user_id == self.owner_a,
                    InstagramAccountCredential.instagram_user_id == "123456789",
                )
            )
            connection = db.scalar(
                select(InstagramBusinessConnection).where(
                    InstagramBusinessConnection.internal_user_id == self.owner_a
                )
            )
            self.assertFalse(first_account.is_active)
            self.assertEqual(
                get_instagram_business_connection_token(
                    db,
                    self.owner_a,
                    "987654321",
                ),
                "rotated-system-token",
            )
            self.assertEqual(connection.token_version, 2)
        self.assertEqual(
            {
                item["account_id"]
                for item in self.client_a.get(
                    "/integrations/instagram/connections"
                ).json()["connections"]
            },
            {"987654321"},
        )

    def test_partial_account_conflict_rolls_back_new_connection_and_token(self):
        with self.session_factory() as db:
            store_instagram_business_connection(
                db,
                self.owner_a,
                client_business_id="2222333344",
                config_id=TEST_ENV["INSTAGRAM_UNIFIED_LOGIN_CONFIG_ID"],
                access_token="existing-token",
                accounts=[InstagramBusinessAccount("555666777", "existing")],
                requested_permissions=INSTAGRAM_REQUIRED_PERMISSIONS,
                verified_granted_permissions=INSTAGRAM_REQUIRED_PERMISSIONS,
                token_expiry_kind="never",
            )
            db.commit()
        conflicting = self.authorization(
            client_business_id="9999000011",
            accounts=[
                InstagramAssignedAccount("444555666", "new_account"),
                InstagramAssignedAccount("555666777", "existing"),
            ],
            access_token="must-not-persist",
        )
        _, response, _ = self.complete_callback(conflicting)
        self.assertEqual(response.status_code, 409, response.text)
        with self.session_factory() as db:
            self.assertIsNone(
                db.scalar(
                    select(InstagramBusinessConnection).where(
                        InstagramBusinessConnection.internal_user_id
                        == self.owner_a,
                        InstagramBusinessConnection.client_business_id
                        == "9999000011",
                    )
                )
            )
            self.assertIsNone(
                db.scalar(
                    select(InstagramAccountCredential).where(
                        InstagramAccountCredential.internal_user_id
                        == self.owner_a,
                        InstagramAccountCredential.instagram_user_id
                        == "444555666",
                    )
                )
            )
            self.assertEqual(
                get_instagram_business_connection_token(
                    db,
                    self.owner_a,
                    "555666777",
                ),
                "existing-token",
            )

    def test_stale_reconnect_token_version_returns_conflict_without_rotation(self):
        _, initial, _ = self.complete_callback(self.authorization())
        self.assertEqual(initial.status_code, 200)
        stale = self.authorization(access_token="stale-replacement")
        state = self.begin_flow()
        with (
            patch.object(
                main,
                "complete_instagram_unified_login",
                return_value=stale,
            ),
            patch.object(
                main,
                "store_instagram_business_connection",
                side_effect=InstagramBusinessConnectionConcurrencyError(
                    "connection version changed"
                ),
            ) as store,
        ):
            response = self.callback(state)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(
            store.call_args.kwargs["expected_token_version"],
            1,
        )
        with self.session_factory() as db:
            self.assertEqual(
                get_instagram_business_connection_token(
                    db,
                    self.owner_a,
                    "123456789",
                ),
                "mock-system-user-token",
            )

    def test_expired_business_token_is_not_listed(self):
        finite_expiry = datetime.now(timezone.utc) + timedelta(hours=1)
        _, response, _ = self.complete_callback(
            self.authorization(
                token_expiry_kind="finite",
                token_expires_at=finite_expiry,
            )
        )
        self.assertEqual(response.status_code, 200)
        with self.session_factory() as db:
            connection = db.scalar(select(InstagramBusinessConnection))
            connection.token_expires_at = datetime.now(timezone.utc) - timedelta(
                seconds=1
            )
            db.commit()
        listed = self.client_a.get("/integrations/instagram/connections")
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(listed.json()["connections"], [])

    def test_account_disconnect_requires_csrf_and_preserves_post_association(self):
        _, response, _ = self.complete_callback(self.authorization())
        self.assertEqual(response.status_code, 200)
        with self.session_factory() as db:
            db.add(
                Post(
                    owner_user_id=self.owner_a,
                    instagram_account_id="123456789",
                    platform="instagram",
                    status="pending",
                )
            )
            db.commit()

        path = "/integrations/instagram/connections/123456789"
        self.assertEqual(self.client_a.delete(path).status_code, 403)
        disconnected = self.client_a.delete(
            path,
            headers={"X-CSRF-Token": self.csrf_a},
        )
        self.assertEqual(disconnected.status_code, 200, disconnected.text)
        with self.session_factory() as db:
            credential = db.scalar(select(InstagramAccountCredential))
            connection = db.scalar(select(InstagramBusinessConnection))
            post = db.scalar(select(Post))
            self.assertFalse(credential.is_active)
            self.assertIsNone(credential.encrypted_access_token)
            self.assertEqual(post.instagram_account_id, "123456789")
            self.assertEqual(connection.connection_status, "disconnected")
            self.assertIsNone(connection.encrypted_system_user_token)

    def test_whole_business_disconnect_is_owner_scoped_and_preserves_history(self):
        _, response, _ = self.complete_callback(
            self.authorization(
                accounts=[
                    InstagramAssignedAccount("123456789", "business_one"),
                    InstagramAssignedAccount("987654321", "business_two"),
                ]
            )
        )
        self.assertEqual(response.status_code, 200)
        connection_id = response.json()["business_connection_id"]
        with self.session_factory() as db:
            db.add(
                Post(
                    owner_user_id=self.owner_a,
                    instagram_account_id="123456789",
                    platform="instagram",
                    status="pending",
                )
            )
            db.commit()
        self.assertEqual(
            self.client_a.delete(
                f"/integrations/instagram/business-connections/{connection_id}"
            ).status_code,
            403,
        )

        owner_b, client_b, csrf_b = self.create_client()
        denied = client_b.delete(
            f"/integrations/instagram/business-connections/{connection_id}",
            headers={"X-CSRF-Token": csrf_b},
        )
        self.assertEqual(denied.status_code, 404)
        disconnected = self.client_a.delete(
            f"/integrations/instagram/business-connections/{connection_id}",
            headers={"X-CSRF-Token": self.csrf_a},
        )
        self.assertEqual(disconnected.status_code, 200, disconnected.text)
        with self.session_factory() as db:
            connection = db.get(InstagramBusinessConnection, connection_id)
            accounts = db.scalars(
                select(InstagramAccountCredential).where(
                    InstagramAccountCredential.business_connection_id
                    == connection_id
                )
            ).all()
            post = db.scalar(select(Post))
            self.assertEqual(connection.internal_user_id, self.owner_a)
            self.assertEqual(connection.connection_status, "disconnected")
            self.assertIsNone(connection.encrypted_system_user_token)
            self.assertTrue(all(account.is_active for account in accounts))
            self.assertEqual(post.instagram_account_id, "123456789")
        self.assertEqual(
            self.client_a.get("/integrations/instagram/connections").json()[
                "connections"
            ],
            [],
        )
        self.assertNotEqual(owner_b, self.owner_a)

    def test_cross_user_account_isolation_and_missing_authentication(self):
        _, response, _ = self.complete_callback(self.authorization())
        self.assertEqual(response.status_code, 200)
        owner_b, client_b, csrf_b = self.create_client()
        self.assertEqual(
            client_b.get("/integrations/instagram/connections").json()[
                "connections"
            ],
            [],
        )
        self.assertEqual(
            client_b.delete(
                "/integrations/instagram/connections/123456789",
                headers={"X-CSRF-Token": csrf_b},
            ).status_code,
            404,
        )
        self.assertTrue(self.get_credential(self.owner_a, "123456789").is_active)
        self.assertIsNone(self.get_credential(owner_b, "123456789"))

        anonymous = TestClient(
            main.app,
            base_url="https://" + HOST,
            follow_redirects=False,
        )
        self.clients.append(anonymous)
        self.assertEqual(
            anonymous.get("/integrations/instagram/connections").status_code,
            401,
        )

    def test_missing_csrf_and_configuration_fail_closed(self):
        self.assertEqual(
            self.client_a.post("/integrations/instagram/connect").status_code,
            403,
        )
        with patch.dict(
            os.environ,
            {"INSTAGRAM_UNIFIED_LOGIN_APP_SECRET": ""},
            clear=False,
        ):
            missing_configuration = self.client_a.post(
                "/integrations/instagram/connect",
                headers={"X-CSRF-Token": self.csrf_a},
            )
        self.assertEqual(missing_configuration.status_code, 503)
        self.assertEqual(
            missing_configuration.json()["detail"],
            "Instagram OAuth is not configured.",
        )
        with self.session_factory() as db:
            self.assertIsNone(db.scalar(select(InstagramOAuthConnectionState.state_hash)))


if __name__ == "__main__":
    unittest.main()
