"""Opt-in PostgreSQL tests. Use run_instagram_publishing_postgres.ps1."""

import os
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from unittest.mock import patch
from uuid import uuid4

import psycopg
from fastapi import HTTPException
from sqlalchemy import create_engine, event, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.schema import CreateSchema, DropSchema

from tests.test_instagram_account_postgres import (
    INSTAGRAM_ACCOUNT_TEST_DATABASE_NAME,
    _validate_instagram_test_database_url,
)


DATABASE = "instagram_migration011_test"
ROLE = "instagram_test_runner"
HOST = "127.0.0.1"
ACCOUNT = "101"
PERMISSIONS = ("instagram_basic", "instagram_content_publish")
TIMEOUT = 12


def _checked_connection():
    # Never forward an arbitrary URL or inherited libpq options to the driver.
    if DATABASE != INSTAGRAM_ACCOUNT_TEST_DATABASE_NAME or any(
        key.startswith("PG") for key in os.environ
    ):
        raise RuntimeError("Unsafe PostgreSQL configuration.")
    url = _validate_instagram_test_database_url(os.environ["INSTAGRAM_BUSINESS_TEST_DATABASE_URL"])
    if url.host != HOST or url.username != ROLE or url.query or not url.password:
        raise RuntimeError("Expected a restricted local Instagram test URL.")
    conn = psycopg.connect(
        host=HOST, hostaddr=HOST, port=5432, dbname=DATABASE, user=ROLE,
        password=url.password, connect_timeout=5,
        options="-c search_path=pg_catalog -c lock_timeout=3000 "
                "-c statement_timeout=8000 -c idle_in_transaction_session_timeout=25000",
    )
    try:
        with conn.transaction():
            conn.execute("SET TRANSACTION READ ONLY")
            row = conn.execute("""
                SELECT current_database(), current_user, session_user,
                       host(inet_server_addr()), inet_server_port(),
                       has_database_privilege(current_user, current_database(), 'CONNECT')
                       AND has_database_privilege(current_user, current_database(), 'CREATE')
                       AND has_database_privilege(current_user, current_database(), 'TEMP')
                       AND NOT has_database_privilege(current_user, 'Social media', 'CONNECT')
                       AND NOT EXISTS (
                           SELECT FROM pg_roles r
                           WHERE pg_has_role(current_user, r.oid, 'MEMBER')
                           AND (r.rolsuper OR r.rolcreatedb OR r.rolcreaterole
                                OR r.rolreplication OR r.rolbypassrls OR r.rolname LIKE 'pg_%'
                                OR has_database_privilege(r.oid, 'Social media', 'CONNECT'))
                       )
            """).fetchone()
            if row != (DATABASE, ROLE, ROLE, HOST, 5432, True):
                raise RuntimeError("Database identity or privileges failed preflight.")
        return conn
    except BaseException:
        conn.close()
        raise


class InstagramPostgresFixture:
    @classmethod
    def create_tables(cls, conn, metadata):
        metadata.create_all(conn)

    @classmethod
    def setUpClass(cls):
        # Import the application only after installing the runner's isolation.
        if os.getenv("PYTHON_DOTENV_DISABLED") != "1" or os.getenv("DATABASE_URL") != "sqlite:///:memory:":
            raise RuntimeError("Use the isolated test runner.")
        import main
        import models
        import instagram_business_credentials as credentials
        import instagram_reconciliation as recovery
        from database import Base

        cls.app, cls.models = main, models
        cls.credentials, cls.recovery = credentials, recovery
        cls.schema = "test_instagram011_publish_" + uuid4().hex
        cls.engine = create_engine(
            "postgresql+psycopg://", creator=_checked_connection, hide_parameters=True,
            pool_size=5, max_overflow=0, pool_timeout=5,
        )
        cls.addClassCleanup(cls.engine.dispose)
        scoped = cls.engine.execution_options(schema_translate_map={None: cls.schema})
        cls.cleanup_status = "NOT VERIFIED (schema setup)"
        with scoped.begin() as conn:
            conn.execute(CreateSchema(cls.schema))
            cls.create_tables(conn, Base.metadata)
        cls.cleanup_status = "FAIL (removal or absence check incomplete)"
        cls.addClassCleanup(cls.drop_schema)
        # Match database.SessionLocal: expired ORM reads can start a new transaction.
        cls.session = sessionmaker(bind=scoped, autoflush=False)

    @classmethod
    def drop_schema(cls):
        with cls.engine.begin() as conn:
            conn.execute(DropSchema(cls.schema, cascade=True))
        with cls.engine.connect() as conn:
            if conn.exec_driver_sql(
                "SELECT 1 FROM pg_namespace WHERE nspname = %s", (cls.schema,)
            ).first():
                raise RuntimeError("Test schema cleanup failed.")
        cls.cleanup_status = "PASS (disposable schema verified absent)"


@unittest.skipUnless(os.getenv("RUN_INSTAGRAM_PUBLISHING_POSTGRES_TESTS") == "1",
                     "Requires isolated Instagram publishing runner")
class InstagramPublishingPostgresTests(InstagramPostgresFixture, unittest.TestCase):
    def setUp(self):
        from authentication import AuthenticatedUser

        self.owner = str(uuid4())
        self.user = AuthenticatedUser(user_id=self.owner, user_name="Tester", internal_user_id=self.owner)
        self.local = threading.local()
        self.enterContext(patch("instagram_credentials._encryption_key", return_value=os.urandom(32)))
        self.enterContext(patch.object(self.app, "get_instagram_publish_api_key", return_value="test"))
        self.enterContext(patch.object(self.app, "get_instagram_graph_api_version", return_value="v27.0"))
        self.validate = self.enterContext(patch.object(self.app, "validate_public_image_url"))
        self.facebook = self.enterContext(patch.object(self.app, "_cross_post_to_facebook", return_value={}))
        self.graph = self.enterContext(patch("instagram_publishing._graph_request", side_effect=self.remote))
        self.hooks = {}
        self.container_owner = ACCOUNT
        self.Post = self.models.Post
        self.Account = self.models.InstagramAccountCredential
        self.Connection = self.models.InstagramBusinessConnection
        self.Grant = self.models.InstagramBusinessConnectionPermission
        with self.session.begin() as db:
            db.add(self.models.User(id=self.owner))
            db.flush()
            self.connection_id = self.store(db, "201", [ACCOUNT, "103"])
            self.other_connection_id = self.store(db, "202", ["102"])
            post = self.Post(
                owner_user_id=self.owner, user_id=self.owner, instagram_account_id=ACCOUNT,
                platform="instagram", media_type="image", caption="photo",
                image_url="https://cdn.example.com/photo.jpg", status="pending",
                instagram_status="pending",
            )
            db.add(post)
            db.flush()
            self.post_id = post.id

    def store(self, db, business, accounts):
        # Identical token text makes a connection/version change independently observable.
        return self.credentials.store_instagram_business_connection(
            db, self.owner, business, "301", "synthetic",
            [self.credentials.InstagramBusinessAccount(i) for i in accounts],
            PERMISSIONS, PERMISSIONS, "never",
        ).id

    def remote(self, method, path, token, version, *, operation, **kwargs):
        self.assertFalse(self.local.db.in_transaction(), operation)
        self.assertTrue(token == "synthetic")
        if operation in self.hooks:
            self.hooks[operation]()
        if operation == "container_creation":
            self.assertEqual((method, path), ("POST", "/101/media"))
            return {"id": "container"}
        if operation == "container_status":
            self.assertEqual((method, path), ("GET", "/container"))
            return {"id": "container", "owner": {"id": self.container_owner}, "status_code": "FINISHED"}
        if operation == "publish":
            self.assertEqual((method, path), ("POST", "/101/media_publish"))
            return {"id": "media"}
        self.assertIn(operation, ("permalink", "reconciliation"))
        self.assertEqual(method, "GET")
        media = dict(id="media", caption="photo", media_type="IMAGE", owner={"id": ACCOUNT},
                     timestamp=datetime.now(timezone.utc).isoformat(), permalink="https://example.com/p/1")
        if path == "/101/media":
            return {"data": [media]}
        self.assertEqual(path, "/media")
        return media

    def operations(self):
        return [call.kwargs["operation"] for call in self.graph.call_args_list]

    def publish(self):
        with self.session() as db:
            self.local.db = db
            try:
                self.app.publish_instagram_post(
                    self.post_id, db=db, current_user=self.user, x_instagram_publish_key="test"
                )
                return 200
            except HTTPException as exc:
                return exc.status_code

    def recover(self):
        with self.session() as db:
            self.local.db = db
            return self.recovery.reconcile_post(
                db, self.post_id, self.owner, "v27.0", confirmed_media_id="media",
                operator_confirmed=True,
            )

    def post(self):
        with self.session() as db:
            return db.get(self.Post, self.post_id)

    def blocked(self):
        with self.session.begin() as db:
            post = db.get(self.Post, self.post_id)
            post.status = post.instagram_status = "reconciliation_required"
            post.instagram_publish_started_at = datetime.now(timezone.utc)

    def race(self, action):
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(action) for _ in range(2)]
            return [future.result(timeout=TIMEOUT * 2) for future in futures]

    def test_simultaneous_claims(self):
        barrier = threading.Barrier(2, timeout=TIMEOUT)
        self.validate.side_effect = lambda url: barrier.wait()
        self.assertCountEqual(self.race(self.publish), [200, 409])
        self.assertEqual(self.operations().count("container_creation"), 1)
        self.assertEqual(self.operations().count("publish"), 1)
        self.assertEqual(self.post().instagram_media_id, "media")

    def rotate(self, db):
        self.credentials.replace_instagram_business_connection_token(
            db, self.owner, self.connection_id, "synthetic", "never", None, expected_token_version=1
        )

    def reject_during_poll(self, mutate):
        # The mock is a deterministic pause: a separate session commits before
        # the publishing session receives FINISHED. No sleeps or timing races.
        def change():
            with self.session.begin() as db:
                mutate(db)

        self.hooks["container_status"] = change
        self.assertEqual(self.publish(), 503)
        self.assertEqual(self.operations(), ["container_creation", "container_status"])
        post = self.post()
        self.assertEqual(post.status, "failed")
        self.assertIsNone(post.instagram_publish_started_at)
        self.assertIsNone(post.instagram_media_id)
        self.facebook.assert_not_called()

    def test_token_rotation_during_poll(self):
        self.reject_during_poll(self.rotate)

    def test_account_disconnect_during_poll(self):
        def disconnect(db):
            self.assertTrue(self.credentials.disconnect_instagram_business_account(db, self.owner, ACCOUNT))
            self.assertEqual(db.get(self.Connection, self.connection_id).connection_status, "active")
        self.reject_during_poll(disconnect)

    def test_business_revocation_during_poll(self):
        def revoke(db):
            self.assertTrue(self.credentials.revoke_instagram_business_connection(db, self.owner, self.connection_id))
        self.reject_during_poll(revoke)

    def test_permission_removed_during_poll(self):
        def remove(db):
            count = db.query(self.Grant).filter_by(
                internal_user_id=self.owner, business_connection_id=self.connection_id,
                permission="instagram_content_publish",
            ).delete()
            self.assertEqual(count, 1)
        self.reject_during_poll(remove)

    def test_account_reassigned_during_poll(self):
        def reassign(db):
            account = db.query(self.Account).filter_by(
                internal_user_id=self.owner, instagram_user_id=ACCOUNT
            ).one()
            account.business_connection_id = self.other_connection_id
        self.reject_during_poll(reassign)

    def lock_queries(self):
        return [
            select(self.Account.id).filter_by(internal_user_id=self.owner, instagram_user_id=ACCOUNT),
            select(self.Connection.id).filter_by(id=self.connection_id),
            *(select(self.Grant.permission).filter_by(
                business_connection_id=self.connection_id, permission=name
            ) for name in PERMISSIONS),
        ]

    def probe(self, query):
        with self.session.begin() as db:
            db.execute(query.with_for_update(nowait=True)).one()

    def test_credential_locks_contend_and_release(self):
        with self.session.begin() as reader:
            self.assertTrue(self.credentials.get_instagram_publishing_token(reader, self.owner, ACCOUNT))
            for query in self.lock_queries():
                with self.assertRaises(OperationalError) as raised:
                    self.probe(query)
                self.assertEqual(raised.exception.orig.sqlstate, "55P03")
        for query in self.lock_queries():
            self.probe(query)

    def test_no_locks_during_remote_calls(self):
        def probe_all():
            self.probe(select(self.Post.id).filter_by(id=self.post_id))
            for query in self.lock_queries():
                self.probe(query)
        operations = ("container_creation", "container_status", "publish", "permalink", "reconciliation")
        self.hooks = dict.fromkeys(operations, probe_all)
        self.assertEqual(self.publish(), 200)
        self.recover()
        self.assertEqual(self.operations(), list(operations))

    def test_concurrent_reconciliation(self):
        self.blocked()
        self.hooks["reconciliation"] = threading.Barrier(2, timeout=TIMEOUT).wait

        def attempt():
            try:
                return self.recover()["status"]
            except self.recovery.InstagramReconciliationError as exc:
                self.assertIn("state changed", str(exc))
                return "conflict"

        self.assertCountEqual(self.race(attempt), ["published", "conflict"])
        post = self.post()
        self.assertEqual((post.instagram_status, post.instagram_media_id), ("published", "media"))
        self.assertEqual(self.operations(), ["reconciliation", "reconciliation"])

    def test_rotation_during_reconciliation(self):
        self.blocked()
        def rotate():
            with self.session.begin() as db:
                self.rotate(db)
        self.hooks["reconciliation"] = rotate
        with self.assertRaisesRegex(self.recovery.InstagramReconciliationError, "credentials changed"):
            self.recover()
        self.assertIsNone(self.post().instagram_media_id)
        self.assertEqual(self.operations(), ["reconciliation"])

    def test_database_failure_after_remote_success(self):
        # Reject only this fixture's result write using a real PostgreSQL constraint.
        with self.engine.begin() as conn:
            conn.exec_driver_sql(
                f'ALTER TABLE "{self.schema}".posts ADD CONSTRAINT reject_result '
                f'CHECK (id <> {self.post_id} OR instagram_media_id IS NULL)'
            )
        violations = []

        def record_error(context):
            error = context.original_exception
            if getattr(error, "sqlstate", None) == "23514":
                violations.append(error.diag.constraint_name)

        event.listen(self.engine, "handle_error", record_error)
        try:
            self.assertEqual(self.publish(), 503)
        finally:
            event.remove(self.engine, "handle_error", record_error)
        self.assertEqual(violations, ["reject_result"])
        post = self.post()
        self.assertIsNotNone(post.instagram_publish_started_at)
        self.assertIsNone(post.instagram_media_id)
        self.assertEqual(self.publish(), 409)
        self.assertEqual(self.operations(), ["container_creation", "container_status", "publish"])
        self.facebook.assert_not_called()

    def test_saved_container_owner_mismatch(self):
        with self.session.begin() as db:
            post = db.get(self.Post, self.post_id)
            post.status = post.instagram_status = "failed"
            post.instagram_container_id = "container"
        self.container_owner = "102"
        self.assertEqual(self.publish(), 502)
        self.assertEqual(self.operations(), ["container_status"])
        self.assertIsNone(self.post().instagram_publish_started_at)

    def test_recovery_preserves_facebook_fields(self):
        self.blocked()
        fields = dict(facebook_status="published", facebook_post_id="fb-result",
                      facebook_video_id="fb-video", facebook_permalink="https://example.com/fb",
                      facebook_publish_started_at=datetime.now(timezone.utc))
        with self.session.begin() as db:
            post = db.get(self.Post, self.post_id)
            for key, value in fields.items():
                setattr(post, key, value)
        self.assertEqual(self.recover()["status"], "published")
        result = self.post()
        self.assertEqual({key: getattr(result, key) for key in fields}, fields)
        self.assertEqual(self.operations(), ["reconciliation"])
        self.facebook.assert_not_called()
