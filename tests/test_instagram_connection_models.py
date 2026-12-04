import re
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4
from unittest.mock import patch

from sqlalchemy import create_engine, event, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

import instagram_credentials
from database import Base
from instagram_credentials import (
    InstagramCredentialDecryptionError,
    disconnect_instagram_account_credential,
    encrypt_instagram_access_token,
    get_instagram_account_access_token,
    store_instagram_account_credential,
)
from models import InstagramAccountCredential, Post, User


TEST_ENCRYPTION_KEY = bytes(range(32))
MIGRATION_PATH = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "postgres"
    / "010_add_instagram_account_connections.sql"
)


def _normalized_sql(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip().upper()


class InstagramAccountCredentialTests(unittest.TestCase):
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

    def _add_users(self, db, count=1):
        user_ids = [str(uuid4()) for _ in range(count)]
        db.add_all(User(id=user_id) for user_id in user_ids)
        db.flush()
        return user_ids

    def test_encryption_is_randomized_and_bound_to_owner_and_instagram_account(self):
        owner_id = str(uuid4())
        instagram_user_id = "instagram-user-1"
        token = "test-instagram-access-token"
        with patch.object(
            instagram_credentials,
            "_encryption_key",
            return_value=TEST_ENCRYPTION_KEY,
        ):
            encrypted, key_version = encrypt_instagram_access_token(
                token,
                owner_id,
                instagram_user_id,
            )
            encrypted_again, _ = encrypt_instagram_access_token(
                token,
                owner_id,
                instagram_user_id,
            )

            self.assertNotEqual(encrypted, encrypted_again)
            self.assertNotIn(token.encode("utf-8"), encrypted)
            self.assertEqual(key_version, 1)

            for other_owner, other_account in (
                (str(uuid4()), instagram_user_id),
                (owner_id, "different-instagram-user"),
            ):
                with self.subTest(owner=other_owner, account=other_account):
                    with self.assertRaises(InstagramCredentialDecryptionError):
                        instagram_credentials.decrypt_instagram_access_token(
                            encrypted,
                            other_owner,
                            other_account,
                            key_version,
                        )

            self.assertEqual(
                instagram_credentials.decrypt_instagram_access_token(
                    encrypted,
                    owner_id,
                    instagram_user_id,
                    key_version,
                ),
                token,
            )

    def test_multiple_accounts_per_owner_and_account_uniqueness(self):
        with self.session_factory() as db:
            owner_id = self._add_users(db)[0]
            db.add_all(
                (
                    InstagramAccountCredential(
                        internal_user_id=owner_id,
                        instagram_user_id="instagram-user-1",
                        encrypted_access_token=b"ciphertext-1",
                        encryption_key_version=1,
                    ),
                    InstagramAccountCredential(
                        internal_user_id=owner_id,
                        instagram_user_id="instagram-user-2",
                        encrypted_access_token=b"ciphertext-2",
                        encryption_key_version=1,
                    ),
                )
            )
            db.commit()
            credentials = db.scalars(
                select(InstagramAccountCredential).where(
                    InstagramAccountCredential.internal_user_id == owner_id
                )
            ).all()
            self.assertEqual(
                {credential.instagram_user_id for credential in credentials},
                {"instagram-user-1", "instagram-user-2"},
            )

            db.add(
                InstagramAccountCredential(
                    internal_user_id=owner_id,
                    instagram_user_id="instagram-user-1",
                    encrypted_access_token=b"duplicate",
                    encryption_key_version=1,
                )
            )
            with self.assertRaises(IntegrityError):
                db.commit()

    def test_credentials_are_encrypted_owner_scoped_and_disconnect_scrubs_token(self):
        with self.session_factory() as db:
            owner_a, owner_b = self._add_users(db, count=2)
            expiration = datetime.now(timezone.utc) + timedelta(days=30)
            with patch.object(
                instagram_credentials,
                "_encryption_key",
                return_value=TEST_ENCRYPTION_KEY,
            ):
                credential = store_instagram_account_credential(
                    db,
                    owner_a,
                    "instagram-user-1",
                    "private-instagram-token",
                    instagram_username="example",
                    account_type="BUSINESS",
                    token_expires_at=expiration,
                    granted_permissions=[
                        "instagram_business_content_publish",
                        "instagram_business_basic",
                        "instagram_business_basic",
                    ],
                )
                db.commit()

                self.assertNotIn(
                    b"private-instagram-token",
                    credential.encrypted_access_token,
                )
                self.assertEqual(
                    credential.granted_permissions,
                    [
                        "instagram_business_basic",
                        "instagram_business_content_publish",
                    ],
                )
                self.assertEqual(
                    get_instagram_account_access_token(
                        db,
                        owner_a,
                        "instagram-user-1",
                    ),
                    "private-instagram-token",
                )
                self.assertIsNone(
                    get_instagram_account_access_token(
                        db,
                        owner_b,
                        "instagram-user-1",
                    )
                )
                self.assertIsNone(
                    get_instagram_account_access_token(
                        db,
                        owner_a,
                        "instagram-user-1",
                        now=expiration + timedelta(seconds=1),
                    )
                )

                post = Post(
                    owner_user_id=owner_a,
                    instagram_account_id="instagram-user-1",
                    platform="instagram",
                    status="pending",
                )
                db.add(post)
                db.commit()

                self.assertTrue(
                    disconnect_instagram_account_credential(
                        db,
                        owner_a,
                        "instagram-user-1",
                    )
                )
                db.commit()
                db.refresh(credential)
                self.assertFalse(credential.is_active)
                self.assertIsNone(credential.encrypted_access_token)
                self.assertIsNone(credential.token_expires_at)
                self.assertEqual(credential.granted_permissions, [])
                self.assertIsNone(
                    get_instagram_account_access_token(
                        db,
                        owner_a,
                        "instagram-user-1",
                    )
                )
                self.assertFalse(
                    disconnect_instagram_account_credential(
                        db,
                        owner_a,
                        "instagram-user-1",
                    )
                )

                db.delete(credential)
                with self.assertRaises(IntegrityError):
                    db.commit()

    def test_database_enforces_active_token_and_positive_key_version(self):
        with self.session_factory() as db:
            owner_id = self._add_users(db)[0]
            db.add(
                InstagramAccountCredential(
                    internal_user_id=owner_id,
                    instagram_user_id="instagram-user-1",
                    encrypted_access_token=b"ciphertext",
                    encryption_key_version=1,
                    is_active=False,
                )
            )
            with self.assertRaises(IntegrityError):
                db.commit()
            db.rollback()

            db.add(
                InstagramAccountCredential(
                    internal_user_id=owner_id,
                    instagram_user_id="instagram-user-2",
                    encrypted_access_token=b"ciphertext",
                    encryption_key_version=0,
                    is_active=True,
                )
            )
            with self.assertRaises(IntegrityError):
                db.commit()

    def test_post_account_target_is_owner_scoped_and_nullable_for_legacy_posts(self):
        with self.session_factory() as db:
            owner_a, owner_b = self._add_users(db, count=2)
            db.add(
                InstagramAccountCredential(
                    internal_user_id=owner_a,
                    instagram_user_id="instagram-user-1",
                    encrypted_access_token=b"ciphertext",
                    encryption_key_version=1,
                )
            )
            db.flush()
            valid_post = Post(
                owner_user_id=owner_a,
                instagram_account_id="instagram-user-1",
                platform="instagram",
                status="pending",
            )
            legacy_post = Post(
                owner_user_id=None,
                instagram_account_id=None,
                platform="instagram",
                status="pending",
            )
            db.add_all((valid_post, legacy_post))
            db.commit()

            db.add(
                Post(
                    owner_user_id=owner_b,
                    instagram_account_id="instagram-user-1",
                    platform="instagram",
                    status="pending",
                )
            )
            with self.assertRaises(IntegrityError):
                db.commit()
            db.rollback()

            db.add(
                Post(
                    owner_user_id=None,
                    instagram_account_id="instagram-user-1",
                    platform="instagram",
                    status="pending",
                )
            )
            with self.assertRaises(IntegrityError):
                db.commit()

    def test_migration_adds_only_nullable_instagram_target_and_new_tables(self):
        migration = _normalized_sql(MIGRATION_PATH.read_text(encoding="utf-8"))
        self.assertIn(
            "CREATE TABLE IF NOT EXISTS PUBLIC.INSTAGRAM_ACCOUNT_CREDENTIALS",
            migration,
        )
        self.assertIn(
            "CREATE TABLE IF NOT EXISTS PUBLIC.INSTAGRAM_OAUTH_CONNECTION_STATES",
            migration,
        )
        self.assertIn(
            "ADD COLUMN IF NOT EXISTS INSTAGRAM_ACCOUNT_ID VARCHAR(255) NULL",
            migration,
        )
        self.assertIn(
            "FOREIGN KEY (OWNER_USER_ID, INSTAGRAM_ACCOUNT_ID) REFERENCES "
            "PUBLIC.INSTAGRAM_ACCOUNT_CREDENTIALS "
            "(INTERNAL_USER_ID, INSTAGRAM_USER_ID) ON DELETE RESTRICT",
            migration,
        )
        self.assertIn(
            "FOREIGN KEY (SESSION_ID_HASH, INTERNAL_USER_ID) REFERENCES "
            "PUBLIC.BACKEND_SESSIONS (SESSION_ID_HASH, INTERNAL_USER_ID) "
            "ON DELETE CASCADE",
            migration,
        )
        self.assertNotRegex(
            migration,
            r"(?im)(?:^|;)\s*(?:UPDATE|DELETE\s+FROM|TRUNCATE|DROP)\b",
        )
        self.assertNotIn("INSTAGRAM_OAUTH_PENDING", migration)
        self.assertEqual(
            InstagramAccountCredential.__table__.c.instagram_user_id.type.length,
            255,
        )


if __name__ == "__main__":
    unittest.main()
