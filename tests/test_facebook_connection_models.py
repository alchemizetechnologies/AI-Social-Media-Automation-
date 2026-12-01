import hashlib
import re
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4
from unittest.mock import patch

from sqlalchemy import create_engine, event, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

import facebook_credentials
from database import Base
from facebook_connection_state import (
    cleanup_facebook_connection_flows,
    consume_facebook_connection_state,
    create_facebook_connection_state,
    get_pending_facebook_user_access_token,
    store_pending_facebook_connection,
)
from facebook_credentials import (
    disconnect_facebook_page_credential,
    store_facebook_page_credential,
)
from facebook_oauth import backend_session_id_hash
from models import (
    BackendSessionRecord,
    FacebookOAuthConnectionState,
    FacebookOAuthPendingConnection,
    FacebookPageCredential,
    Post,
    User,
)


TEST_ENCRYPTION_KEY = bytes(range(32))
MIGRATION_PATH = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "postgres"
    / "008_add_facebook_page_connections.sql"
)


def _normalized_sql(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip().upper()


class FacebookConnectionModelTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")

        @event.listens_for(self.engine, "connect")
        def enable_foreign_keys(connection, _record):
            cursor = connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        Base.metadata.create_all(self.engine)
        self.session_factory = sessionmaker(bind=self.engine)

    def tearDown(self):
        self.engine.dispose()

    def _add_user(self, db, user_id=None):
        user = User(id=user_id or str(uuid4()))
        db.add(user)
        db.flush()
        return user.id

    def _add_backend_session(self, db, internal_user_id, session_id, expires_at=None):
        record = BackendSessionRecord(
            session_id_hash=backend_session_id_hash(session_id),
            user_id="facebook:app:subject",
            internal_user_id=internal_user_id,
            expires_at=expires_at or datetime.now(timezone.utc) + timedelta(hours=1),
        )
        db.add(record)
        db.flush()
        return record

    def test_page_credentials_require_token_iff_active_and_disconnect_scrubs_token(self):
        with self.session_factory() as db:
            owner_id = self._add_user(db)
            credential = FacebookPageCredential(
                internal_user_id=owner_id,
                page_id="page-1",
                encrypted_access_token=b"ciphertext",
                encryption_key_version=1,
                is_active=True,
            )
            db.add(credential)
            db.commit()

            credential.is_active = False
            with self.assertRaises(IntegrityError):
                db.commit()
            db.rollback()

            credential = db.scalar(
                select(FacebookPageCredential).where(
                    FacebookPageCredential.internal_user_id == owner_id
                )
            )
            credential.is_active = False
            credential.encrypted_access_token = None
            db.commit()

            credential.is_active = True
            with self.assertRaises(IntegrityError):
                db.commit()
            db.rollback()

        with self.session_factory() as db:
            owner_id = self._add_user(db)
            with patch.object(
                facebook_credentials,
                "_encryption_key",
                return_value=TEST_ENCRYPTION_KEY,
            ):
                store_facebook_page_credential(
                    db,
                    owner_id,
                    "page-2",
                    "test-page-token",
                    page_name="Example Page",
                )
                db.commit()
                self.assertTrue(
                    disconnect_facebook_page_credential(
                        db,
                        owner_id,
                        "page-2",
                    )
                )
                db.commit()
                credential = db.scalar(
                    select(FacebookPageCredential).where(
                        FacebookPageCredential.internal_user_id == owner_id,
                        FacebookPageCredential.page_id == "page-2",
                    )
                )
                self.assertFalse(credential.is_active)
                self.assertIsNone(credential.encrypted_access_token)
                self.assertIsNone(
                    facebook_credentials.get_facebook_page_access_token(
                        db,
                        owner_id,
                        "page-2",
                    )
                )

    def test_post_page_foreign_key_prevents_cross_owner_targeting(self):
        with self.session_factory() as db:
            owner_a = self._add_user(db)
            owner_b = self._add_user(db)
            db.add(
                FacebookPageCredential(
                    internal_user_id=owner_a,
                    page_id="same-page-id",
                    encrypted_access_token=b"owner-a-token",
                    encryption_key_version=1,
                    is_active=True,
                )
            )
            db.flush()

            db.add(
                Post(
                    owner_user_id=owner_a,
                    facebook_page_id="same-page-id",
                    platform="facebook",
                    status="pending",
                )
            )
            db.commit()

            db.add(
                Post(
                    owner_user_id=owner_b,
                    facebook_page_id="same-page-id",
                    platform="facebook",
                    status="pending",
                )
            )
            with self.assertRaises(IntegrityError):
                db.commit()
            db.rollback()

            db.add(
                Post(
                    owner_user_id=None,
                    facebook_page_id="same-page-id",
                    platform="facebook",
                    status="pending",
                )
            )
            with self.assertRaises(IntegrityError):
                db.commit()

    def test_oauth_state_is_bound_to_owner_and_backend_session_and_consumed_once(self):
        now = datetime.now(timezone.utc)
        with self.session_factory() as db:
            owner_a = self._add_user(db)
            owner_b = self._add_user(db)
            session_a = "backend-session-owner-a"
            session_b = "backend-session-owner-b"
            self._add_backend_session(db, owner_a, session_a, now + timedelta(hours=1))
            self._add_backend_session(db, owner_b, session_b, now + timedelta(hours=1))

            state, record = create_facebook_connection_state(
                db,
                owner_a,
                session_a,
                now=now,
            )
            db.commit()
            self.assertNotEqual(state, record.state_hash)
            self.assertFalse(
                consume_facebook_connection_state(
                    db,
                    state,
                    owner_b,
                    session_a,
                    now=now,
                )
            )
            self.assertFalse(
                consume_facebook_connection_state(
                    db,
                    state,
                    owner_a,
                    session_b,
                    now=now,
                )
            )
            self.assertTrue(
                consume_facebook_connection_state(
                    db,
                    state,
                    owner_a,
                    session_a,
                    now=now,
                )
            )
            self.assertFalse(
                consume_facebook_connection_state(
                    db,
                    state,
                    owner_a,
                    session_a,
                    now=now,
                )
            )

    def test_database_rejects_state_bound_to_another_users_session(self):
        with self.session_factory() as db:
            owner_a = self._add_user(db)
            owner_b = self._add_user(db)
            session_id = "backend-session-owner-a"
            self._add_backend_session(db, owner_a, session_id)
            db.add(
                FacebookOAuthConnectionState(
                    state_hash="a" * 64,
                    internal_user_id=owner_b,
                    session_id_hash=backend_session_id_hash(session_id),
                    created_at=datetime.now(timezone.utc),
                    expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
                )
            )
            with self.assertRaises(IntegrityError):
                db.commit()

    def test_database_rejects_pending_token_bound_to_another_session_owner(self):
        now = datetime.now(timezone.utc)
        with self.session_factory() as db:
            owner_a = self._add_user(db)
            owner_b = self._add_user(db)
            session_a = "backend-session-owner-a"
            self._add_backend_session(db, owner_a, session_a)
            state, _ = create_facebook_connection_state(
                db,
                owner_a,
                session_a,
                now=now,
            )
            self.assertTrue(
                consume_facebook_connection_state(
                    db,
                    state,
                    owner_a,
                    session_a,
                    now=now,
                )
            )
            db.add(
                FacebookOAuthPendingConnection(
                    state_hash=hashlib.sha256(state.encode("utf-8")).hexdigest(),
                    internal_user_id=owner_b,
                    session_id_hash=backend_session_id_hash(session_a),
                    encrypted_user_access_token=b"ciphertext",
                    encryption_key_version=1,
                    created_at=now,
                    expires_at=now + timedelta(minutes=5),
                )
            )
            with self.assertRaises(IntegrityError):
                db.commit()

    def test_state_expiry_and_revocation_block_consumption_and_cleanup_pending_token(self):
        now = datetime.now(timezone.utc)
        with self.session_factory() as db:
            owner_id = self._add_user(db)
            session_id = "backend-session-owner"
            session_record = self._add_backend_session(
                db,
                owner_id,
                session_id,
                now + timedelta(hours=1),
            )
            expired_state, _ = create_facebook_connection_state(
                db,
                owner_id,
                session_id,
                now=now,
                ttl_seconds=1,
            )
            self.assertFalse(
                consume_facebook_connection_state(
                    db,
                    expired_state,
                    owner_id,
                    session_id,
                    now=now + timedelta(seconds=2),
                )
            )

            state, _ = create_facebook_connection_state(
                db,
                owner_id,
                session_id,
                now=now,
            )
            self.assertTrue(
                consume_facebook_connection_state(
                    db,
                    state,
                    owner_id,
                    session_id,
                    now=now,
                )
            )
            with patch.object(
                facebook_credentials,
                "_encryption_key",
                return_value=TEST_ENCRYPTION_KEY,
            ):
                pending = store_pending_facebook_connection(
                    db,
                    state,
                    owner_id,
                    session_id,
                    "temporary-user-token",
                    now=now,
                )
                pending_state_hash = pending.state_hash
                db.commit()
                self.assertNotIn(
                    b"temporary-user-token",
                    pending.encrypted_user_access_token,
                )
                self.assertEqual(
                    get_pending_facebook_user_access_token(
                        db,
                        state,
                        owner_id,
                        session_id,
                        now=now,
                    ),
                    "temporary-user-token",
                )
                self.assertIsNone(
                    get_pending_facebook_user_access_token(
                        db,
                        state,
                        str(uuid4()),
                        session_id,
                        now=now,
                    )
                )

            session_record.revoked_at = now
            db.commit()
            pending_deleted, states_deleted = cleanup_facebook_connection_flows(
                db,
                now=now + timedelta(seconds=1),
            )
            self.assertEqual(pending_deleted, 1)
            self.assertEqual(states_deleted, 2)
            self.assertIsNone(
                db.get(FacebookOAuthPendingConnection, pending_state_hash)
            )
            self.assertIsNone(
                db.get(FacebookOAuthConnectionState, pending_state_hash)
            )

    def test_migration_and_model_definitions_match_and_preserve_existing_rows(self):
        migration = _normalized_sql(MIGRATION_PATH.read_text(encoding="utf-8"))
        credential_table = FacebookPageCredential.__table__
        post_table = Post.__table__
        state_table = FacebookOAuthConnectionState.__table__
        pending_table = FacebookOAuthPendingConnection.__table__

        self.assertIn("ALTER COLUMN ENCRYPTED_ACCESS_TOKEN DROP NOT NULL", migration)
        self.assertIn("ADD COLUMN IF NOT EXISTS PAGE_NAME VARCHAR(255)", migration)
        self.assertIn(
            "ADD COLUMN IF NOT EXISTS IS_ACTIVE BOOLEAN NOT NULL DEFAULT TRUE",
            migration,
        )
        self.assertIn("ADD COLUMN IF NOT EXISTS FACEBOOK_PAGE_ID VARCHAR(255)", migration)
        self.assertIn(
            "CHECK ( (IS_ACTIVE AND ENCRYPTED_ACCESS_TOKEN IS NOT NULL) "
            "OR (NOT IS_ACTIVE AND ENCRYPTED_ACCESS_TOKEN IS NULL) )",
            migration,
        )
        self.assertIn(
            "FOREIGN KEY (OWNER_USER_ID, FACEBOOK_PAGE_ID) REFERENCES "
            "PUBLIC.FACEBOOK_PAGE_CREDENTIALS (INTERNAL_USER_ID, PAGE_ID) "
            "ON DELETE RESTRICT",
            migration,
        )
        self.assertIn(
            "FOREIGN KEY (SESSION_ID_HASH, INTERNAL_USER_ID) REFERENCES "
            "PUBLIC.BACKEND_SESSIONS (SESSION_ID_HASH, INTERNAL_USER_ID) "
            "ON DELETE CASCADE",
            migration,
        )
        self.assertIn(
            "CREATE TABLE IF NOT EXISTS PUBLIC.FACEBOOK_OAUTH_CONNECTION_STATES",
            migration,
        )
        self.assertIn(
            "CREATE TABLE IF NOT EXISTS PUBLIC.FACEBOOK_OAUTH_PENDING_CONNECTIONS",
            migration,
        )
        self.assertNotRegex(
            migration,
            r"(?im)(?:^|;)\s*(?:UPDATE|DELETE\s+FROM|TRUNCATE|DROP)\b",
        )

        self.assertTrue(credential_table.c.encrypted_access_token.nullable)
        self.assertTrue(credential_table.c.page_name.nullable)
        self.assertFalse(credential_table.c.is_active.nullable)
        self.assertIn("facebook_page_id", post_table.c)
        self.assertTrue(post_table.c.facebook_page_id.nullable)
        self.assertEqual(state_table.c.session_id_hash.type.length, 64)
        self.assertEqual(
            pending_table.c.encrypted_user_access_token.type.__class__.__name__,
            "LargeBinary",
        )
