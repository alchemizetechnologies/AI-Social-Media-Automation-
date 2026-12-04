import ipaddress
import os
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError


INSTAGRAM_ACCOUNT_TEST_DATABASE_NAME = "instagram_migration011_test"
MIGRATION_PATH = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "postgres"
    / "010_add_instagram_account_connections.sql"
)


def _validate_instagram_test_database_url(
    database_url: str,
    expected_database_name: str = INSTAGRAM_ACCOUNT_TEST_DATABASE_NAME,
):
    parsed_url = make_url(database_url)
    if parsed_url.drivername != "postgresql+psycopg":
        raise RuntimeError(
            "The Instagram account tests require the postgresql+psycopg driver."
        )
    if parsed_url.database != expected_database_name:
        raise RuntimeError(
            "The Instagram PostgreSQL tests require the exact isolated database name."
        )
    if parsed_url.port != 5432:
        raise RuntimeError(
            "The Instagram account test database must use port 5432."
        )
    try:
        loopback_host = ipaddress.ip_address(parsed_url.host or "").is_loopback
    except ValueError:
        loopback_host = False
    if not loopback_host:
        raise RuntimeError(
            "The Instagram account test database must use a loopback IP address."
        )
    return parsed_url


def _split_sql_statements(script: str) -> list[str]:
    statements = []
    current = []
    in_single_quote = False
    in_double_quote = False
    in_dollar_quote = False
    index = 0

    while index < len(script):
        if (
            not in_single_quote
            and not in_double_quote
            and script.startswith("$$", index)
        ):
            in_dollar_quote = not in_dollar_quote
            current.append("$$")
            index += 2
            continue

        character = script[index]
        if not in_dollar_quote:
            if character == "'" and not in_double_quote:
                if (
                    in_single_quote
                    and index + 1 < len(script)
                    and script[index + 1] == "'"
                ):
                    current.append("''")
                    index += 2
                    continue
                in_single_quote = not in_single_quote
            elif character == '"' and not in_single_quote:
                in_double_quote = not in_double_quote
            elif (
                character == ";"
                and not in_single_quote
                and not in_double_quote
            ):
                statement = "".join(current).strip()
                if statement:
                    statements.append(statement)
                current = []
                index += 1
                continue

        current.append(character)
        index += 1

    trailing_statement = "".join(current).strip()
    if trailing_statement:
        statements.append(trailing_statement)
    if in_single_quote or in_double_quote or in_dollar_quote:
        raise ValueError("Migration SQL contains an unterminated quoted value.")
    return statements


class InstagramAccountPostgresSafetyTests(unittest.TestCase):
    def test_database_guard_rejects_application_database_and_non_loopback_targets(self):
        rejected_urls = (
            "postgresql+psycopg://user:password@127.0.0.1:5432/Social%20media",
            "postgresql+psycopg://user:password@127.0.0.1:5432/"
            "instagram_migration010_test",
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
                    _validate_instagram_test_database_url(database_url)

    def test_migration_splitter_keeps_dollar_quoted_blocks_atomic(self):
        statements = _split_sql_statements(
            "BEGIN; DO $$ BEGIN PERFORM 1; PERFORM 2; END $$; COMMIT;"
        )
        self.assertEqual(
            statements,
            [
                "BEGIN",
                "DO $$ BEGIN PERFORM 1; PERFORM 2; END $$",
                "COMMIT",
            ],
        )

    def test_migration_splitter_parses_the_complete_migration_file(self):
        statements = _split_sql_statements(
            MIGRATION_PATH.read_text(encoding="utf-8")
        )
        self.assertEqual(statements[0].upper(), "BEGIN")
        self.assertEqual(statements[-1].upper(), "COMMIT")
        self.assertEqual(
            sum(statement.startswith("DO $$") for statement in statements),
            2,
        )
        self.assertTrue(
            any(
                "CREATE TABLE IF NOT EXISTS public.instagram_account_credentials"
                in statement
                for statement in statements
            )
        )


@unittest.skipUnless(
    os.environ.get("RUN_INSTAGRAM_ACCOUNT_POSTGRES_TESTS") == "1"
    and os.environ.get("INSTAGRAM_ACCOUNT_TEST_DATABASE_URL"),
    "Set the explicit PostgreSQL test opt-in and isolated database URL.",
)
class InstagramAccountPostgresTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        database_url = os.environ["INSTAGRAM_ACCOUNT_TEST_DATABASE_URL"]
        _validate_instagram_test_database_url(database_url)
        cls.engine = create_engine(database_url)
        cls.schema = "test_instagram010_" + uuid4().hex[:12]

        with cls.engine.begin() as connection:
            connection.exec_driver_sql(
                'CREATE SCHEMA "{}"'.format(cls.schema)
            )
            connection.exec_driver_sql(
                """
                CREATE TABLE {schema}.users (
                    id VARCHAR(36) PRIMARY KEY,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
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

            migration = MIGRATION_PATH.read_text(encoding="utf-8")
            migration = migration.replace("public.", cls.schema + ".")
            migration = migration.replace(
                "table_schema = 'public'",
                "table_schema = '{}'".format(cls.schema),
            )
            for statement in _split_sql_statements(migration):
                if statement.strip().upper() in {"BEGIN", "COMMIT"}:
                    continue
                connection.exec_driver_sql(statement)

            created_tables = set(
                inspect(connection).get_table_names(schema=cls.schema)
            )
            expected_tables = {
                "users",
                "backend_sessions",
                "posts",
                "instagram_account_credentials",
                "instagram_oauth_connection_states",
            }
            missing_tables = expected_tables - created_tables
            if missing_tables:
                raise RuntimeError(
                    "Migration 010 did not create expected isolated-schema tables: "
                    + ", ".join(sorted(missing_tables))
                )
            target_column = connection.execute(
                text(
                    """
                    SELECT is_nullable
                    FROM information_schema.columns
                    WHERE table_schema = :schema
                      AND table_name = 'posts'
                      AND column_name = 'instagram_account_id'
                    """
                ),
                {"schema": cls.schema},
            ).scalar_one_or_none()
            if target_column != "YES":
                raise RuntimeError(
                    "Migration 010 did not create a nullable Instagram post target."
                )

        cls.connection = cls.engine.connect()
        cls.connection.commit()

    @classmethod
    def tearDownClass(cls):
        if getattr(cls, "connection", None) is not None:
            cls.connection.close()
        if getattr(cls, "engine", None) is not None:
            with cls.engine.begin() as connection:
                connection.exec_driver_sql(
                    'DROP SCHEMA "{}" CASCADE'.format(cls.schema)
                )
            if cls.schema in inspect(cls.engine).get_schema_names():
                raise RuntimeError("Instagram PostgreSQL test schema cleanup failed.")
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

    def _add_user(self, owner_id: str) -> None:
        self.connection.execute(
            text("INSERT INTO {} (id) VALUES (:id)".format(self._table("users"))),
            {"id": owner_id},
        )

    def _add_credential(self, owner_id: str, instagram_user_id: str) -> None:
        self.connection.execute(
            text(
                """
                INSERT INTO {table}
                    (id, internal_user_id, instagram_user_id,
                     encrypted_access_token, encryption_key_version)
                VALUES (:id, :owner_id, :instagram_user_id, :ciphertext, 1)
                """.format(table=self._table("instagram_account_credentials"))
            ),
            {
                "id": str(uuid4()),
                "owner_id": owner_id,
                "instagram_user_id": instagram_user_id,
                "ciphertext": b"isolated-test-ciphertext",
            },
        )

    def test_migration_ddl_enforces_ownership_multiple_accounts_and_legacy_posts(self):
        owner_a, owner_b = str(uuid4()), str(uuid4())
        self._add_user(owner_a)
        self._add_user(owner_b)
        self._add_credential(owner_a, "ig-owner-a-1")
        self._add_credential(owner_a, "ig-owner-a-2")
        self._add_credential(owner_b, "ig-owner-b-1")

        account_count = self.connection.execute(
            text(
                "SELECT count(*) FROM {} WHERE internal_user_id = :owner_id".format(
                    self._table("instagram_account_credentials")
                )
            ),
            {"owner_id": owner_a},
        ).scalar_one()
        self.assertEqual(account_count, 2)

        with self.assertRaises(IntegrityError):
            with self.connection.begin_nested():
                self._add_credential(owner_a, "ig-owner-a-1")

        self.connection.execute(
            text(
                "INSERT INTO {} (owner_user_id, instagram_account_id) "
                "VALUES (:owner_id, :account_id)".format(self._table("posts"))
            ),
            {"owner_id": owner_a, "account_id": "ig-owner-a-1"},
        )
        self.connection.execute(
            text(
                "INSERT INTO {} (owner_user_id) VALUES (NULL)".format(
                    self._table("posts")
                )
            )
        )

        with self.assertRaises(IntegrityError):
            with self.connection.begin_nested():
                self.connection.execute(
                    text(
                        "INSERT INTO {} (owner_user_id, instagram_account_id) "
                        "VALUES (:owner_id, :account_id)".format(
                            self._table("posts")
                        )
                    ),
                    {"owner_id": owner_b, "account_id": "ig-owner-a-1"},
                )

        with self.assertRaises(IntegrityError):
            with self.connection.begin_nested():
                self.connection.execute(
                    text(
                        "INSERT INTO {} (instagram_account_id) "
                        "VALUES (:account_id)".format(self._table("posts"))
                    ),
                    {"account_id": "ig-owner-a-1"},
                )

        self.assertEqual(
            self.connection.execute(
                text(
                    "SELECT count(*) FROM {} "
                    "WHERE instagram_account_id IS NULL".format(
                        self._table("posts")
                    )
                )
            ).scalar_one(),
            1,
        )

    def test_migration_ddl_enforces_disconnect_and_oauth_state_constraints(self):
        owner_a, owner_b = str(uuid4()), str(uuid4())
        self._add_user(owner_a)
        self._add_user(owner_b)
        self._add_credential(owner_a, "ig-disconnect")
        self.connection.execute(
            text(
                "INSERT INTO {} (owner_user_id, instagram_account_id) "
                "VALUES (:owner_id, :account_id)".format(self._table("posts"))
            ),
            {"owner_id": owner_a, "account_id": "ig-disconnect"},
        )

        with self.assertRaises(IntegrityError):
            with self.connection.begin_nested():
                self.connection.execute(
                    text(
                        "UPDATE {} SET is_active = FALSE "
                        "WHERE internal_user_id = :owner_id".format(
                            self._table("instagram_account_credentials")
                        )
                    ),
                    {"owner_id": owner_a},
                )

        self.connection.execute(
            text(
                "UPDATE {} SET is_active = FALSE, encrypted_access_token = NULL, "
                "token_expires_at = NULL WHERE internal_user_id = :owner_id".format(
                    self._table("instagram_account_credentials")
                )
            ),
            {"owner_id": owner_a},
        )
        with self.assertRaises(IntegrityError):
            with self.connection.begin_nested():
                self.connection.execute(
                    text(
                        "DELETE FROM {} WHERE internal_user_id = :owner_id".format(
                            self._table("instagram_account_credentials")
                        )
                    ),
                    {"owner_id": owner_a},
                )

        session_a, session_b = str(uuid4()), str(uuid4())
        now = datetime.now(timezone.utc)
        self.connection.execute(
            text(
                """
                INSERT INTO {table}
                    (session_id_hash, user_id, internal_user_id, expires_at)
                VALUES (:session_hash, 'test-user', :owner_id, :expires_at)
                """.format(table=self._table("backend_sessions"))
            ),
            {
                "session_hash": session_a,
                "owner_id": owner_a,
                "expires_at": now + timedelta(hours=1),
            },
        )
        self.connection.execute(
            text(
                """
                INSERT INTO {table}
                    (session_id_hash, user_id, internal_user_id, expires_at)
                VALUES (:session_hash, 'test-user', :owner_id, :expires_at)
                """.format(table=self._table("backend_sessions"))
            ),
            {
                "session_hash": session_b,
                "owner_id": owner_b,
                "expires_at": now + timedelta(hours=1),
            },
        )

        states_table = self._table("instagram_oauth_connection_states")
        valid_state = "a" * 64
        self.connection.execute(
            text(
                """
                INSERT INTO {table}
                    (state_hash, internal_user_id, session_id_hash,
                     created_at, expires_at)
                VALUES (:state_hash, :owner_id, :session_hash, :created_at, :expires_at)
                """.format(table=states_table)
            ),
            {
                "state_hash": valid_state,
                "owner_id": owner_a,
                "session_hash": session_a,
                "created_at": now,
                "expires_at": now + timedelta(minutes=10),
            },
        )

        invalid_state_values = (
            {
                "state_hash": "short",
                "owner_id": owner_a,
                "session_hash": session_a,
                "created_at": now,
                "expires_at": now + timedelta(minutes=10),
            },
            {
                "state_hash": "b" * 64,
                "owner_id": owner_a,
                "session_hash": session_a,
                "created_at": now,
                "expires_at": now,
            },
            {
                "state_hash": "c" * 64,
                "owner_id": owner_b,
                "session_hash": session_a,
                "created_at": now,
                "expires_at": now + timedelta(minutes=10),
            },
        )
        for values in invalid_state_values:
            with self.subTest(state_hash=values["state_hash"][:8]):
                with self.assertRaises(IntegrityError):
                    with self.connection.begin_nested():
                        self.connection.execute(
                            text(
                                """
                                INSERT INTO {table}
                                    (state_hash, internal_user_id, session_id_hash,
                                     created_at, expires_at)
                                VALUES (:state_hash, :owner_id, :session_hash,
                                        :created_at, :expires_at)
                                """.format(table=states_table)
                            ),
                            {
                                "state_hash": values["state_hash"],
                                "owner_id": values["owner_id"],
                                "session_hash": values["session_hash"],
                                "created_at": values["created_at"],
                                "expires_at": values["expires_at"],
                            },
                        )


if __name__ == "__main__":
    unittest.main()
