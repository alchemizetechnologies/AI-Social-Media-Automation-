import base64
import re
import unittest
from pathlib import Path
from uuid import uuid4
from unittest.mock import patch

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

import facebook_credentials
from database import Base
from facebook_credentials import (
    FacebookCredentialConfigurationError,
    FacebookCredentialDecryptionError,
    decrypt_page_access_token,
    encrypt_page_access_token,
    get_facebook_page_access_token,
    store_facebook_page_credential,
)
from models import FacebookPageCredential, User


TEST_ENCRYPTION_KEY = bytes(range(32))
MIGRATION_PATH = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "postgres"
    / "007_add_facebook_page_credentials.sql"
)


def _normalized_sql(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip().upper()


class FacebookPageCredentialEncryptionTests(unittest.TestCase):
    def test_encryption_is_randomized_and_bound_to_owner_and_page(self):
        token = "test-page-access-token"
        owner_id = str(uuid4())
        page_id = "test-page-id"
        with patch.object(
            facebook_credentials,
            "_encryption_key",
            return_value=TEST_ENCRYPTION_KEY,
        ):
            encrypted, key_version = encrypt_page_access_token(
                token,
                owner_id,
                page_id,
            )
            encrypted_again, _ = encrypt_page_access_token(
                token,
                owner_id,
                page_id,
            )

            self.assertNotEqual(encrypted, encrypted_again)
            self.assertNotIn(token.encode("utf-8"), encrypted)
            self.assertEqual(key_version, 1)
            self.assertEqual(
                decrypt_page_access_token(
                    encrypted,
                    owner_id,
                    page_id,
                    key_version,
                ),
                token,
            )

            for other_owner, other_page in (
                (str(uuid4()), page_id),
                (owner_id, "different-page-id"),
            ):
                with self.subTest(owner=other_owner, page=other_page):
                    with self.assertRaises(FacebookCredentialDecryptionError):
                        decrypt_page_access_token(
                            encrypted,
                            other_owner,
                            other_page,
                            key_version,
                        )

    def test_missing_or_invalid_encryption_key_fails_closed(self):
        with patch.object(facebook_credentials.os, "getenv", return_value=""):
            with self.assertRaises(FacebookCredentialConfigurationError):
                facebook_credentials._encryption_key()

        invalid_key = base64.urlsafe_b64encode(b"too-short").decode("ascii")
        with patch.object(
            facebook_credentials.os,
            "getenv",
            return_value=invalid_key,
        ):
            with self.assertRaises(FacebookCredentialConfigurationError):
                facebook_credentials._encryption_key()

    def test_corrupted_ciphertext_and_unknown_key_version_are_rejected(self):
        token = "test-page-access-token"
        owner_id = str(uuid4())
        page_id = "test-page-id"
        with patch.object(
            facebook_credentials,
            "_encryption_key",
            return_value=TEST_ENCRYPTION_KEY,
        ):
            encrypted, key_version = encrypt_page_access_token(
                token,
                owner_id,
                page_id,
            )
            corrupted = encrypted[:-1] + bytes([encrypted[-1] ^ 1])

            for ciphertext, version in (
                (corrupted, key_version),
                (encrypted, key_version + 1),
                (b"short", key_version),
            ):
                with self.subTest(version=version, length=len(ciphertext)):
                    with self.assertRaises(FacebookCredentialDecryptionError) as raised:
                        decrypt_page_access_token(
                            ciphertext,
                            owner_id,
                            page_id,
                            version,
                        )
                    self.assertNotIn(token, str(raised.exception))

    def test_credentials_are_encrypted_and_isolated_by_owner_and_page(self):
        engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(engine)
        session_factory = sessionmaker(bind=engine)
        owner_a = str(uuid4())
        owner_b = str(uuid4())
        page_id = "test-page-id"
        token_a = "test-page-token-a"
        token_b = "test-page-token-b"

        try:
            with session_factory() as db:
                db.add_all((User(id=owner_a), User(id=owner_b)))
                db.flush()
                with patch.object(
                    facebook_credentials,
                    "_encryption_key",
                    return_value=TEST_ENCRYPTION_KEY,
                ):
                    store_facebook_page_credential(
                        db,
                        owner_a,
                        page_id,
                        token_a,
                    )
                    store_facebook_page_credential(
                        db,
                        owner_b,
                        page_id,
                        token_b,
                    )
                    db.commit()

                    records = db.scalars(
                        select(FacebookPageCredential).order_by(
                            FacebookPageCredential.internal_user_id
                        )
                    ).all()
                    self.assertEqual(len(records), 2)
                    for record in records:
                        self.assertNotIn(
                            token_a.encode("utf-8"),
                            record.encrypted_access_token,
                        )
                        self.assertNotIn(
                            token_b.encode("utf-8"),
                            record.encrypted_access_token,
                        )

                    self.assertEqual(
                        get_facebook_page_access_token(db, owner_a, page_id),
                        token_a,
                    )
                    self.assertEqual(
                        get_facebook_page_access_token(db, owner_b, page_id),
                        token_b,
                    )
                    self.assertIsNone(
                        get_facebook_page_access_token(
                            db,
                            owner_a,
                            "unconfigured-page",
                        )
                    )
        finally:
            engine.dispose()

    def test_migration_adds_only_encrypted_credential_storage(self):
        migration = _normalized_sql(MIGRATION_PATH.read_text(encoding="utf-8"))
        table = FacebookPageCredential.__table__

        self.assertIn("CREATE TABLE IF NOT EXISTS PUBLIC.FACEBOOK_PAGE_CREDENTIALS", migration)
        self.assertIn("ENCRYPTED_ACCESS_TOKEN BYTEA NOT NULL", migration)
        self.assertIn(
            "INTERNAL_USER_ID VARCHAR(36) NOT NULL REFERENCES PUBLIC.USERS (ID) "
            "ON DELETE RESTRICT",
            migration,
        )
        self.assertIn(
            "UNIQUE (INTERNAL_USER_ID, PAGE_ID)",
            migration,
        )
        self.assertNotRegex(
            migration,
            r"(?im)(?:^|;)\s*(?:UPDATE|DELETE\s+FROM|TRUNCATE|DROP|ALTER)\b",
        )
        self.assertEqual(table.name, "facebook_page_credentials")
        self.assertEqual(table.c.encrypted_access_token.type.__class__.__name__, "LargeBinary")
