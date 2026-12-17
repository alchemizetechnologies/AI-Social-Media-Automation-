import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import create_engine, event, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

import instagram_credentials
import main
from database import Base
from instagram_business_credentials import (
    InstagramBusinessAccount,
    InstagramBusinessConnectionConcurrencyError,
    InstagramBusinessConnectionConflict,
    disconnect_instagram_business_account,
    disconnect_instagram_business_connection,
    get_instagram_business_connection_token,
    get_instagram_publishing_token,
    replace_instagram_business_connection_token,
    revoke_instagram_business_connection,
    store_instagram_business_connection,
)
from instagram_credentials import (
    decrypt_instagram_business_connection_token,
    decrypt_instagram_access_token,
    encrypt_instagram_access_token,
    get_instagram_account_access_token,
)
from models import (
    InstagramAccountCredential,
    InstagramBusinessConnection,
    InstagramBusinessConnectionPermission,
    Post,
    User,
)


TEST_ENCRYPTION_KEY = bytes(range(32))
REQUESTED_PERMISSIONS = (
    "instagram_basic",
    "instagram_content_publish",
)


class InstagramBusinessCredentialTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")

        @event.listens_for(self.engine, "connect")
        def enable_foreign_keys(connection, _record):
            cursor = connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        Base.metadata.create_all(self.engine)
        self.session_factory = sessionmaker(bind=self.engine)
        self.now = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)
        self.encryption_patcher = patch.object(
            instagram_credentials,
            "_encryption_key",
            return_value=TEST_ENCRYPTION_KEY,
        )
        self.encryption_patcher.start()

    def tearDown(self):
        self.encryption_patcher.stop()
        self.engine.dispose()

    def _add_users(self, db, count=1):
        user_ids = [str(uuid4()) for _ in range(count)]
        db.add_all(User(id=user_id) for user_id in user_ids)
        db.flush()
        return user_ids

    def _store(
        self,
        db,
        owner_id,
        business_id,
        accounts,
        token="system-user-token",
        config_id="test-config",
        expected_token_version=None,
        explicitly_reactivate_account_ids=(),
        expiry_kind="never",
        expires_at=None,
        granted=REQUESTED_PERMISSIONS,
    ):
        return store_instagram_business_connection(
            db,
            owner_id,
            business_id,
            config_id,
            token,
            accounts,
            REQUESTED_PERMISSIONS,
            granted,
            expiry_kind,
            token_expires_at=expires_at,
            expected_token_version=expected_token_version,
            explicitly_reactivate_account_ids=(
                explicitly_reactivate_account_ids
            ),
            now=self.now,
        )

    def test_publishing_resolves_only_explicit_owner_and_account(self):
        with self.session_factory() as db, patch("instagram_publishing.get_instagram_credentials") as shared:
            owner, other = self._add_users(db, 2)
            for user, account in ((owner, "101"), (owner, "102"), (other, "103")):
                self._store(db, user, account, [InstagramBusinessAccount(account)], token=account)
            self.assertEqual(main._get_instagram_credentials_for_owner(db, owner, "102"),
                             ("102", "102"))
            for user, account in ((owner, "103"), (other, "101"), (owner, "999"),
                                  (owner, None), ("", "101"), (" " + owner, "101"),
                                  (owner, 101), (owner, "101 "), (owner, "a")):
                with self.assertRaises(main.InstagramConfigurationError):
                    main._get_instagram_credentials_for_owner(db, user, account)
            shared.assert_not_called()

    def test_publishing_cannot_pool_requested_or_cross_connection_permissions(self):
        with self.session_factory() as db:
            owner, other = self._add_users(db, 2)
            self._store(db, owner, "1", [InstagramBusinessAccount("101")],
                        granted=("instagram_basic",))
            self._store(db, owner, "2", [InstagramBusinessAccount("102")],
                        granted=("instagram_content_publish",))
            self._store(db, other, "1", [InstagramBusinessAccount("101")])
            with patch("instagram_business_credentials.decrypt_instagram_business_connection_token") as decrypt:
                for account in ("101", "102"):
                    self.assertIsNone(get_instagram_publishing_token(db, owner, account))
                decrypt.assert_not_called()

    def test_publishing_expiry_boundary_and_disconnect(self):
        with self.session_factory() as db:
            owner, = self._add_users(db)
            expiry = self.now + timedelta(minutes=1)
            connection = self._store(db, owner, "1", [InstagramBusinessAccount("101")],
                                     expiry_kind="finite", expires_at=expiry)
            self.assertTrue(get_instagram_publishing_token(db, owner, "101", self.now))
            self.assertIsNone(get_instagram_publishing_token(db, owner, "101", expiry))
            disconnect_instagram_business_connection(db, owner, connection.id, self.now)
            self.assertIsNone(get_instagram_publishing_token(db, owner, "101", self.now))

    def test_publishing_rejects_inactive_revoked_and_legacy_accounts(self):
        with self.session_factory() as db:
            owner, = self._add_users(db)
            connection = self._store(db, owner, "1", [InstagramBusinessAccount("101")])
            account = db.scalar(select(InstagramAccountCredential))
            account.is_active = False
            db.flush()
            self.assertIsNone(get_instagram_publishing_token(db, owner, "101"))
            account.is_active = True
            db.flush()
            revoke_instagram_business_connection(db, owner, connection.id, self.now)
            self.assertIsNone(get_instagram_publishing_token(db, owner, "101"))
            account.business_connection_id = None
            account.encrypted_access_token = b"legacy"
            db.flush()
            self.assertIsNone(get_instagram_publishing_token(db, owner, "101"))

    def test_publishing_uses_fresh_version_even_with_cached_connection(self):
        with self.session_factory() as db:
            owner, = self._add_users(db)
            connection = self._store(db, owner, "1", [InstagramBusinessAccount("101")])
            db.flush()
            # Simulate a rotation outside the ORM identity map.
            table = InstagramBusinessConnection.__table__
            ciphertext, _ = instagram_credentials.encrypt_instagram_business_connection_token(
                "rotated", owner, connection.id
            )
            db.execute(table.update().where(table.c.id == connection.id).values(
                encrypted_system_user_token=ciphertext, token_version=2
            ))
            self.assertEqual(connection.token_version, 1)
            self.assertEqual(get_instagram_publishing_token(db, owner, "101"), "rotated")
            db.execute(InstagramBusinessConnectionPermission.__table__.delete())
            self.assertIsNone(get_instagram_publishing_token(db, owner, "101"))

    def test_publishing_locks_token_and_grants_in_one_postgresql_statement(self):
        with self.session_factory() as db:
            owner, = self._add_users(db)
            self._store(db, owner, "1", [InstagramBusinessAccount("101")])
            db.flush()
            with patch.object(db, "execute", wraps=db.execute) as execute:
                self.assertTrue(get_instagram_publishing_token(db, owner, "101"))
            execute.assert_called_once()
            query = execute.call_args.args[0]
            sql = str(query.compile(dialect=postgresql.dialect()))
            self.assertIn("FOR SHARE", sql)
            self.assertIn("token_version", sql)
            self.assertEqual(sql.count("verified_granted_at IS NOT NULL"), 2)

    def test_publishing_decryption_failure_is_sanitized(self):
        with self.session_factory() as db:
            owner, = self._add_users(db)
            connection = self._store(db, owner, "1", [InstagramBusinessAccount("101")])
            connection.encrypted_system_user_token = b"corrupt"
            db.flush()
            with self.assertRaises(main.InstagramConfigurationError) as error:
                main._get_instagram_credentials_for_owner(db, owner, "101")
            self.assertEqual(str(error.exception), "Instagram publishing credentials are unavailable.")

    def test_multiple_users_portfolios_and_accounts_share_one_token_per_connection(self):
        with self.session_factory() as db:
            owner_a, owner_b = self._add_users(db, count=2)
            connection_a = self._store(
                db,
                owner_a,
                "business-1",
                [
                    InstagramBusinessAccount("ig-account-1", "one"),
                    InstagramBusinessAccount("ig-account-2", "two"),
                ],
            )
            connection_a_other_portfolio = self._store(
                db,
                owner_a,
                "business-2",
                [InstagramBusinessAccount("ig-account-3", "three")],
            )
            connection_b = self._store(
                db,
                owner_b,
                "business-1",
                [InstagramBusinessAccount("ig-account-1", "one")],
                token="owner-b-token",
            )
            db.commit()

            self.assertNotEqual(connection_a.id, connection_a_other_portfolio.id)
            self.assertNotEqual(connection_a.id, connection_b.id)
            self.assertEqual(
                get_instagram_business_connection_token(
                    db,
                    owner_a,
                    "ig-account-1",
                    now=self.now,
                ),
                "system-user-token",
            )
            self.assertEqual(
                get_instagram_business_connection_token(
                    db,
                    owner_a,
                    "ig-account-2",
                    now=self.now,
                ),
                "system-user-token",
            )
            self.assertEqual(
                get_instagram_business_connection_token(
                    db,
                    owner_b,
                    "ig-account-1",
                    now=self.now,
                ),
                "owner-b-token",
            )
            self.assertIsNone(
                get_instagram_business_connection_token(
                    db,
                    str(uuid4()),
                    "ig-account-1",
                    now=self.now,
                )
            )

            account_rows = db.scalars(
                select(InstagramAccountCredential).where(
                    InstagramAccountCredential.business_connection_id
                    == connection_a.id
                )
            ).all()
            self.assertEqual(len(account_rows), 2)
            self.assertTrue(
                all(row.encrypted_access_token is None for row in account_rows)
            )
            self.assertNotIn(
                b"system-user-token",
                connection_a.encrypted_system_user_token,
            )

    def test_requested_and_verified_granted_permissions_are_separate(self):
        with self.session_factory() as db:
            owner_id = self._add_users(db)[0]
            connection = self._store(
                db,
                owner_id,
                "business-1",
                [InstagramBusinessAccount("ig-account-1")],
                granted=("instagram_basic",),
            )
            db.flush()
            permissions = {
                permission.permission: permission
                for permission in db.scalars(
                    select(InstagramBusinessConnectionPermission).where(
                        InstagramBusinessConnectionPermission.business_connection_id
                        == connection.id
                    )
                ).all()
            }
            self.assertEqual(set(permissions), set(REQUESTED_PERMISSIONS))
            self.assertIsNotNone(permissions["instagram_basic"].verified_granted_at)
            self.assertIsNone(
                permissions["instagram_content_publish"].verified_granted_at
            )

            with self.assertRaises(ValueError):
                self._store(
                    db,
                    owner_id,
                    "business-2",
                    [InstagramBusinessAccount("ig-account-2")],
                    granted=("instagram_manage_messages",),
                )

    def test_unknown_expiry_is_rejected_and_finite_expiry_is_enforced(self):
        with self.session_factory() as db:
            owner_id = self._add_users(db)[0]
            with self.assertRaises(ValueError):
                store_instagram_business_connection(
                    db,
                    owner_id,
                    "business-unknown",
                    "test-config",
                    "token",
                    [InstagramBusinessAccount("ig-unknown")],
                    REQUESTED_PERMISSIONS,
                    REQUESTED_PERMISSIONS,
                    token_expiry_kind="unknown",
                    token_expires_at=None,
                    now=self.now,
                )
            self.assertEqual(
                db.scalar(select(InstagramBusinessConnection.id)),
                None,
            )

            expiration = self.now + timedelta(seconds=30)
            connection = self._store(
                db,
                owner_id,
                "business-finite",
                [InstagramBusinessAccount("ig-finite")],
                expiry_kind="finite",
                expires_at=expiration,
            )
            db.commit()
            self.assertEqual(
                get_instagram_business_connection_token(
                    db,
                    owner_id,
                    "ig-finite",
                    now=expiration - timedelta(seconds=1),
                ),
                "system-user-token",
            )
            self.assertIsNone(
                get_instagram_business_connection_token(
                    db,
                    owner_id,
                    "ig-finite",
                    now=expiration,
                )
            )
            self.assertEqual(connection.token_expiry_kind, "finite")

    def test_token_encryption_binds_owner_and_connection_and_rotation_is_cas(self):
        with self.session_factory() as db:
            owner_id = self._add_users(db)[0]
            connection = self._store(
                db,
                owner_id,
                "business-1",
                [InstagramBusinessAccount("ig-account-1")],
            )
            db.commit()
            encrypted = connection.encrypted_system_user_token
            self.assertEqual(
                decrypt_instagram_business_connection_token(
                    encrypted,
                    owner_id,
                    connection.id,
                    connection.encryption_key_version,
                ),
                "system-user-token",
            )
            for other_owner, other_connection in (
                (str(uuid4()), connection.id),
                (owner_id, str(uuid4())),
            ):
                with self.subTest(owner=other_owner, connection=other_connection):
                    with self.assertRaises(
                        instagram_credentials.InstagramCredentialDecryptionError
                    ):
                        decrypt_instagram_business_connection_token(
                            encrypted,
                            other_owner,
                            other_connection,
                            connection.encryption_key_version,
                        )

            rotated = replace_instagram_business_connection_token(
                db,
                owner_id,
                connection.id,
                "rotated-system-user-token",
                "never",
                None,
                expected_token_version=1,
                now=self.now + timedelta(seconds=1),
            )
            db.commit()
            self.assertEqual(rotated.token_version, 2)
            self.assertEqual(
                get_instagram_business_connection_token(
                    db,
                    owner_id,
                    "ig-account-1",
                    now=self.now,
                ),
                "rotated-system-user-token",
            )
            with self.assertRaises(InstagramBusinessConnectionConcurrencyError):
                replace_instagram_business_connection_token(
                    db,
                    owner_id,
                    connection.id,
                    "stale-token",
                    "never",
                    None,
                    expected_token_version=1,
                    now=self.now + timedelta(seconds=2),
                )
            db.rollback()
            self.assertEqual(
                get_instagram_business_connection_token(
                    db,
                    owner_id,
                    "ig-account-1",
                    now=self.now,
                ),
                "rotated-system-user-token",
            )

    def test_reconnect_does_not_reactivate_individually_disconnected_account(self):
        with self.session_factory() as db:
            owner_id = self._add_users(db)[0]
            connection = self._store(
                db,
                owner_id,
                "business-1",
                [InstagramBusinessAccount("ig-account-1")],
            )
            db.commit()
            self.assertTrue(
                disconnect_instagram_business_account(
                    db,
                    owner_id,
                    "ig-account-1",
                    now=self.now + timedelta(seconds=1),
                )
            )
            db.commit()
            self.assertEqual(connection.connection_status, "disconnected")

            reconnected = self._store(
                db,
                owner_id,
                "business-1",
                [InstagramBusinessAccount("ig-account-1")],
                token="reconnected-token",
                expected_token_version=2,
            )
            db.commit()
            self.assertFalse(
                db.scalar(
                    select(InstagramAccountCredential.is_active).where(
                        InstagramAccountCredential.internal_user_id == owner_id,
                        InstagramAccountCredential.instagram_user_id
                        == "ig-account-1",
                    )
                )
            )
            self.assertIsNone(
                get_instagram_business_connection_token(
                    db,
                    owner_id,
                    "ig-account-1",
                    now=self.now,
                )
            )

            reconnected = self._store(
                db,
                owner_id,
                "business-1",
                [InstagramBusinessAccount("ig-account-1")],
                token="explicitly-reactivated-token",
                expected_token_version=reconnected.token_version,
                explicitly_reactivate_account_ids=("ig-account-1",),
            )
            db.commit()
            self.assertEqual(
                get_instagram_business_connection_token(
                    db,
                    owner_id,
                    "ig-account-1",
                    now=self.now,
                ),
                "explicitly-reactivated-token",
            )

    def test_account_and_whole_connection_disconnect_preserve_post_association(self):
        with self.session_factory() as db:
            owner_id = self._add_users(db)[0]
            connection = self._store(
                db,
                owner_id,
                "business-1",
                [
                    InstagramBusinessAccount("ig-account-1"),
                    InstagramBusinessAccount("ig-account-2"),
                ],
            )
            db.flush()
            db.add(
                Post(
                    owner_user_id=owner_id,
                    instagram_account_id="ig-account-1",
                    platform="instagram",
                    status="pending",
                )
            )
            db.commit()

            self.assertTrue(
                disconnect_instagram_business_account(
                    db,
                    owner_id,
                    "ig-account-1",
                    now=self.now + timedelta(seconds=1),
                )
            )
            db.commit()
            self.assertIsNone(
                get_instagram_business_connection_token(
                    db,
                    owner_id,
                    "ig-account-1",
                    now=self.now,
                )
            )
            self.assertEqual(
                get_instagram_business_connection_token(
                    db,
                    owner_id,
                    "ig-account-2",
                    now=self.now,
                ),
                "system-user-token",
            )
            self.assertEqual(
                db.query(Post)
                .filter_by(
                    owner_user_id=owner_id,
                    instagram_account_id="ig-account-1",
                )
                .count(),
                1,
            )

            self.assertTrue(
                disconnect_instagram_business_connection(
                    db,
                    owner_id,
                    connection.id,
                    now=self.now + timedelta(seconds=2),
                )
            )
            db.commit()
            self.assertIsNone(
                get_instagram_business_connection_token(
                    db,
                    owner_id,
                    "ig-account-2",
                    now=self.now,
                )
            )
            self.assertEqual(
                db.query(Post)
                .filter_by(
                    owner_user_id=owner_id,
                    instagram_account_id="ig-account-1",
                )
                .count(),
                1,
            )

    def test_revoked_connections_and_ambiguous_account_reassignment_fail_closed(self):
        with self.session_factory() as db:
            owner_id = self._add_users(db)[0]
            connection = self._store(
                db,
                owner_id,
                "business-1",
                [InstagramBusinessAccount("ig-shared")],
            )
            db.commit()

            with self.assertRaises(InstagramBusinessConnectionConflict):
                self._store(
                    db,
                    owner_id,
                    "business-2",
                    [InstagramBusinessAccount("ig-shared")],
                )
            db.rollback()
            self.assertEqual(
                db.query(InstagramBusinessConnection)
                .filter_by(internal_user_id=owner_id)
                .count(),
                1,
            )

            self.assertTrue(
                revoke_instagram_business_connection(
                    db,
                    owner_id,
                    connection.id,
                    now=self.now + timedelta(seconds=1),
                )
            )
            db.commit()
            self.assertIsNone(
                get_instagram_business_connection_token(
                    db,
                    owner_id,
                    "ig-shared",
                    now=self.now,
                )
            )

    def test_unified_resolution_never_falls_back_to_legacy_account_token(self):
        with self.session_factory() as db:
            owner_id = self._add_users(db)[0]
            legacy_ciphertext, legacy_key_version = encrypt_instagram_access_token(
                "legacy-direct-token",
                owner_id,
                "ig-account-1",
            )
            legacy = InstagramAccountCredential(
                internal_user_id=owner_id,
                instagram_user_id="ig-account-1",
                encrypted_access_token=legacy_ciphertext,
                encryption_key_version=legacy_key_version,
                is_active=True,
            )
            db.add(legacy)
            db.commit()
            original_legacy_ciphertext = legacy.encrypted_access_token

            connection = self._store(
                db,
                owner_id,
                "business-1",
                [InstagramBusinessAccount("ig-account-1")],
                token="unified-token",
            )
            db.commit()
            db.refresh(legacy)
            self.assertEqual(
                legacy.encrypted_access_token,
                original_legacy_ciphertext,
            )
            self.assertEqual(
                decrypt_instagram_access_token(
                    legacy.encrypted_access_token,
                    owner_id,
                    "ig-account-1",
                    legacy.encryption_key_version,
                ),
                "legacy-direct-token",
            )
            self.assertIsNone(
                get_instagram_account_access_token(
                    db,
                    owner_id,
                    "ig-account-1",
                    now=self.now,
                )
            )
            self.assertEqual(
                get_instagram_business_connection_token(
                    db,
                    owner_id,
                    "ig-account-1",
                    now=self.now,
                ),
                "unified-token",
            )

            self.assertTrue(
                revoke_instagram_business_connection(
                    db,
                    owner_id,
                    connection.id,
                    now=self.now + timedelta(seconds=1),
                )
            )
            db.commit()
            self.assertIsNone(
                get_instagram_business_connection_token(
                    db,
                    owner_id,
                    "ig-account-1",
                    now=self.now,
                )
            )

    def test_database_rejects_cross_owner_account_and_permission_links(self):
        with self.session_factory() as db:
            owner_a, owner_b = self._add_users(db, count=2)
            connection = self._store(
                db,
                owner_a,
                "business-1",
                [InstagramBusinessAccount("ig-owner-a")],
            )
            db.flush()

            with self.assertRaises(IntegrityError):
                with db.begin_nested():
                    db.add(
                        InstagramAccountCredential(
                            internal_user_id=owner_b,
                            business_connection_id=connection.id,
                            instagram_user_id="ig-owner-a",
                            is_active=True,
                        )
                    )
                    db.flush()

            with self.assertRaises(IntegrityError):
                with db.begin_nested():
                    db.add(
                        InstagramBusinessConnectionPermission(
                            business_connection_id=connection.id,
                            internal_user_id=owner_b,
                            permission="instagram_basic",
                            requested_at=self.now,
                            verified_granted_at=self.now,
                        )
                    )
                    db.flush()


if __name__ == "__main__":
    unittest.main()
