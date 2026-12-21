"""Offline concurrent login-load harness using the production OAuth routes."""
import os
from concurrent.futures import ThreadPoolExecutor
from time import perf_counter
from urllib.parse import parse_qs, urlsplit
import unittest
from unittest.mock import patch
from tempfile import NamedTemporaryFile
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import authentication
import facebook_oauth
import main
from database import Base
from models import BackendSessionRecord, User, UserIdentity
from tests.test_security_load_postgres import SecurityLoadPostgresTests


class _Response:
    def __init__(self, payload):
        self._payload = payload
        self._read = False
    def read(self, size=-1):
        import json
        if self._read:
            return b""
        self._read = True
        return json.dumps(self._payload).encode()
    def __enter__(self): return self
    def __exit__(self, *args): return False


class LoginLoadTests(unittest.TestCase):
    def setUp(self):
        os.environ["BACKEND_SESSION_SIGNING_KEY"] = "offline-login-load-key-32-bytes-min"
        os.environ["FACEBOOK_APP_ID"] = "load-app"
        os.environ["FACEBOOK_APP_SECRET"] = "load-secret"
        os.environ["FACEBOOK_GRAPH_API_VERSION"] = "v27.0"
        os.environ["FACEBOOK_OAUTH_REDIRECT_URI"] = "https://testserver/auth/facebook/callback"
        self.db_file = NamedTemporaryFile(suffix=".sqlite", delete=False)
        self.db_file.close()
        self.engine = create_engine(
            "sqlite:///" + self.db_file.name,
            connect_args={"check_same_thread": False, "timeout": 30},
            pool_size=100, max_overflow=0,
        )
        Base.metadata.create_all(self.engine)
        self.sessions = sessionmaker(bind=self.engine)
        self.old = main.app.dependency_overrides.copy()
        def db():
            with self.sessions() as session: yield session
        main.app.dependency_overrides[main.get_db] = db
        self.auth_patch = patch.object(authentication, "SessionLocal", self.sessions)
        self.auth_patch.start()
        self.clients = []

    def tearDown(self):
        for client in self.clients: client.close()
        main.app.dependency_overrides.clear(); main.app.dependency_overrides.update(self.old)
        self.auth_patch.stop(); self.engine.dispose(); os.unlink(self.db_file.name)

    def _login(self, number, batch_id):
        client = TestClient(main.app, base_url="https://testserver", client=(f"10.99.0.{number}", 50000 + number))
        self.clients.append(client)
        started = perf_counter()
        login = client.get("/auth/facebook/login", follow_redirects=False)
        if login.status_code != 302:
            return login.status_code, login.status_code, perf_counter() - started
        state = parse_qs(urlsplit(login.headers["location"]).query)["state"][0]
        callback = client.get("/auth/facebook/callback", params={"code": f"code-{batch_id}-{number}", "state": state})
        access = client.get("/media/assets/00000000-0000-0000-0000-000000000000")
        return callback.status_code, access.status_code, perf_counter() - started

    @staticmethod
    def _shared_meta(request, **kwargs):
        query = parse_qs(urlsplit(request.full_url).query)
        if "/oauth/access_token" in request.full_url:
            code = query.get("code", [""])[0].removeprefix("code-")
            return _Response({"access_token": f"token-{code}", "token_type": "bearer"})
        identity = request.headers.get("Authorization", "").removeprefix("Bearer token-")
        return _Response({"id": identity, "name": f"Load User {identity}"})

    def test_concurrent_login_load(self):
        levels = [int(x) for x in os.getenv("LOGIN_LOAD_USERS", "2,10,25,50,100").split(",")]
        for count in levels:
            batch_id = uuid4().hex
            with patch.object(facebook_oauth, "_open_meta_request", side_effect=self._shared_meta):
                with ThreadPoolExecutor(max_workers=count) as pool:
                    rows = list(pool.map(lambda number: self._login(number, batch_id), range(1, count + 1)))
            self.assertTrue(all(callback == 200 and access == 404 for callback, access, _ in rows), rows)
            with self.sessions() as db:
                subjects = db.query(UserIdentity).filter(
                    UserIdentity.provider == "facebook",
                    UserIdentity.authority == "load-app",
                    UserIdentity.subject.in_({f"{batch_id}-{i}" for i in range(1, count + 1)}),
                ).all()
                self.assertEqual(len(subjects), count, "Offline identity count mismatch: expected={} actual={}".format(count, len(subjects)))
                session_count = db.query(BackendSessionRecord).filter(
                    BackendSessionRecord.internal_user_id.in_({row.user_id for row in subjects})
                ).count()
                self.assertEqual(session_count, count, "Offline session count mismatch: expected={} actual={}".format(count, session_count))
            latencies = sorted(row[2] for row in rows)
            p95 = latencies[max(0, (len(latencies) * 95 + 99) // 100 - 1)]
            print({"users": count, "success": len(rows), "failure": 0, "throttled": 0,
                   "elapsed": round(max(latencies), 4), "p95": round(p95, 4)})


if __name__ == "__main__": unittest.main()


class LoginLoadPostgresTests(SecurityLoadPostgresTests):
    """Concurrent callback load on the restricted disposable PostgreSQL schema."""

    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, {
            "FACEBOOK_APP_ID": "login-load-app",
            "FACEBOOK_APP_SECRET": "login-load-secret",
            "FACEBOOK_GRAPH_API_VERSION": "v27.0",
            "FACEBOOK_OAUTH_REDIRECT_URI": "https://testserver/auth/facebook/callback",
        }))

    @staticmethod
    def _batch_subjects(count, batch_id):
        # FacebookProfile.subject is the verified Meta ID; the app namespace
        # is stored separately in UserIdentity.authority.
        return {f"{batch_id}-pg-meta-{number}" for number in range(1, count + 1)}

    def test_concurrent_login_load_postgres(self):
        levels = [int(x) for x in os.getenv("LOGIN_LOAD_USERS", "10,25,50,100").split(",")]
        for count in levels:
            batch_id = uuid4().hex
            clients = []
            for number in range(1, count + 1):
                clients.append(TestClient(
                    main.app, base_url="https://testserver",
                    client=(f"10.99.0.{number}", 50000 + number),
                ))
            started = perf_counter()

            def shared_meta(request, **kwargs):
                """Route each mocked Meta response from request-local identity data."""
                if "/oauth/access_token" in request.full_url:
                    query = parse_qs(urlsplit(request.full_url).query)
                    code = query.get("code", [""])[0]
                    if not code.startswith("pg-code-"):
                        raise AssertionError("Unexpected OAuth code in shared Meta mock.")
                    number = code.removeprefix("pg-code-")
                    return _Response({"access_token": f"pg-token-{number}", "token_type": "bearer"})
                authorization = request.headers.get("Authorization", "")
                token = authorization.removeprefix("Bearer ")
                if not token.startswith("pg-token-"):
                    raise AssertionError("Unexpected access token in shared Meta mock.")
                number = token.removeprefix("pg-token-")
                return _Response({"id": f"{batch_id}-pg-meta-{number}", "name": f"PG Load User {number}"})

            def login(number):
                client = clients[number - 1]
                first = client.get("/auth/facebook/login", follow_redirects=False)
                if first.status_code != 302:
                    return first.status_code, None, None, 0.0
                state = parse_qs(urlsplit(first.headers["location"]).query)["state"][0]
                callback = client.get("/auth/facebook/callback", params={
                    "code": f"pg-code-{number}", "state": state,
                })
                authenticated = client.get("/media/assets/00000000-0000-0000-0000-000000000000")
                return callback.status_code, authenticated.status_code, number, perf_counter() - started

            with patch.object(facebook_oauth, "_open_meta_request", side_effect=shared_meta):
                with ThreadPoolExecutor(max_workers=count) as pool:
                    rows = list(pool.map(login, range(1, count + 1)))
            failures = [(a, b) for a, b, _, _ in rows if a != 200 or b != 404]
            self.assertFalse(
                failures,
                "Login load failure: concurrency={} stage=callback+authenticated_access "
                "expected=callback:200,access:404 actual={} failure_count={} reason={}".format(
                    count,
                    ",".join(f"callback:{a},access:{b}" for a, b in failures[:5]) or "none",
                    len(failures),
                    "callback_status" if any(a != 200 for a, _ in failures) else "authenticated_access_status",
                ),
            )
            with self.session() as db:
                expected_subjects = self._batch_subjects(count, batch_id)
                created_subjects = db.query(UserIdentity).filter(
                    UserIdentity.provider == "facebook",
                    UserIdentity.authority == "login-load-app",
                    UserIdentity.subject.in_(expected_subjects),
                ).all()
                self.assertEqual(
                    len(created_subjects), count,
                    "Login persistence failure: concurrency={} entity=user_identities "
                    "expected={} actual={} reason=callback_created_subjects".format(
                        count, len(expected_subjects), len(created_subjects),
                    ),
                )
                # UserIdentity stores the owning internal user under user_id;
                # BackendSessionRecord uses the corresponding internal_user_id.
                created_users = {identity.user_id for identity in created_subjects}
                records = db.query(BackendSessionRecord).filter(
                    BackendSessionRecord.internal_user_id.in_(created_users)
                ).all()
                self.assertEqual(
                    len(records), count,
                    "Login persistence failure: concurrency={} entity=sessions "
                    "expected={} actual={} reason=committed_session_records".format(
                        count, count, len(records),
                    ),
                )
            for client in clients:
                client.close()
