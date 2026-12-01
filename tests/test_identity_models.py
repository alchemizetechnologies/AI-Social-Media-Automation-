import re
import unittest
from pathlib import Path
from uuid import UUID

from sqlalchemy import (
    DateTime,
    String,
    UniqueConstraint,
    create_engine,
    delete,
    event,
    insert,
    select,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.schema import CreateTable

from database import Base
from models import BackendSessionRecord, Post, User, UserIdentity


MIGRATION_PATH = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "postgres"
    / "005_add_internal_identity_foundation.sql"
)


def _normalized_sql(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip().upper()


def _migration_sql() -> str:
    return _normalized_sql(MIGRATION_PATH.read_text(encoding="utf-8"))


class InternalIdentityModelTests(unittest.TestCase):
    def test_primary_keys_use_application_generated_uuid4_strings(self):
        migration = _migration_sql()
        for model in (User, UserIdentity):
            with self.subTest(model=model.__name__):
                column = model.__table__.c.id
                self.assertTrue(column.primary_key)
                self.assertFalse(column.nullable)
                self.assertIsInstance(column.type, String)
                self.assertEqual(column.type.length, 36)
                self.assertIsNotNone(column.default)
                self.assertTrue(callable(column.default.arg))
                self.assertIsNone(column.server_default)
                self.assertEqual(UUID(column.default.arg(None)).version, 4)
                self.assertIn("ID VARCHAR(36) PRIMARY KEY", migration)

        self.assertNotRegex(
            migration,
            r"ID VARCHAR\(36\) PRIMARY KEY DEFAULT",
        )

    def test_created_at_uses_current_timestamp_server_default(self):
        migration = _migration_sql()
        for model in (User, UserIdentity):
            with self.subTest(model=model.__name__):
                column = model.__table__.c.created_at
                self.assertIsInstance(column.type, DateTime)
                self.assertTrue(column.type.timezone)
                self.assertFalse(column.nullable)
                self.assertIsNotNone(column.default)
                self.assertIsNotNone(column.server_default)
                self.assertEqual(
                    str(column.server_default.arg.compile(dialect=postgresql.dialect()))
                    .upper(),
                    "CURRENT_TIMESTAMP",
                )
                sqlite_ddl = str(
                    CreateTable(model.__table__).compile(dialect=sqlite.dialect())
                ).upper()
                self.assertIn("DEFAULT CURRENT_TIMESTAMP", sqlite_ddl)
                self.assertIn(
                    "CREATED_AT TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP",
                    migration,
                )

    def test_identity_columns_constraints_foreign_key_and_index(self):
        table = UserIdentity.__table__
        migration = _migration_sql()
        expected_lengths = {
            "provider": 32,
            "authority": 255,
            "subject": 255,
        }

        self.assertEqual(table.name, "user_identities")
        for name, length in expected_lengths.items():
            with self.subTest(column=name):
                column = table.c[name]
                self.assertIsInstance(column.type, String)
                self.assertEqual(column.type.length, length)
                self.assertFalse(column.nullable)
                self.assertIn(
                    "{} VARCHAR({}) NOT NULL".format(name, length).upper(),
                    migration,
                )

        user_id = table.c.user_id
        self.assertIsInstance(user_id.type, String)
        self.assertEqual(user_id.type.length, 36)
        self.assertFalse(user_id.nullable)
        identity_fk = next(iter(user_id.foreign_keys))
        self.assertEqual(identity_fk.target_fullname, "users.id")
        self.assertEqual(identity_fk.ondelete, "RESTRICT")
        self.assertIn(
            "USER_ID VARCHAR(36) NOT NULL REFERENCES PUBLIC.USERS (ID) "
            "ON DELETE RESTRICT",
            migration,
        )

        unique_constraints = [
            constraint
            for constraint in table.constraints
            if isinstance(constraint, UniqueConstraint)
        ]
        self.assertTrue(
            any(
                constraint.name
                == "uq_user_identities_provider_authority_subject"
                and tuple(column.name for column in constraint.columns)
                == ("provider", "authority", "subject")
                for constraint in unique_constraints
            )
        )
        self.assertIn(
            "CONSTRAINT UQ_USER_IDENTITIES_PROVIDER_AUTHORITY_SUBJECT "
            "UNIQUE (PROVIDER, AUTHORITY, SUBJECT)",
            migration,
        )
        self.assertIn("IX_USER_IDENTITIES_USER_ID", {
            index.name.upper() for index in table.indexes
        })
        self.assertIn(
            "CREATE INDEX IF NOT EXISTS IX_USER_IDENTITIES_USER_ID "
            "ON PUBLIC.USER_IDENTITIES (USER_ID)",
            migration,
        )

    def test_owner_foreign_keys_and_required_indexes_match_migration(self):
        migration = _migration_sql()
        post_owner = Post.__table__.c.owner_user_id
        session_owner = BackendSessionRecord.__table__.c.internal_user_id

        for column, sql_definition in (
            (
                post_owner,
                "ADD COLUMN IF NOT EXISTS OWNER_USER_ID VARCHAR(36) "
                "REFERENCES PUBLIC.USERS (ID) ON DELETE RESTRICT",
            ),
            (
                session_owner,
                "ADD COLUMN IF NOT EXISTS INTERNAL_USER_ID VARCHAR(36) "
                "REFERENCES PUBLIC.USERS (ID) ON DELETE RESTRICT",
            ),
        ):
            with self.subTest(column=column.name):
                self.assertIsInstance(column.type, String)
                self.assertEqual(column.type.length, 36)
                self.assertTrue(column.nullable)
                foreign_key = next(
                    key
                    for key in column.foreign_keys
                    if key.target_fullname == "users.id"
                )
                self.assertEqual(foreign_key.target_fullname, "users.id")
                self.assertEqual(foreign_key.ondelete, "RESTRICT")
                self.assertIn(sql_definition, migration)
                self.assertNotRegex(
                    migration,
                    r"ADD COLUMN IF NOT EXISTS {} VARCHAR\(36\) NOT NULL".format(
                        re.escape(column.name)
                    ),
                )

        expected_indexes = (
            (Post.__table__, "ix_posts_owner_user_id", "owner_user_id"),
            (
                BackendSessionRecord.__table__,
                "ix_backend_sessions_internal_user_id",
                "internal_user_id",
            ),
        )
        for table, index_name, column_name in expected_indexes:
            with self.subTest(index=index_name):
                self.assertTrue(
                    any(
                        index.name == index_name
                        and tuple(column.name for column in index.columns)
                        == (column_name,)
                        for index in table.indexes
                    )
                )
                self.assertIn(
                    "CREATE INDEX IF NOT EXISTS {} ON PUBLIC.{} ({})".format(
                        index_name.upper(), table.name.upper(), column_name.upper()
                    ),
                    migration,
                )

    def test_legacy_fields_and_publishing_columns_are_preserved(self):
        post_table = Post.__table__
        session_table = BackendSessionRecord.__table__

        self.assertEqual(post_table.c.user_id.type.length, 255)
        self.assertTrue(post_table.c.user_id.nullable)
        self.assertEqual(session_table.c.user_id.type.length, 255)
        self.assertFalse(session_table.c.user_id.nullable)
        for field in (
            "instagram_container_id",
            "instagram_media_id",
            "instagram_permalink",
            "instagram_publish_started_at",
            "facebook_post_id",
            "facebook_permalink",
            "facebook_publish_started_at",
        ):
            self.assertIn(field, post_table.c)

    def test_migration_remains_additive_without_owner_backfill_or_deletion(self):
        migration = _migration_sql()

        self.assertIn("CREATE TABLE IF NOT EXISTS PUBLIC.USERS", migration)
        self.assertIn(
            "CREATE TABLE IF NOT EXISTS PUBLIC.USER_IDENTITIES",
            migration,
        )
        self.assertNotRegex(
            migration,
            r"(?im)(?:^|;)\s*(?:UPDATE|DELETE\s+FROM|TRUNCATE|DROP)\b",
        )

    def test_sqlite_defaults_identity_uniqueness_and_delete_restriction(self):
        engine = create_engine("sqlite:///:memory:")

        @event.listens_for(engine, "connect")
        def enable_foreign_keys(connection, _record):
            cursor = connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        try:
            Base.metadata.create_all(engine)
            user_id = str(UUID(User.__table__.c.id.default.arg(None)))
            identity_id = str(UUID(UserIdentity.__table__.c.id.default.arg(None)))

            with engine.begin() as connection:
                connection.execute(insert(User.__table__).values(id=user_id))
                created_at = connection.execute(
                    select(User.__table__.c.created_at).where(
                        User.__table__.c.id == user_id
                    )
                ).scalar_one()
                self.assertIsNotNone(created_at)

                identity_values = {
                    "id": identity_id,
                    "user_id": user_id,
                    "provider": "oidc",
                    "authority": "https://issuer.example",
                    "subject": "verified-subject",
                }
                connection.execute(
                    insert(UserIdentity.__table__).values(**identity_values)
                )
                with self.assertRaises(IntegrityError):
                    connection.execute(
                        insert(UserIdentity.__table__).values(
                            **{
                                **identity_values,
                                "id": str(
                                    UUID(UserIdentity.__table__.c.id.default.arg(None))
                                ),
                            }
                        )
                    )
                with self.assertRaises(IntegrityError):
                    connection.execute(
                        delete(User.__table__).where(
                            User.__table__.c.id == user_id
                        )
                    )
        finally:
            engine.dispose()
