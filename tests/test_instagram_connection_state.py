import hashlib
import unittest
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import create_engine, event
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from database import Base
from facebook_oauth import backend_session_id_hash
from instagram_connection_state import (
    cleanup_instagram_connection_states,
    consume_instagram_connection_state,
    create_instagram_connection_state,
    is_instagram_connection_state_pending,
)
from models import BackendSessionRecord, InstagramOAuthConnectionState, User


class InstagramConnectionStateTests(unittest.TestCase):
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

    def _add_user_and_session(
        self,
        db,
        expires_at: datetime | None = None,
    ) -> tuple[str, str]:
        owner_id = str(uuid4())
        session_id = "instagram-backend-session-" + owner_id
        db.add(User(id=owner_id))
        db.flush()
        db.add(
            BackendSessionRecord(
                session_id_hash=backend_session_id_hash(session_id),
                user_id="test:subject",
                internal_user_id=owner_id,
                expires_at=expires_at
                or datetime.now(timezone.utc) + timedelta(hours=1),
            )
        )
        db.flush()
        return owner_id, session_id

    def test_state_is_hashed_session_bound_expiring_and_single_use(self):
        now = datetime.now(timezone.utc)
        with self.session_factory() as db:
            owner_a, session_a = self._add_user_and_session(db)
            owner_b, session_b = self._add_user_and_session(db)
            state, record = create_instagram_connection_state(
                db,
                owner_a,
                session_a,
                now=now,
            )
            db.commit()

            expected_hash = hashlib.sha256(state.encode("utf-8")).hexdigest()
            self.assertEqual(record.state_hash, expected_hash)
            self.assertNotEqual(state, record.state_hash)
            self.assertEqual(len(record.state_hash), 64)
            self.assertTrue(
                is_instagram_connection_state_pending(
                    db,
                    state,
                    owner_a,
                    session_a,
                    now=now,
                )
            )
            self.assertFalse(
                is_instagram_connection_state_pending(
                    db,
                    state,
                    owner_b,
                    session_b,
                    now=now,
                )
            )
            self.assertFalse(
                consume_instagram_connection_state(
                    db,
                    state,
                    owner_a,
                    session_b,
                    now=now,
                )
            )
            self.assertTrue(
                consume_instagram_connection_state(
                    db,
                    state,
                    owner_a,
                    session_a,
                    now=now,
                )
            )
            self.assertFalse(
                consume_instagram_connection_state(
                    db,
                    state,
                    owner_a,
                    session_a,
                    now=now,
                )
            )

    def test_expired_or_revoked_sessions_cannot_consume_state_and_are_cleaned(self):
        now = datetime.now(timezone.utc)
        with self.session_factory() as db:
            owner_id, session_id = self._add_user_and_session(db)
            expired_state, _ = create_instagram_connection_state(
                db,
                owner_id,
                session_id,
                now=now,
                ttl_seconds=1,
            )
            self.assertFalse(
                consume_instagram_connection_state(
                    db,
                    expired_state,
                    owner_id,
                    session_id,
                    now=now + timedelta(seconds=2),
                )
            )

            revoked_state, _ = create_instagram_connection_state(
                db,
                owner_id,
                session_id,
                now=now,
            )
            session = db.get(
                BackendSessionRecord,
                backend_session_id_hash(session_id),
            )
            session.revoked_at = now
            db.commit()

            self.assertFalse(
                is_instagram_connection_state_pending(
                    db,
                    revoked_state,
                    owner_id,
                    session_id,
                    now=now,
                )
            )
            self.assertFalse(
                consume_instagram_connection_state(
                    db,
                    revoked_state,
                    owner_id,
                    session_id,
                    now=now,
                )
            )
            self.assertEqual(
                cleanup_instagram_connection_states(
                    db,
                    now=now + timedelta(seconds=2),
                ),
                2,
            )

    def test_database_rejects_bad_hash_expiry_and_session_owner_mismatch(self):
        now = datetime.now(timezone.utc)
        with self.session_factory() as db:
            owner_a, session_a = self._add_user_and_session(db)
            owner_b, _ = self._add_user_and_session(db)
            session_hash = backend_session_id_hash(session_a)

            for state_hash, state_owner, created_at, expires_at in (
                (
                    "too-short",
                    owner_a,
                    now,
                    now + timedelta(minutes=5),
                ),
                (
                    "a" * 64,
                    owner_a,
                    now,
                    now,
                ),
                (
                    "b" * 64,
                    owner_b,
                    now,
                    now + timedelta(minutes=5),
                ),
            ):
                with self.subTest(state_hash=state_hash[:8], owner=state_owner):
                    db.add(
                        InstagramOAuthConnectionState(
                            state_hash=state_hash,
                            internal_user_id=state_owner,
                            session_id_hash=session_hash,
                            created_at=created_at,
                            expires_at=expires_at,
                        )
                    )
                    with self.assertRaises(IntegrityError):
                        db.commit()
                    db.rollback()


if __name__ == "__main__":
    unittest.main()
