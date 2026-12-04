import base64
import ipaddress
import os
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from instagram_business_credentials import (
    InstagramBusinessAccount,
    InstagramBusinessConnectionConcurrencyError,
    InstagramBusinessConnectionConflict,
    disconnect_instagram_business_account,
    get_instagram_business_connection_token,
    store_instagram_business_connection,
)
from tests.test_instagram_account_postgres import (
    _split_sql_statements,
    _validate_instagram_test_database_url,
)
from models import (
    InstagramAccountCredential,
    InstagramBusinessConnection,
    InstagramBusinessConnectionPermission,
)


INSTAGRAM_BUSINESS_TEST_DATABASE_NAME = "instagram_migration011_test"
MIGRATION_010_PATH = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "postgres"
    / "010_add_instagram_account_connections.sql"
)
MIGRATION_011_PATH = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "postgres"
    / "011_add_instagram_business_connections.sql"
)
TEST_ENCRYPTION_KEY = base64.b64encode(bytes(range(32))).decode("ascii")
TEST_PERMISSIONS = (
    "instagram_basic",
    "instagram_content_publish",
)


def _migration_for_schema(path: Path, schema: str) -> list[str]:
    migration = path.read_text(encoding="utf-8")
    migration = migration.replace("public.", schema + ".")
    migration = migration.replace(
        "table_schema = 'public'",
        "table_schema = '{}'".format(schema),
    )
    return _split_sql_statements(migration)


class InstagramBusinessPostgresSafetyTests(unittest.TestCase):
    def test_database_guard_rejects_application_database_and_non_loopback_targets(self):
        rejected_urls = (
            "postgresql+psycopg://user:password@127.0.0.1:5432/Social%20media",
            "postgresql+psycopg://user:password@example.com:5432/"
            "instagram_migration011_test",
            "postgresql://user:password@127.0.0.1:5432/"
            "instagram_migration011_test",
            "postgresql+psycopg://user:password@127.0.0.1:5433/"
            "instagram_migration011_test",
        )
        for database_url in rejected_urls:
            with self.subTest(database_url=database_url):
                with self.assertRaises(RuntimeError):
                    _validate_instagram_test_database_url(
                        database_url,
                        INSTAGRAM_BUSINESS_TEST_DATABASE_NAME,
                    )

    def test_migration_011_sql_splits_and_mentions_required_constraints(self):
        statements = _split_sql_statements(
            MIGRATION_011_PATH.read_text(encoding="utf-8")
        )
        normalized = " ".join(statements).lower()
        self.assertEqual(statements[0].upper(), "BEGIN")
        self.assertEqual(statements[-1].upper(), "COMMIT")
        for required in (
            "instagram_business_connections",
            "instagram_business_connection_permissions",
            "fk_instagram_account_credentials_business_connection_owner",
            "ck_instagram_business_connections_expiry_kind",
            "account_disconnected_at",
        ):
            self.assertIn(required, normalized)


@unittest.skipUnless(
    os.environ.get("RUN_INSTAGRAM_BUSINESS_POSTGRES_TESTS") == "1"
    and os.environ.get("INSTAGRAM_BUSINESS_TEST_DATABASE_URL"),
    "Set the explicit opt-in and isolated Instagram migration 011 database URL.",
)
class InstagramBusinessConnectionPostgresTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        database_url = os.environ["INSTAGRAM_BUSINESS_TEST_DATABASE_URL"]
        _validate_instagram_test_database_url(
            database_url,
            INSTAGRAM_BUSINESS_TEST_DATABASE_NAME,
        )
        parsed_url = make_url(database_url)
        try:
            cls.loopback_host = ipaddress.ip_address(
                parsed_url.host or ""
            ).is_loopback
        except ValueError:
            cls.loopback_host = False
        if not cls.loopback_host:
            raise RuntimeError(
                "The Instagram business test database must use a loopback IP."
            )

        cls.engine = create_engine(database_url)
        cls.schema = "test_instagram011_" + uuid4().hex[:12]
        cls.owner_a = str(uuid4())
        cls.owner_b = str(uuid4())
        cls.legacy_account_id = "legacy-instagram-account"
        cls.legacy_ciphertext = b"legacy-encrypted-token"

        try:
            with cls.engine.begin() as connection:
                connection.exec_driver_sql(
                    'CREATE SCHEMA "{}"'.format(cls.schema)
                )
                connection.exec_driver_sql(
                    """
                    CREATE TABLE {schema}.users (
                        id VARCHAR(36) PRIMARY KEY,
                        created_at TIMESTAMPTZ NOT NULL
                            DEFAULT CURRENT_TIMESTAMP
                    )
                    """.format(schema=cls.schema)
                )
                connection.exec_driver_sql(
                    """
                    CREATE TABLE {schema}.backend_sessions (
                        session_id_hash VARCHAR(64) PRIMARY KEY,
                        user_id VARCHAR(255) NOT NULL,
                        internal_user_id VARCHAR(36) NULL
                            REFERENCES {schema}.users (id) ON DELETE RESTRICT,
                        expires_at TIMESTAMPTZ NOT NULL,
                        revoked_at TIMESTAMPTZ NULL,
                        CONSTRAINT uq_backend_sessions_session_owner
                            UNIQUE (session_id_hash, internal_user_id)
                    )
                    """.format(schema=cls.schema)
                )
                connection.exec_driver_sql(
                    """
                    CREATE TABLE {schema}.posts (
                        id SERIAL PRIMARY KEY,
                        owner_user_id VARCHAR(36) NULL
                            REFERENCES {schema}.users (id) ON DELETE RESTRICT
                    )
                    """.format(schema=cls.schema)
                )

                for statement in _migration_for_schema(
                    MIGRATION_010_PATH,
                    cls.schema,
                ):
                    if statement.strip().upper() not in {"BEGIN", "COMMIT"}:
                        connection.exec_driver_sql(statement)

                connection.execute(
                    text(
                        "INSERT INTO {}.users (id) VALUES (:id), (:other_id)".format(
                            cls.schema
                        )
                    ),
                    {"id": cls.owner_a, "other_id": cls.owner_b},
                )
                connection.execute(
                    text(
                        """
                        INSERT INTO {schema}.instagram_account_credentials
                            (id, internal_user_id, instagram_user_id,
                             encrypted_access_token, encryption_key_version)
                        VALUES
                            (:id, :owner_id, :account_id, :ciphertext, 1)
                        """.format(schema=cls.schema)
                    ),
                    {
                        "id": str(uuid4()),
                        "owner_id": cls.owner_a,
                        "account_id": cls.legacy_account_id,
                        "ciphertext": cls.legacy_ciphertext,
                    },
                )
                connection.execute(
                    text(
                        """
                        INSERT INTO {schema}.posts
                            (owner_user_id, instagram_account_id)
                        VALUES (:owner_id, :account_id)
                        """.format(schema=cls.schema)
                    ),
                    {
                        "owner_id": cls.owner_a,
                        "account_id": cls.legacy_account_id,
                    },
                )

                for statement in _migration_for_schema(
                    MIGRATION_011_PATH,
                    cls.schema,
                ):
                    if statement.strip().upper() not in {"BEGIN", "COMMIT"}:
                        connection.exec_driver_sql(statement)

                tables = set(inspect(connection).get_table_names(schema=cls.schema))
                expected_tables = {
                    "instagram_account_credentials",
                    "instagram_oauth_connection_states",
                    "instagram_business_connections",
                    "instagram_business_connection_permissions",
                }
                if not expected_tables.issubset(tables):
                    raise RuntimeError(
                        "Migrations 010 and 011 did not create all expected tables."
                    )

                cls.orm_engine = create_engine(database_url)
                cls.orm_session_factory = sessionmaker(
                    bind=cls.orm_engine,
                    expire_on_commit=False,
                )
        except Exception:
            if getattr(cls, "orm_engine", None) is not None:
                cls.orm_engine.dispose()
            with cls.engine.begin() as connection:
                connection.exec_driver_sql(
                    'DROP SCHEMA IF EXISTS "{}" CASCADE'.format(cls.schema)
                )
            cls.engine.dispose()
            raise

    @classmethod
    def tearDownClass(cls):
        if getattr(cls, "engine", None) is not None:
            if getattr(cls, "orm_engine", None) is not None:
                cls.orm_engine.dispose()
            with cls.engine.begin() as connection:
                connection.exec_driver_sql(
                    'DROP SCHEMA IF EXISTS "{}" CASCADE'.format(cls.schema)
                )
            if cls.schema in inspect(cls.engine).get_schema_names():
                raise RuntimeError(
                    "Instagram business PostgreSQL test schema cleanup failed."
                )
            cls.engine.dispose()

    def setUp(self):
        self.connection = self.engine.connect()
        self.transaction = self.connection.begin()

    def tearDown(self):
        if self.transaction.is_active:
            self.transaction.rollback()
        self.connection.close()

    def _table(self, table_name: str) -> str:
        return "{}.{}".format(self.schema, table_name)

    def _new_orm_session(self):
        db = self.orm_session_factory()
        db.execute(
            text('SET search_path TO "{}"'.format(self.schema))
        )
        current_schema = db.scalar(text("SELECT current_schema()"))
        if current_schema != self.schema:
            db.rollback()
            db.close()
            raise RuntimeError(
                "Instagram ORM test session did not select its temporary schema."
            )
        return db

    def _store_business_connection(
        self,
        db,
        business_id: str,
        accounts: list[InstagramBusinessAccount],
        token: str,
        expected_token_version: int | None = None,
    ):
        return store_instagram_business_connection(
            db,
            self.owner_a,
            client_business_id=business_id,
            config_id="1093507137047407",
            access_token=token,
            accounts=accounts,
            requested_permissions=TEST_PERMISSIONS,
            verified_granted_permissions=TEST_PERMISSIONS,
            token_expiry_kind="never",
            expected_token_version=expected_token_version,
        )

    def _insert_connection(
        self,
        owner_id: str,
        business_id: str,
        config_id: str,
        *,
        token: bytes = b"encrypted-system-user-token",
        expiry_kind: str = "never",
        expires_at=None,
        status: str = "active",
        connection_id: str | None = None,
    ) -> str:
        connection_id = connection_id or str(uuid4())
        self.connection.execute(
            text(
                """
                INSERT INTO {table}
                    (id, internal_user_id, client_business_id, config_id,
                     encrypted_system_user_token, encryption_key_version,
                     token_expiry_kind, token_expires_at, token_version,
                     connection_status)
                VALUES (:id, :owner_id, :business_id, :config_id,
                        :token, 1, :expiry_kind, :expires_at, 1, :status)
                """.format(table=self._table("instagram_business_connections"))
            ),
            {
                "id": connection_id,
                "owner_id": owner_id,
                "business_id": business_id,
                "config_id": config_id,
                "token": token,
                "expiry_kind": expiry_kind,
                "expires_at": expires_at,
                "status": status,
            },
        )
        return connection_id

    def test_migration_preserves_existing_credentials_and_post_associations(self):
        legacy = self.connection.execute(
            text(
                """
                SELECT encrypted_access_token, is_active, business_connection_id
                FROM {table}
                WHERE internal_user_id = :owner_id
                  AND instagram_user_id = :account_id
                """.format(table=self._table("instagram_account_credentials"))
            ),
            {
                "owner_id": self.owner_a,
                "account_id": self.legacy_account_id,
            },
        ).one()
        self.assertEqual(bytes(legacy.encrypted_access_token), self.legacy_ciphertext)
        self.assertTrue(legacy.is_active)
        self.assertIsNone(legacy.business_connection_id)

        post_count = self.connection.execute(
            text(
                """
                SELECT count(*) FROM {table}
                WHERE owner_user_id = :owner_id
                  AND instagram_account_id = :account_id
                """.format(table=self._table("posts"))
            ),
            {
                "owner_id": self.owner_a,
                "account_id": self.legacy_account_id,
            },
        ).scalar_one()
        self.assertEqual(post_count, 1)

    def test_migration_ddl_supports_shared_tokens_permissions_and_expiry(self):
        connection_id = self._insert_connection(
            self.owner_a,
            "business-a",
            "config-a",
        )
        now = datetime.now(timezone.utc)
        self.connection.execute(
            text(
                """
                INSERT INTO {table}
                    (id, internal_user_id, business_connection_id,
                     instagram_user_id, is_active)
                VALUES
                    (:id_one, :owner_id, :connection_id, 'ig-a-1', TRUE),
                    (:id_two, :owner_id, :connection_id, 'ig-a-2', TRUE)
                """.format(table=self._table("instagram_account_credentials"))
            ),
            {
                "id_one": str(uuid4()),
                "id_two": str(uuid4()),
                "owner_id": self.owner_a,
                "connection_id": connection_id,
            },
        )
        self.connection.execute(
            text(
                """
                INSERT INTO {table}
                    (business_connection_id, internal_user_id, permission,
                     requested_at, verified_granted_at)
                VALUES
                    (:connection_id, :owner_id, 'instagram_basic', :now, :now),
                    (:connection_id, :owner_id, 'instagram_content_publish', :now, NULL)
                """.format(
                    table=self._table(
                        "instagram_business_connection_permissions"
                    )
                )
            ),
            {
                "connection_id": connection_id,
                "owner_id": self.owner_a,
                "now": now,
            },
        )
        self._insert_connection(
            self.owner_a,
            "business-b",
            "config-a",
        )
        self._insert_connection(
            self.owner_b,
            "business-a",
            "config-a",
        )
        finite_expiry = now + timedelta(days=2)
        self._insert_connection(
            self.owner_a,
            "business-finite",
            "config-a",
            expiry_kind="finite",
            expires_at=finite_expiry,
        )

        shared_token_rows = self.connection.execute(
            text(
                """
                SELECT count(*) FROM {table}
                WHERE business_connection_id = :connection_id
                  AND encrypted_access_token IS NULL
                """.format(table=self._table("instagram_account_credentials"))
            ),
            {"connection_id": connection_id},
        ).scalar_one()
        self.assertEqual(shared_token_rows, 2)

        expiry_kind = self.connection.execute(
            text(
                """
                SELECT token_expiry_kind, token_expires_at
                FROM {table} WHERE id = :connection_id
                """.format(table=self._table("instagram_business_connections"))
            ),
            {"connection_id": connection_id},
        ).one()
        self.assertEqual(expiry_kind.token_expiry_kind, "never")
        self.assertIsNone(expiry_kind.token_expires_at)

    def test_migration_ddl_rejects_cross_owner_and_ambiguous_links(self):
        connection_id = self._insert_connection(
            self.owner_a,
            "business-a",
            "config-a",
        )

        with self.assertRaises(IntegrityError):
            with self.connection.begin_nested():
                self.connection.execute(
                    text(
                        """
                        INSERT INTO {table}
                            (id, internal_user_id, business_connection_id,
                             instagram_user_id, is_active)
                        VALUES (:id, :other_owner, :connection_id,
                                'ig-cross-owner', TRUE)
                        """.format(
                            table=self._table("instagram_account_credentials")
                        )
                    ),
                    {
                        "id": str(uuid4()),
                        "other_owner": self.owner_b,
                        "connection_id": connection_id,
                    },
                )

        self.connection.execute(
            text(
                """
                INSERT INTO {table}
                    (id, internal_user_id, business_connection_id, instagram_user_id,
                     is_active)
                VALUES (:id, :owner_id, :connection_id, 'ig-single-connection', TRUE)
                """.format(table=self._table("instagram_account_credentials"))
            ),
            {
                "id": str(uuid4()),
                "owner_id": self.owner_a,
                "connection_id": connection_id,
            },
        )
        other_connection = self._insert_connection(
            self.owner_a,
            "business-b",
            "config-a",
        )
        with self.assertRaises(IntegrityError):
            with self.connection.begin_nested():
                self.connection.execute(
                    text(
                        """
                        INSERT INTO {table}
                            (id, internal_user_id, business_connection_id,
                             instagram_user_id, is_active)
                        VALUES (:id, :owner_id, :connection_id,
                                'ig-single-connection', TRUE)
                        """.format(
                            table=self._table("instagram_account_credentials")
                        )
                    ),
                    {
                        "id": str(uuid4()),
                        "owner_id": self.owner_a,
                        "connection_id": other_connection,
                    },
                )

        with self.assertRaises(IntegrityError):
            with self.connection.begin_nested():
                self.connection.execute(
                    text(
                        """
                        INSERT INTO {table}
                            (business_connection_id, internal_user_id, permission,
                             requested_at, verified_granted_at)
                        VALUES (:connection_id, :other_owner,
                                'instagram_basic', CURRENT_TIMESTAMP,
                                CURRENT_TIMESTAMP)
                        """.format(
                            table=self._table(
                                "instagram_business_connection_permissions"
                            )
                        )
                    ),
                    {
                        "connection_id": connection_id,
                        "other_owner": self.owner_b,
                    },
                )

    def test_migration_ddl_enforces_expiry_status_and_preserves_posts_on_disconnect(self):
        connection_id = self._insert_connection(
            self.owner_a,
            "business-a",
            "config-a",
        )
        with self.assertRaises(IntegrityError):
            with self.connection.begin_nested():
                self._insert_connection(
                    self.owner_a,
                    "invalid-active",
                    "config-a",
                    token=None,
                )

        with self.assertRaises(IntegrityError):
            with self.connection.begin_nested():
                self._insert_connection(
                    self.owner_a,
                    "invalid-expiry",
                    "config-a",
                    expiry_kind="finite",
                    expires_at=None,
                )

        self.connection.execute(
            text(
                """
                UPDATE {table}
                SET encrypted_system_user_token = NULL,
                    connection_status = 'disconnected',
                    token_version = token_version + 1
                WHERE id = :connection_id
                """.format(table=self._table("instagram_business_connections"))
            ),
            {"connection_id": connection_id},
        )
        self.assertEqual(
            self.connection.execute(
                text(
                    """
                    SELECT count(*) FROM {table}
                    WHERE owner_user_id = :owner_id
                      AND instagram_account_id = :account_id
                    """.format(table=self._table("posts"))
                ),
                {
                    "owner_id": self.owner_a,
                    "account_id": self.legacy_account_id,
                },
            ).scalar_one(),
            1,
        )

    def test_service_atomically_persists_encrypted_shared_token_accounts_and_permissions(self):
        accounts = [
            InstagramBusinessAccount("700000000000001", "business_one"),
            InstagramBusinessAccount("700000000000002", "business_two"),
        ]
        token = "postgres-test-system-user-token"
        with patch.dict(
            os.environ,
            {"INSTAGRAM_ACCOUNT_TOKEN_ENCRYPTION_KEY": TEST_ENCRYPTION_KEY},
            clear=False,
        ):
            with self._new_orm_session() as db:
                connection = self._store_business_connection(
                    db,
                    "700000000000100",
                    accounts,
                    token,
                )
                db.commit()
                connection_id = connection.id

            with self._new_orm_session() as db:
                connection = db.get(InstagramBusinessConnection, connection_id)
                self.assertIsNotNone(connection)
                self.assertIsNotNone(connection.encrypted_system_user_token)
                self.assertNotIn(
                    token.encode("utf-8"),
                    connection.encrypted_system_user_token,
                )
                self.assertEqual(connection.token_version, 1)

                stored_accounts = db.scalars(
                    select(InstagramAccountCredential).where(
                        InstagramAccountCredential.internal_user_id
                        == self.owner_a,
                        InstagramAccountCredential.business_connection_id
                        == connection_id,
                    )
                ).all()
                self.assertEqual(
                    {
                        account.instagram_user_id
                        for account in stored_accounts
                    },
                    {account.instagram_user_id for account in accounts},
                )
                self.assertTrue(
                    all(account.is_active for account in stored_accounts)
                )
                self.assertTrue(
                    all(
                        account.encrypted_access_token is None
                        for account in stored_accounts
                    )
                )

                permissions = db.scalars(
                    select(InstagramBusinessConnectionPermission).where(
                        InstagramBusinessConnectionPermission.internal_user_id
                        == self.owner_a,
                        InstagramBusinessConnectionPermission.business_connection_id
                        == connection_id,
                    )
                ).all()
                self.assertEqual(
                    {permission.permission for permission in permissions},
                    set(TEST_PERMISSIONS),
                )
                self.assertTrue(
                    all(
                        permission.verified_granted_at is not None
                        for permission in permissions
                    )
                )
                for account in accounts:
                    self.assertEqual(
                        get_instagram_business_connection_token(
                            db,
                            self.owner_a,
                            account.instagram_user_id,
                        ),
                        token,
                    )
                self.assertIsNone(
                    get_instagram_business_connection_token(
                        db,
                        self.owner_b,
                        accounts[0].instagram_user_id,
                    )
                )

    def test_service_rolls_back_partial_account_reassignment(self):
        existing_account = InstagramBusinessAccount(
            "700000000000011",
            "existing_account",
        )
        with patch.dict(
            os.environ,
            {"INSTAGRAM_ACCOUNT_TOKEN_ENCRYPTION_KEY": TEST_ENCRYPTION_KEY},
            clear=False,
        ):
            with self._new_orm_session() as db:
                self._store_business_connection(
                    db,
                    "700000000000110",
                    [existing_account],
                    "existing-system-token",
                )
                db.commit()

            with self._new_orm_session() as db:
                with self.assertRaises(InstagramBusinessConnectionConflict):
                    self._store_business_connection(
                        db,
                        "700000000000120",
                        [
                            InstagramBusinessAccount(
                                "700000000000012",
                                "new_account",
                            ),
                            existing_account,
                        ],
                        "must-rollback-token",
                    )
                db.rollback()

            with self._new_orm_session() as db:
                self.assertIsNone(
                    db.scalar(
                        select(InstagramBusinessConnection.id).where(
                            InstagramBusinessConnection.internal_user_id
                            == self.owner_a,
                            InstagramBusinessConnection.client_business_id
                            == "700000000000120",
                        )
                    )
                )
                self.assertIsNone(
                    db.scalar(
                        select(InstagramAccountCredential.id).where(
                            InstagramAccountCredential.internal_user_id
                            == self.owner_a,
                            InstagramAccountCredential.instagram_user_id
                            == "700000000000012",
                        )
                    )
                )
                self.assertEqual(
                    get_instagram_business_connection_token(
                        db,
                        self.owner_a,
                        existing_account.instagram_user_id,
                    ),
                    "existing-system-token",
                )

    def test_service_concurrent_reconnects_are_fenced_by_token_version(self):
        account = InstagramBusinessAccount(
            "700000000000021",
            "concurrent_account",
        )
        with patch.dict(
            os.environ,
            {"INSTAGRAM_ACCOUNT_TOKEN_ENCRYPTION_KEY": TEST_ENCRYPTION_KEY},
            clear=False,
        ):
            with self._new_orm_session() as db:
                self._store_business_connection(
                    db,
                    "700000000000210",
                    [account],
                    "initial-system-token",
                )
                db.commit()

            barrier = threading.Barrier(2)

            def reconnect(token: str) -> str:
                with self._new_orm_session() as db:
                    barrier.wait(timeout=15)
                    try:
                        self._store_business_connection(
                            db,
                            "700000000000210",
                            [account],
                            token,
                            expected_token_version=1,
                        )
                        db.commit()
                        return "rotated"
                    except InstagramBusinessConnectionConcurrencyError:
                        db.rollback()
                        return "fenced"

            with ThreadPoolExecutor(max_workers=2) as executor:
                results = list(
                    executor.map(
                        reconnect,
                        ("concurrent-token-a", "concurrent-token-b"),
                    )
                )
            self.assertCountEqual(results, ["rotated", "fenced"])

            with self._new_orm_session() as db:
                connection = db.scalar(
                    select(InstagramBusinessConnection).where(
                        InstagramBusinessConnection.internal_user_id
                        == self.owner_a,
                        InstagramBusinessConnection.client_business_id
                        == "700000000000210",
                    )
                )
                self.assertEqual(connection.token_version, 2)
                self.assertIn(
                    get_instagram_business_connection_token(
                        db,
                        self.owner_a,
                        account.instagram_user_id,
                    ),
                    ("concurrent-token-a", "concurrent-token-b"),
                )

    def test_service_account_disconnect_is_owner_scoped_and_preserves_post_link(self):
        account = InstagramBusinessAccount(
            "700000000000031",
            "disconnect_account",
        )
        with patch.dict(
            os.environ,
            {"INSTAGRAM_ACCOUNT_TOKEN_ENCRYPTION_KEY": TEST_ENCRYPTION_KEY},
            clear=False,
        ):
            with self._new_orm_session() as db:
                connection = self._store_business_connection(
                    db,
                    "700000000000310",
                    [account],
                    "disconnect-system-token",
                )
                db.commit()
                connection_id = connection.id

            self.connection.execute(
                text(
                    """
                    INSERT INTO {table}
                        (owner_user_id, instagram_account_id)
                    VALUES (:owner_id, :account_id)
                    """.format(table=self._table("posts"))
                ),
                {
                    "owner_id": self.owner_a,
                    "account_id": account.instagram_user_id,
                },
            )
            self.transaction.commit()

            with self._new_orm_session() as db:
                self.assertFalse(
                    disconnect_instagram_business_account(
                        db,
                        self.owner_b,
                        account.instagram_user_id,
                    )
                )
                self.assertTrue(
                    disconnect_instagram_business_account(
                        db,
                        self.owner_a,
                        account.instagram_user_id,
                    )
                )
                db.commit()

            with self._new_orm_session() as db:
                credential = db.scalar(
                    select(InstagramAccountCredential).where(
                        InstagramAccountCredential.internal_user_id
                        == self.owner_a,
                        InstagramAccountCredential.instagram_user_id
                        == account.instagram_user_id,
                    )
                )
                connection = db.get(
                    InstagramBusinessConnection,
                    connection_id,
                )
                self.assertFalse(credential.is_active)
                self.assertIsNone(credential.encrypted_access_token)
                self.assertEqual(connection.connection_status, "disconnected")
                self.assertIsNone(connection.encrypted_system_user_token)
                self.assertIsNone(
                    get_instagram_business_connection_token(
                        db,
                        self.owner_a,
                        account.instagram_user_id,
                    )
                )

            self.assertEqual(
                self.connection.execute(
                    text(
                        """
                        SELECT count(*) FROM {table}
                        WHERE owner_user_id = :owner_id
                          AND instagram_account_id = :account_id
                        """.format(table=self._table("posts"))
                    ),
                    {
                        "owner_id": self.owner_a,
                        "account_id": account.instagram_user_id,
                    },
                ).scalar_one(),
                1,
            )


if __name__ == "__main__":
    unittest.main()
