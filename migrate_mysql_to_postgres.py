from getpass import getpass
from typing import Any

import psycopg
from psycopg import sql
import pymysql


MYSQL_HOST = "127.0.0.1"
MYSQL_PORT = 3306
MYSQL_DATABASE = "socialmedia"
MYSQL_USER = "root"

POSTGRES_HOST = "localhost"
POSTGRES_PORT = 5432
POSTGRES_DATABASE = "socialmedia"
POSTGRES_USER = "postgres"

TABLE_NAME = "posts"
COLUMNS = ("id", "caption", "image_url", "platform", "status")
EXPECTED_SOURCE_ROWS = 9


class MigrationSafetyError(RuntimeError):
    pass


def validate_mysql_columns(source_columns: list[tuple[Any, ...]]) -> None:
    expected_columns = [
        ("id", "int", ("int", "int(11)"), (None,), "NO", "PRI", "auto_increment"),
        ("caption", "text", ("text",), (None, 65535), "YES", "", ""),
        ("image_url", "varchar", ("varchar(500)",), (500,), "YES", "", ""),
        ("platform", "varchar", ("varchar(50)",), (50,), "YES", "", ""),
        ("status", "varchar", ("varchar(50)",), (50,), "YES", "", ""),
    ]
    normalized_columns = [
        (
            column_name.lower(),
            data_type.lower(),
            column_type.lower(),
            max_length,
            is_nullable.upper(),
            column_key.upper(),
            (extra or "").lower(),
        )
        for (
            column_name,
            data_type,
            column_type,
            max_length,
            is_nullable,
            column_key,
            extra,
        ) in source_columns
    ]
    if len(normalized_columns) != len(expected_columns):
        raise MigrationSafetyError(
            "The MySQL posts table has an unexpected number of columns; "
            f"found {normalized_columns!r}."
        )
    for position, (actual, expected) in enumerate(
        zip(normalized_columns, expected_columns), start=1
    ):
        (
            expected_name,
            expected_data_type,
            allowed_column_types,
            allowed_max_lengths,
            expected_nullable,
            expected_key,
            expected_extra,
        ) = expected
        (
            actual_name,
            actual_data_type,
            actual_column_type,
            actual_max_length,
            actual_nullable,
            actual_key,
            actual_extra,
        ) = actual
        if (
            actual_name != expected_name
            or actual_data_type != expected_data_type
            or actual_column_type not in allowed_column_types
            or actual_max_length not in allowed_max_lengths
            or actual_nullable != expected_nullable
            or actual_key != expected_key
            or actual_extra != expected_extra
        ):
            raise MigrationSafetyError(
                "The MySQL posts schema differs from the expected column at "
                f"position {position}: found {actual!r}."
            )


def read_mysql_source(
    connection: pymysql.Connection,
) -> tuple[list[tuple[Any, ...]], int]:
    with connection.cursor() as cursor:
        cursor.execute("START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY")

        cursor.execute("SHOW FULL TABLES")
        table_rows = cursor.fetchall()
        table_names = [row[0] for row in table_rows]
        if table_names != [TABLE_NAME]:
            raise MigrationSafetyError(
                f"Expected only the '{TABLE_NAME}' table in MySQL; found {table_names!r}."
            )

        cursor.execute(
            """
            SELECT COLUMN_NAME, DATA_TYPE, COLUMN_TYPE,
                   CHARACTER_MAXIMUM_LENGTH, IS_NULLABLE, COLUMN_KEY, EXTRA
            FROM information_schema.columns
            WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s
            ORDER BY ORDINAL_POSITION
            """,
            (MYSQL_DATABASE, TABLE_NAME),
        )
        validate_mysql_columns(cursor.fetchall())

        cursor.execute(
            """
            SELECT COLUMN_NAME
            FROM information_schema.KEY_COLUMN_USAGE
            WHERE TABLE_SCHEMA = %s
              AND TABLE_NAME = %s
              AND CONSTRAINT_NAME = 'PRIMARY'
            ORDER BY ORDINAL_POSITION
            """,
            (MYSQL_DATABASE, TABLE_NAME),
        )
        primary_key = [row[0] for row in cursor.fetchall()]
        if primary_key != ["id"]:
            raise MigrationSafetyError(
                f"Expected posts.id as the only primary key; found {primary_key!r}."
            )

        cursor.execute(
            """
            SELECT CONSTRAINT_TYPE, CONSTRAINT_NAME
            FROM information_schema.TABLE_CONSTRAINTS
            WHERE TABLE_SCHEMA = %s
              AND TABLE_NAME = %s
            ORDER BY CONSTRAINT_TYPE, CONSTRAINT_NAME
            """,
            (MYSQL_DATABASE, TABLE_NAME),
        )
        constraints = [
            (constraint_type.upper(), constraint_name.upper())
            for constraint_type, constraint_name in cursor.fetchall()
        ]
        if constraints != [("PRIMARY KEY", "PRIMARY")]:
            raise MigrationSafetyError(
                "Expected only the posts.id primary-key constraint; "
                f"found {constraints!r}."
            )

        cursor.execute(
            """
            SELECT ENGINE, AUTO_INCREMENT
            FROM information_schema.TABLES
            WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s
            """,
            (MYSQL_DATABASE, TABLE_NAME),
        )
        engine, auto_increment = cursor.fetchone()
        if engine.lower() != "innodb":
            raise MigrationSafetyError(
                f"Expected InnoDB for a consistent read-only snapshot; found {engine!r}."
            )
        if auto_increment is None:
            raise MigrationSafetyError("MySQL posts.AUTO_INCREMENT is not available.")

        selected_columns = ", ".join(f"`{column}`" for column in COLUMNS)
        cursor.execute(
            f"SELECT {selected_columns} FROM `{TABLE_NAME}` ORDER BY `id`"
        )
        source_rows = [tuple(row) for row in cursor.fetchall()]
        if len(source_rows) != EXPECTED_SOURCE_ROWS:
            raise MigrationSafetyError(
                f"Expected {EXPECTED_SOURCE_ROWS} MySQL posts; found {len(source_rows)}."
            )

        source_ids = [row[0] for row in source_rows]
        if any(post_id is None for post_id in source_ids):
            raise MigrationSafetyError("MySQL posts contains a NULL ID.")
        if len(source_ids) != len(set(source_ids)):
            raise MigrationSafetyError("MySQL posts contains duplicate IDs.")

        next_id = max(int(auto_increment), max(source_ids) + 1)
        return source_rows, next_id


def validate_postgres_schema(cursor: psycopg.Cursor[Any]) -> None:
    cursor.execute(
        """
        SELECT column_name, data_type, character_maximum_length,
               is_identity, identity_generation
        FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = 'posts'
        ORDER BY ordinal_position
        """
    )
    columns = cursor.fetchall()
    expected_columns = [
        ("id", "integer", None, "YES", "BY DEFAULT"),
        ("caption", "text", None, "NO", ""),
        ("image_url", "character varying", 500, "NO", ""),
        ("platform", "character varying", 50, "NO", ""),
        ("status", "character varying", 50, "NO", ""),
    ]
    normalized_columns = [
        (
            column_name,
            data_type,
            max_length,
            is_identity,
            identity_generation or "",
        )
        for column_name, data_type, max_length, is_identity, identity_generation in columns
    ]
    if normalized_columns != expected_columns:
        raise MigrationSafetyError(
            "The PostgreSQL posts schema differs from the approved schema; "
            f"found {normalized_columns!r}."
        )


def migrate_rows(
    postgres_connection: psycopg.Connection[Any],
    source_rows: list[tuple[Any, ...]],
    next_id: int,
) -> None:
    with postgres_connection.transaction():
        with postgres_connection.cursor() as cursor:
            cursor.execute("LOCK TABLE public.posts IN ACCESS EXCLUSIVE MODE")
            validate_postgres_schema(cursor)

            cursor.execute("SELECT COUNT(*) FROM public.posts")
            existing_rows = cursor.fetchone()[0]
            if existing_rows != 0:
                raise MigrationSafetyError(
                    "PostgreSQL posts is not empty; no rows were changed."
                )

            cursor.executemany(
                """
                INSERT INTO public.posts (id, caption, image_url, platform, status)
                VALUES (%s, %s, %s, %s, %s)
                """,
                source_rows,
            )

            cursor.execute(
                "SELECT id, caption, image_url, platform, status "
                "FROM public.posts ORDER BY id"
            )
            destination_rows = cursor.fetchall()
            if destination_rows != source_rows:
                raise MigrationSafetyError(
                    "PostgreSQL data did not exactly match MySQL; transaction rolled back."
                )

            cursor.execute(
                "SELECT pg_get_serial_sequence('public.posts', 'id')"
            )
            sequence_name = cursor.fetchone()[0]
            if not sequence_name:
                raise MigrationSafetyError(
                    "Could not locate the PostgreSQL identity sequence."
                )

            sequence_parts = sequence_name.split(".", 1)
            if len(sequence_parts) != 2:
                raise MigrationSafetyError(
                    f"Unexpected identity sequence name: {sequence_name!r}."
                )
            sequence_schema = sequence_parts[0].strip('"')
            sequence_relation = sequence_parts[1].strip('"')

            cursor.execute(
                sql.SQL(
                    "ALTER TABLE public.posts ALTER COLUMN id RESTART WITH {}"
                ).format(sql.Literal(next_id))
            )
            cursor.execute(
                sql.SQL("SELECT last_value, is_called FROM {}.{}").format(
                    sql.Identifier(sequence_schema),
                    sql.Identifier(sequence_relation),
                )
            )
            sequence_last_value, sequence_is_called = cursor.fetchone()
            if sequence_last_value != next_id or sequence_is_called:
                raise MigrationSafetyError(
                    "The PostgreSQL identity sequence did not restart at the expected ID."
                )


def main() -> None:
    mysql_password = getpass("MySQL root password (entered locally): ")
    postgres_password = getpass("PostgreSQL postgres password (entered locally): ")

    with pymysql.connect(
        host=MYSQL_HOST,
        port=MYSQL_PORT,
        user=MYSQL_USER,
        password=mysql_password,
        database=MYSQL_DATABASE,
        charset="utf8mb4",
        autocommit=False,
    ) as mysql_connection:
        source_rows, next_id = read_mysql_source(mysql_connection)
        source_ids = [row[0] for row in source_rows]

        with psycopg.connect(
            host=POSTGRES_HOST,
            port=POSTGRES_PORT,
            user=POSTGRES_USER,
            password=postgres_password,
            dbname=POSTGRES_DATABASE,
        ) as postgres_connection:
            migrate_rows(postgres_connection, source_rows, next_id)

            with postgres_connection.cursor() as cursor:
                cursor.execute("SELECT COUNT(*) FROM public.posts")
                destination_count = cursor.fetchone()[0]
                cursor.execute(
                    "SELECT id, caption, image_url, platform, status "
                    "FROM public.posts ORDER BY id"
                )
                destination_rows = cursor.fetchall()
            if destination_rows != source_rows:
                raise MigrationSafetyError(
                    "Post-commit verification failed; inspect PostgreSQL before retrying."
                )

        mysql_connection.rollback()

    print(f"MySQL source rows verified: {len(source_rows)}")
    print(f"PostgreSQL destination rows verified: {destination_count}")
    print(f"IDs verified: {source_ids}")
    print(f"Next PostgreSQL identity ID: {next_id}")
    print("MySQL was read only; no source rows were modified or deleted.")


if __name__ == "__main__":
    main()
