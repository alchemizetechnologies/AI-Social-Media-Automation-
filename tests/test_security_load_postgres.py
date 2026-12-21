"""Isolated PostgreSQL load checks. Run only through the restricted runner."""
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from tempfile import TemporaryDirectory
from threading import Barrier
from time import perf_counter
import unittest
from unittest.mock import patch
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from fastapi import HTTPException

import authentication
import facebook_oauth
import main
from media_quota import enforce_media_storage_quota
from models import (
    BackendSessionRecord, FacebookPageCredential, InstagramAccountCredential,
    InstagramBusinessConnection, MediaAsset, Post, PublishingDestination,
    PublishingGroup, User, UserIdentity,
)
from rate_limiting import limiter
from database import Base
from tests.test_instagram_publishing_postgres import InstagramPostgresFixture, TIMEOUT


def quota_race_owner_id():
    return str(uuid4())


def _fixture_values(count, number):
    owner = str(uuid4())
    # Backend session verification requires the production Facebook subject
    # namespace; keep load fixtures aligned with passing authentication tests.
    provider_id = "facebook:" + uuid4().hex
    business_connection_id = str(uuid4())
    page_id = str(700000 + number)
    account_id = str(800000 + number)
    return {
        "owner": owner,
        "facebook_page_owner": owner,
        "business_owner": owner,
        "instagram_account_owner": owner,
        "session_owner": owner,
        "media_owner": owner,
        "publishing_owner": owner,
        "provider_id": provider_id,
        "page_id": page_id,
        "account_id": account_id,
        "business_connection_id": business_connection_id,
        "facebook_credential_id": str(uuid4()),
        "instagram_credential_id": str(uuid4()),
        "client_business_id": "load-business-" + str(number),
        "config_id": "load-config",
        "provider": "facebook",
        "authority": "security-load-test",
        "subject": provider_id,
        "user_name": f"Load User {number}",
        "session_id": "s" * 43,
        "session_hash": "h" * 64,
        "csrf": "c" * 43,
        "idempotency_key": f"load-{count}-{number}",
        "caption": f"isolated-load-marker-{owner}",
        "storage_key": uuid4().hex + ".jpg",
        "media_asset_id": str(uuid4()),
        "publishing_group_id": str(uuid4()),
        "media_type": "image",
        "mime_type": "image/jpeg",
        "token_expiry_kind": "never",
        "facebook_destination_page_id": page_id,
        "instagram_destination_account_id": account_id,
        "account_business_connection_id": business_connection_id,
    }


def validate_fixture_string_lengths(values):
    """Check generated fixture strings against the mapped SQLAlchemy columns."""
    mapped = {
        "owner": ((User, "id"), (FacebookPageCredential, "internal_user_id"),
                  (InstagramBusinessConnection, "internal_user_id"),
                  (InstagramAccountCredential, "internal_user_id"),
                  (BackendSessionRecord, "internal_user_id"), (MediaAsset, "owner_user_id"),
                  (PublishingGroup, "owner_user_id"), (PublishingDestination, "owner_user_id"),
                  (Post, "owner_user_id")),
        "provider_id": ((BackendSessionRecord, "user_id"), (Post, "user_id")),
        "subject": ((UserIdentity, "subject"),),
        "authority": ((UserIdentity, "authority"),),
        "provider": ((UserIdentity, "provider"),),
        "user_name": ((InstagramAccountCredential, "instagram_username"),),
        "page_id": ((FacebookPageCredential, "page_id"),
                    (PublishingDestination, "facebook_page_id"), (Post, "facebook_page_id")),
        "account_id": ((InstagramAccountCredential, "instagram_user_id"),
                       (PublishingDestination, "instagram_account_id"),
                       (Post, "instagram_account_id")),
        "business_connection_id": ((InstagramBusinessConnection, "id"),
                                   (InstagramAccountCredential, "business_connection_id")),
        "facebook_credential_id": ((FacebookPageCredential, "id"),),
        "instagram_credential_id": ((InstagramAccountCredential, "id"),),
        "client_business_id": ((InstagramBusinessConnection, "client_business_id"),),
        "config_id": ((InstagramBusinessConnection, "config_id"),),
        "token_expiry_kind": ((InstagramBusinessConnection, "token_expiry_kind"),),
        "session_hash": ((BackendSessionRecord, "session_id_hash"),),
        "idempotency_key": ((PublishingGroup, "idempotency_key"),),
        "caption": ((PublishingGroup, "caption"),),
        "storage_key": ((MediaAsset, "storage_key"),),
        "media_type": ((MediaAsset, "media_type"), (PublishingGroup, "media_type"),
                       (PublishingDestination, "media_type"), (Post, "media_type")),
        "mime_type": ((MediaAsset, "mime_type"),),
    }
    for key, targets in mapped.items():
        value = values[key]
        if not isinstance(value, str):
            raise ValueError(f"{key} must be a string fixture value")
        for model, name in targets:
            column = model.__table__.c[name]
            limit = getattr(column.type, "length", None)
            if limit is not None and len(value) > limit:
                raise ValueError(
                    f"{model.__tablename__}.{name} fixture length {len(value)} exceeds {limit}"
                )
    for key in ("business_connection_id", "facebook_credential_id", "instagram_credential_id",
                "media_asset_id", "publishing_group_id"):
        parsed = UUID(values[key])
        if str(parsed) != values[key]:
            raise ValueError(f"{key} must use canonical UUID text")
    # The raw session id is a JWT claim; only its fixed-width SHA-256 hash is stored.
    if len(values["session_id"]) > 64 or len(values["csrf"]) > 64:
        raise ValueError("session fixture claim exceeds 64 characters")


def validate_fixture_relationships(values):
    """Fail before SQL if a generated child tuple does not match its owner key."""
    owner = values["owner"]
    owner_refs = ("facebook_page_owner", "business_owner", "instagram_account_owner",
                  "session_owner", "media_owner", "publishing_owner")
    if any(values[key] != owner for key in owner_refs):
        raise ValueError("load fixture owner bindings are inconsistent")
    if values["account_business_connection_id"] != values["business_connection_id"]:
        raise ValueError("load fixture account/business composite key is inconsistent")
    if values["facebook_destination_page_id"] != values["page_id"]:
        raise ValueError("load fixture Facebook destination key is inconsistent")
    if values["instagram_destination_account_id"] != values["account_id"]:
        raise ValueError("load fixture Instagram destination key is inconsistent")


def _auth_reason(response):
    """Return an allowlisted authentication diagnostic, never response text."""
    if response.status_code != 401:
        return "not_authentication_rejection"
    try:
        detail = response.json().get("detail", "")
    except (ValueError, TypeError, AttributeError):
        return "other_auth_rejection"
    if detail == "Authentication required.":
        return "missing_cookie"
    if detail == "The backend session is invalid or expired.":
        return "invalid_signature"
    if detail == "The backend session is revoked, invalid, or expired.":
        return "missing_session"
    return "other_auth_rejection"


def insert_load_fixture_rows(db, fixtures):
    """Insert user parents, account parents, then their owner-bound children."""
    for values, _, _, _ in fixtures:
        db.add(User(id=values["owner"]))
    db.flush()

    for values, _, _, _ in fixtures:
        db.add(FacebookPageCredential(
            id=values["facebook_credential_id"],
            internal_user_id=values["facebook_page_owner"], page_id=values["page_id"],
            encrypted_access_token=b"mock-encrypted-token",
        ))
        db.add(InstagramBusinessConnection(
            id=values["business_connection_id"], internal_user_id=values["business_owner"],
            client_business_id=values["client_business_id"], config_id=values["config_id"],
            encrypted_system_user_token=b"mock-token", token_expiry_kind=values["token_expiry_kind"],
        ))
    db.flush()

    for values, _, _, expiry in fixtures:
        db.add(InstagramAccountCredential(
            id=values["instagram_credential_id"],
            internal_user_id=values["instagram_account_owner"],
            business_connection_id=values["account_business_connection_id"],
            instagram_user_id=values["account_id"], instagram_username=values["user_name"],
        ))
        db.add(BackendSessionRecord(
            session_id_hash=values["session_hash"], user_id=values["provider_id"],
            internal_user_id=values["session_owner"],
            expires_at=datetime.fromtimestamp(expiry, timezone.utc),
        ))
    db.flush()


class SecurityLoadFixtureTests(unittest.TestCase):
    def test_quota_race_owner_matches_postgresql_user_id_width(self):
        self.assertEqual(len(quota_race_owner_id()), User.__table__.c.id.type.length)

    def test_generated_identifiers_fit_every_mapped_column(self):
        fixtures = [_fixture_values(100, index) for index in range(100)]
        for values in fixtures:
            validate_fixture_string_lengths(values)
            validate_fixture_relationships(values)
        for key in ("owner", "provider_id", "page_id", "account_id",
                    "business_connection_id", "facebook_credential_id",
                    "instagram_credential_id", "idempotency_key"):
            self.assertEqual(len({row[key] for row in fixtures}), 100, key)
        values = fixtures[-1]
        values["owner"] = "x" * (User.__table__.c.id.type.length + 1)
        with self.assertRaisesRegex(ValueError, r"users\.id fixture length"):
            validate_fixture_string_lengths(values)

    def test_fixture_owner_and_composite_bindings_reject_mismatch(self):
        values = _fixture_values(100, 99)
        values["account_business_connection_id"] = str(uuid4())
        with self.assertRaisesRegex(ValueError, "account/business composite"):
            validate_fixture_relationships(values)

    def test_parent_first_fixture_seed_satisfies_owner_foreign_keys(self):
        engine = create_engine("sqlite://", poolclass=StaticPool,
                               connect_args={"check_same_thread": False})
        event.listen(engine, "connect", lambda conn, _: conn.execute("PRAGMA foreign_keys=ON"))
        tables = [User.__table__, FacebookPageCredential.__table__,
                  InstagramBusinessConnection.__table__, InstagramAccountCredential.__table__,
                  BackendSessionRecord.__table__]
        Base.metadata.create_all(engine, tables=tables)
        sessions = sessionmaker(bind=engine, autoflush=False)
        try:
            values = _fixture_values(10, 0)
            profile = facebook_oauth.FacebookProfile(
                user_id=values["provider_id"], user_name=values["user_name"],
                authority=values["authority"], subject=values["subject"],
            )
            _, csrf, session_id, expiry = facebook_oauth.create_backend_session(profile, values["owner"])
            values["session_id"] = session_id
            values["session_hash"] = facebook_oauth.backend_session_id_hash(session_id)
            values["csrf"] = csrf
            validate_fixture_relationships(values)
            fixture = [(values, None, csrf, expiry)]
            with sessions.begin() as db:
                insert_load_fixture_rows(db, fixture)
            with sessions() as db:
                self.assertEqual(db.scalar(select(func.count()).select_from(User)), 1)
                self.assertEqual(db.scalar(select(func.count()).select_from(InstagramBusinessConnection)), 1)
                self.assertEqual(db.scalar(select(func.count()).select_from(InstagramAccountCredential)), 1)
                self.assertEqual(db.scalar(select(func.count()).select_from(BackendSessionRecord)), 1)
        finally:
            engine.dispose()


@unittest.skipUnless(os.getenv("RUN_SECURITY_LOAD_TESTS") == "1",
                     "Use the restricted security load runner")
class SecurityLoadPostgresTests(InstagramPostgresFixture, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        if os.getenv("SECURITY_LOAD_TESTS") == "1":
            cls.engine.dispose()
            cls.engine = create_load_engine(cls)
            cls.addClassCleanup(cls.engine.dispose)

    def setUp(self):
        limiter.reset()
        self.folder = TemporaryDirectory(prefix="backend-security-load-")
        self.addCleanup(self.folder.cleanup)
        self.enterContext(patch.dict(os.environ, {
            "BACKEND_SESSION_SIGNING_KEY": "load-test-signing-key-32-bytes-minimum",
            "PUBLIC_MEDIA_BASE_URL": "https://media.example.org",
            "MEDIA_STORAGE_DIR": self.folder.name,
            "RATE_LIMIT_UPLOAD_MAX": "1000",
            "RATE_LIMIT_UPLOAD_INGRESS_MAX": "1000",
            "RATE_LIMIT_PUBLISHING_MAX": "1000",
            "RATE_LIMIT_MEDIA_INSPECTION_MAX": "1000",
        }))

        def get_db():
            with self.session() as db:
                yield db

        self.enterContext(patch.dict(main.app.dependency_overrides, {main.get_db: get_db}))
        self.enterContext(patch.object(authentication, "SessionLocal", self.session))
        self.meta_fb = self.enterContext(patch("facebook_publishing._graph_request",
                                               side_effect=AssertionError("Meta API must remain mocked")))
        self.meta_ig = self.enterContext(patch("instagram_publishing._graph_request",
                                               side_effect=AssertionError("Meta API must remain mocked")))

    def _users(self, count):
        users, clients = [], []
        fixtures = []
        for number in range(count):
            values = _fixture_values(count, number)
            validate_fixture_string_lengths(values)
            validate_fixture_relationships(values)
            profile = facebook_oauth.FacebookProfile(
                user_id=values["provider_id"], user_name=values["user_name"],
                authority=values["authority"], subject=values["subject"],
            )
            token, csrf, session_id, expiry = facebook_oauth.create_backend_session(profile, values["owner"])
            verified = facebook_oauth.decode_backend_session(token)
            if (verified.user_id != values["provider_id"]
                    or verified.internal_user_id != values["owner"]
                    or verified.csrf_token != csrf
                    or verified.session_id != session_id):
                raise AssertionError("Generated load session failed production verification.")
            values["session_id"] = session_id
            values["session_hash"] = facebook_oauth.backend_session_id_hash(session_id)
            values["csrf"] = csrf
            validate_fixture_string_lengths(values)
            fixtures.append((values, token, csrf, expiry))

        with self.session.begin() as db:
            insert_load_fixture_rows(db, fixtures)
            for values, token, csrf, _ in fixtures:
                owner = values["owner"]
                users.append((owner, values["page_id"], values["account_id"], token, csrf, values))
        for owner, page_id, account_id, token, csrf, values in users:
            client = TestClient(main.app, base_url="https://testserver")
            client.cookies.set(facebook_oauth.BACKEND_SESSION_COOKIE, token)
            client.cookies.set(facebook_oauth.BACKEND_CSRF_COOKIE, csrf)
            client.headers["X-CSRF-Token"] = csrf
            self.addCleanup(client.close)
            clients.append(client)
        return users, clients

    @staticmethod
    def _upload(client):
        return client.post("/media/upload", files={
            "file": ("load.jpg", b"\xff\xd8\xffsynthetic-load-image", "image/jpeg"),
        }, data={"media_type": "image"})

    def test_load_concurrency_levels(self):
        requested = os.getenv("SECURITY_LOAD_USERS", "10,25,50,100")
        levels = [int(value) for value in requested.split(",") if value]
        if not levels or any(value not in {10, 25, 50, 100} for value in levels):
            self.fail("SECURITY_LOAD_USERS must contain only 10,25,50,100.")

        summaries = []
        for count in levels:
            users, clients = self._users(count)
            started = perf_counter()
            with ThreadPoolExecutor(max_workers=count) as pool:
                first_wave = list(pool.map(self._upload, clients))
            throttled = [i for i, response in enumerate(first_wave) if response.status_code == 429]
            failed = [(i, response.status_code, _auth_reason(response)) for i, response in enumerate(first_wave)
                      if response.status_code not in (200, 429)]
            self.assertFalse(
                failed,
                "Load failure: concurrency={} endpoint=/media/upload expected=200|429 "
                "actual_statuses={} failure_count={} throttled_count={} auth_reason={}".format(
                    count,
                    ",".join(f"{status}:{reason}" for _, status, reason in failed[:5]) or "none",
                    len(failed), len(throttled),
                    ",".join(sorted({reason for _, _, reason in failed})) or "none",
                ),
            )
            for i in throttled:
                first_wave[i] = self._upload(clients[i])
                self.assertEqual(
                    first_wave[i].status_code, 200,
                    "Load retry failure: concurrency={} endpoint=/media/upload "
                    "expected=200 actual_status={} failure_count=1 throttled_count={}".format(
                        count, first_wave[i].status_code, len(throttled),
                    ),
                )
            assets = [response.json()["media_asset_id"] for response in first_wave]
            for i, response in enumerate(first_wave):
                values = users[i][5]
                values["storage_key"] = response.json()["filename"]
                values["media_asset_id"] = response.json()["media_asset_id"]
                validate_fixture_string_lengths(values)

            def publish_and_check(index):
                owner, page_id, account_id, _, _, values = users[index]
                values["idempotency_key"] = f"load-{count}-{index}"
                values["caption"] = f"isolated-load-marker-{owner}"
                validate_fixture_string_lengths(values)
                response = clients[index].post("/publishing/create", headers={
                    "Idempotency-Key": values["idempotency_key"],
                }, json={
                    "caption": values["caption"],
                    "media_asset_id": assets[index], "media_type": "image",
                    "facebook_page_id": page_id, "instagram_account_id": account_id,
                })
                if response.status_code != 200:
                    return {"index": index, "status": response.status_code, "issue": "create"}
                group = response.json()
                history = clients[index].get("/publishing/history?page=1&page_size=10")
                foreign_asset = clients[index].get(f"/media/assets/{assets[(index + 1) % count]}")
                foreign_group = clients[index].get(f"/publishing/{group['id']}")
                payload = history.json()
                own_only = (history.status_code == 200 and payload["total"] == 1
                            and len(payload["items"]) == 1
                            and payload["items"][0]["caption"] == values["caption"])
                if not own_only or foreign_asset.status_code != 404 or foreign_group.status_code != 200:
                    # The final read is owner-scoped; check another owner's group separately below.
                    return {"index": index, "status": 500, "issue": "isolation"}
                validate_fixture_string_lengths({**values, "publishing_group_id": group["id"]})
                for destination in group["destinations"]:
                    if str(UUID(destination["id"])) != destination["id"]:
                        return {"index": index, "status": 500, "issue": "destination_id"}
                return {"index": index, "status": 200, "group": group["id"]}

            with ThreadPoolExecutor(max_workers=count) as pool:
                published = list(pool.map(publish_and_check, range(count)))
            self.assertTrue(all(row["status"] == 200 for row in published),
                            f"Load workflow failed: {[r for r in published if r['status'] != 200][:3]}")

            # Every user must see 404 when addressing another owner's publishing group.
            foreign_checks = []
            for index, row in enumerate(published):
                foreign_checks.append(clients[index].get(
                    f"/publishing/{published[(index + 1) % count]['group']}"
                ).status_code)
            self.assertTrue(all(code == 404 for code in foreign_checks))
            self.meta_fb.assert_not_called()
            self.meta_ig.assert_not_called()
            summaries.append({
                "users": count, "uploads": len(assets), "upload_busy_first_wave": len(throttled),
                "publishing_groups": len(published), "isolated_histories": count,
                "cross_owner_denials": count, "elapsed_seconds": round(perf_counter() - started, 2),
            })
        type(self).load_summary = summaries

    def test_concurrent_quota_race(self):
        # User.id is VARCHAR(36) in PostgreSQL; use the same UUID shape as production.
        owner = quota_race_owner_id()
        with self.session.begin() as db:
            db.add(User(id=owner))
        barrier = Barrier(2, timeout=TIMEOUT)

        def insert_asset(_):
            barrier.wait()
            try:
                with self.session.begin() as db:
                    enforce_media_storage_quota(db, owner, 60)
                    db.add(MediaAsset(
                        owner_user_id=owner, storage_key=uuid4().hex + ".jpg",
                        media_type="image", mime_type="image/jpeg", file_size=60,
                        sha256_hex="c" * 64,
                    ))
                return "saved"
            except HTTPException as exc:
                if exc.status_code != 413:
                    raise
                return "quota"

        with patch.dict(os.environ, MEDIA_STORAGE_QUOTA_BYTES="100"):
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(insert_asset, range(2)))
        self.assertCountEqual(results, ["saved", "quota"])
        with self.session() as db:
            size = db.scalar(select(func.sum(MediaAsset.file_size)).where(
                MediaAsset.owner_user_id == owner
            ))
        self.assertEqual(size, 60)


def create_load_engine(test_class):
    """Expand only the isolated test engine's pool for the concurrent harness."""
    from sqlalchemy import create_engine
    from tests.test_instagram_publishing_postgres import _checked_connection
    # Keep schema translation and its already-created test schema intact.
    engine = create_engine(
        "postgresql+psycopg://", creator=_checked_connection, hide_parameters=True,
        pool_size=20, max_overflow=10, pool_timeout=30,
    )
    scoped = engine.execution_options(schema_translate_map={None: test_class.schema})
    test_class.session = __import__("sqlalchemy.orm", fromlist=["sessionmaker"]).sessionmaker(
        bind=scoped, autoflush=False,
    )
    return engine
