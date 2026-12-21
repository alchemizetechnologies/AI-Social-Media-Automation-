"""Migration-017 integration tests.

These tests never apply migrations. They require an explicitly prepared,
disposable PostgreSQL database on 127.0.0.1:55432 and use fresh rows per test.
"""
import os
import subprocess
import unittest
from pathlib import Path
from urllib.parse import urlparse
from urllib.parse import urlparse
from uuid import uuid4

from sqlalchemy import create_engine, text


ADMIN_URL = os.getenv("FACEBOOK_IMAGE_RECONCILIATION_ADMIN_URL")
RUNTIME_URL = os.getenv("FACEBOOK_IMAGE_RECONCILIATION_RUNTIME_URL")
OPERATOR_URL = os.getenv("FACEBOOK_IMAGE_RECONCILIATION_OPERATOR_URL")


def _checked_url(value, name):
    if not value:
        return None
    parsed = urlparse(value)
    if parsed.hostname != "127.0.0.1" or parsed.port != 55432:
        raise RuntimeError(f"{name} must use 127.0.0.1:55432 only")
    if parsed.path.rstrip("/").split("/")[-1] != "socialmedia_reconciliation_test":
        raise RuntimeError(f"{name} must use socialmedia_reconciliation_test only")
    return value


ADMIN_URL = _checked_url(ADMIN_URL, "FACEBOOK_IMAGE_RECONCILIATION_ADMIN_URL")
RUNTIME_URL = _checked_url(RUNTIME_URL, "FACEBOOK_IMAGE_RECONCILIATION_RUNTIME_URL")
OPERATOR_URL = _checked_url(OPERATOR_URL, "FACEBOOK_IMAGE_RECONCILIATION_OPERATOR_URL")


@unittest.skipUnless(
    ADMIN_URL and RUNTIME_URL and OPERATOR_URL,
    "set isolated migration-017 URLs on port 55432",
)
class FacebookImageReconciliationPostgresTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.admin = create_engine(ADMIN_URL, hide_parameters=True)
        cls.runtime = create_engine(RUNTIME_URL, hide_parameters=True)
        cls.operator = create_engine(OPERATOR_URL, hide_parameters=True)
        with cls.admin.connect() as db:
            identity = db.execute(text(
                "select current_database(), inet_server_addr()::text, inet_server_port()"
            )).one()
            if identity[0] != "socialmedia_reconciliation_test" or identity[2] != 55432:
                raise RuntimeError("integration test connected outside the isolated target")
            if not db.scalar(text("select to_regclass('public.facebook_image_reconciliation_audit')")):
                raise RuntimeError("migration 017 is not applied")

    @classmethod
    def tearDownClass(cls):
        for engine in (cls.admin, cls.runtime, cls.operator):
            engine.dispose()

    def make_case(self, *, owner=None, page=None):
        owner = owner or str(uuid4())
        page = page or str(10**14 + uuid4().int % 10**13)
        post_id = 800000 + uuid4().int % 100000
        group_id, destination_id, asset_id = map(lambda _: str(uuid4()), range(3))
        remote_id = f"{page}_{uuid4().int % 10**15}"
        photo_id = str(uuid4().int % 10**15)
        account = "ig-" + uuid4().hex
        caption = "isolated image reconciliation"
        with self.admin.begin() as db:
            db.execute(text("insert into users(id) values (:owner)"), {"owner": owner})
            db.execute(text("""
                insert into instagram_account_credentials(
                    id,internal_user_id,instagram_user_id,instagram_username,
                    encrypted_access_token,encryption_key_version,is_active,created_at,updated_at
                ) values (:id,:owner,:account,'isolated_test',:token,1,true,now(),now())
            """), {"id": str(uuid4()), "owner": owner, "account": account, "token": b"synthetic-instagram-token"})
            db.execute(text("""
                insert into facebook_page_credentials(
                    id,internal_user_id,page_id,page_name,is_active,
                    encrypted_access_token,encryption_key_version,created_at,updated_at
                ) values (:id,:owner,:page,'isolated test page',true,:token,1,now(),now())
            """), {"id": str(uuid4()), "owner": owner, "page": page, "token": b"synthetic-encrypted-token"})
            db.execute(text("""
                insert into instagram_auto_sync_settings(owner_user_id,instagram_account_id,facebook_page_id,enabled,native_sharing_disabled_confirmed,activated_at,next_poll_at,updated_at)
                values (:owner,:account,:page,true,true,now()-interval '1 day',now(),now())
            """), {"owner": owner, "account": account, "page": page})
            parents = db.execute(text("""
                select
                  exists(select 1 from users where id=:owner),
                  exists(select 1 from instagram_account_credentials where internal_user_id=:owner and instagram_user_id=:account),
                  exists(select 1 from facebook_page_credentials where internal_user_id=:owner and page_id=:page),
                  exists(select 1 from instagram_auto_sync_settings where owner_user_id=:owner and instagram_account_id=:account and facebook_page_id=:page)
            """), {"owner": owner, "account": account, "page": page}).one()
            if not all(parents):
                raise AssertionError(f"Synthetic parent dependency missing: owner={owner}, account={account}, page={page}, checks={parents}")
            db.execute(text("""
                insert into media_assets(id,owner_user_id,storage_key,media_type,mime_type,file_size,sha256_hex)
                values (:asset,:owner,:key,'image','image/jpeg',10,repeat('a',64))
            """), {"asset": asset_id, "owner": owner, "key": uuid4().hex + ".jpg"})
            db.execute(text("""
                insert into posts(id,owner_user_id,platform,media_type,facebook_page_id,media_asset_id,status,facebook_status,caption)
                values (:post,:owner,'facebook','image',:page,:asset,'reconciliation_required','reconciliation_required',:caption)
            """), {"post": post_id, "owner": owner, "page": page, "asset": asset_id, "caption": caption})
            db.execute(text("""
                insert into publishing_groups(id,owner_user_id,idempotency_key,request_hash,caption,media_asset_id,media_type,scheduled_at,created_at,updated_at)
                values (:group,:owner,:key,repeat('b',64),:caption,:asset,'image',now(),now(),now())
            """), {"group": group_id, "owner": owner, "key": "ig-sync/" + uuid4().hex, "caption": caption, "asset": asset_id})
            db.execute(text("""
                insert into publishing_destinations(id,group_id,post_id,owner_user_id,media_asset_id,media_type,platform,facebook_page_id,status,attempt_count,submitted_at,created_at,updated_at)
                values (:dest,:group,:post,:owner,:asset,'image','facebook',:page,'reconciliation_required',2,now(),now(),now())
            """), {"dest": destination_id, "group": group_id, "post": post_id, "owner": owner, "asset": asset_id, "page": page})
            db.execute(text("""
                update posts set facebook_publish_started_at=now() where id=:post
            """), {"post": post_id})
            db.execute(text("""
                insert into instagram_auto_sync_items(id,owner_user_id,instagram_account_id,facebook_page_id,instagram_media_id,media_asset_id,caption,media_type,activated_at,published_at,publishing_group_id,status,attempt_count,dispatch_attempts,created_at,updated_at)
                values (:item,:owner,:account,:page,:instagram_media,:asset,:caption,'image',now()-interval '1 day',now(),:group,'submitted',1,1,now(),now())
            """), {"item": str(uuid4()), "owner": owner, "account": account, "page": page, "instagram_media": "ig-" + uuid4().hex, "asset": asset_id, "caption": caption, "group": group_id})
        return post_id, group_id, destination_id, remote_id, photo_id, page, caption

    def evidence(self, case):
        post, group, dest, remote, photo, page, caption = case
        return {"p": post, "g": group, "d": dest, "fp": remote, "photo": photo, "page": page, "caption": caption, "published": "2026-12-21T07:19:53+00:00", "url": f"https://www.facebook.com/{remote}", "operator": "isolated-operator", "hash": "c" * 64}

    def call(self, case, *, engine=None, values=None):
        params = self.evidence(case)
        params.update(values or {})
        engine = engine or self.operator
        sql = text("""select public.reconcile_facebook_image_publication(
            :p,:g,:d,:fp,:photo,:page,:caption,:published,:url,:operator,:hash
        )""")
        with engine.begin() as db:
            return db.execute(sql, params).scalar()

    def psql_file(self, path):
        parsed = urlparse(ADMIN_URL)
        result = subprocess.run([
            "C:\\Program Files\\PostgreSQL\\18\\bin\\psql.exe",
            "-X", "-v", "ON_ERROR_STOP=1",
            "-h", parsed.hostname, "-p", str(parsed.port),
            "-U", parsed.username, "-d", parsed.path.lstrip("/"),
            "-f", str(path),
        ], env=os.environ.copy(), capture_output=True, text=True)
        if result.returncode:
            raise AssertionError("psql migration failed: " + result.stderr[-2000:])

    def test_role_permissions_and_runtime_denial(self):
        case = self.make_case()
        with self.runtime.begin() as db:
            with self.assertRaises(Exception):
                db.execute(text("select public.reconcile_facebook_image_publication(:p,:g,:d,:fp,:photo,:page,:caption,:published,:url,:operator,:hash)"), self.evidence(case))
            with self.assertRaises(Exception):
                db.execute(text("update posts set status='published' where id=:p"), {"p": case[0]})

    def test_success_preserves_attempts_and_writes_audit(self):
        case = self.make_case()
        self.assertTrue(self.call(case))
        with self.admin.connect() as db:
            row = db.execute(text("""
                select p.status,p.facebook_post_id,d.status,d.attempt_count,a.facebook_photo_id
                from posts p join publishing_destinations d on d.post_id=p.id
                join facebook_image_reconciliation_audit a on a.post_id=p.id
                where p.id=:p
            """), {"p": case[0]}).one()
            self.assertEqual(row[0], "published"); self.assertEqual(row[1], case[3])
            self.assertEqual(row[2], "published"); self.assertEqual(row[3], 2); self.assertEqual(row[4], case[4])

    def test_repeated_reconciliation_is_idempotent(self):
        case = self.make_case(); self.assertTrue(self.call(case)); self.assertTrue(self.call(case))
        with self.admin.connect() as db:
            self.assertEqual(db.scalar(text("select count(*) from facebook_image_reconciliation_audit where post_id=:p"), {"p": case[0]}), 1)

    def test_invalid_evidence_cross_user_and_duplicate_remote_id(self):
        case = self.make_case()
        with self.assertRaises(Exception): self.call(case, values={"caption": "wrong"})
        with self.assertRaises(Exception): self.call(case, values={"p": case[0] + 1})
        other = self.make_case(); self.call(other)
        with self.assertRaises(Exception): self.call(case, values={"fp": other[3]})

    def test_active_lease_is_rejected(self):
        case = self.make_case()
        with self.admin.begin() as db:
            db.execute(text("""
                update publishing_destinations
                set status='claimed', claimed_at=now(), lease_owner='test-worker',
                    lease_expires_at=now()+interval '1 hour', claim_generation=1,
                    updated_at=now()
                where id=:d
            """), {"d": case[2]})
        with self.assertRaisesRegex(Exception, "unleased outcome|lease"):
            self.call(case)

    def test_failure_is_atomic_and_audit_is_unchanged(self):
        case = self.make_case()
        with self.assertRaises(Exception): self.call(case, values={"fp": "bad"})
        with self.admin.connect() as db:
            self.assertEqual(db.scalar(text("select status from posts where id=:p"), {"p": case[0]}), "reconciliation_required")
            self.assertEqual(db.scalar(text("select count(*) from facebook_image_reconciliation_audit where post_id=:p"), {"p": case[0]}), 0)

    def test_runtime_cannot_read_or_delete_audit(self):
        with self.runtime.begin() as db:
            with self.assertRaises(Exception): db.execute(text("select * from facebook_image_reconciliation_audit"))
            with self.assertRaises(Exception): db.execute(text("delete from facebook_image_reconciliation_audit"))

    def test_rollback_preserves_audit_and_migration_is_reapplicable(self):
        migration = Path(__file__).parents[1] / "migrations" / "postgres" / "017_add_facebook_image_reconciliation.sql"
        rollback = Path(__file__).parents[1] / "migrations" / "postgres" / "rollback" / "017_add_facebook_image_reconciliation.sql"
        self.assertIn("CREATE TABLE IF NOT EXISTS", migration.read_text())
        self.assertNotIn("DROP TABLE IF EXISTS public.facebook_image_reconciliation_audit", rollback.read_text())
        case = self.make_case()
        self.assertTrue(self.call(case))
        with self.admin.connect() as db:
            audit_before = db.execute(text("select post_id,facebook_post_id,facebook_photo_id,evidence_hash from facebook_image_reconciliation_audit order by id")).all()
            unrelated_before = db.execute(text("""
                select tgname, pg_get_triggerdef(t.oid)
                from pg_trigger t join pg_class c on c.oid=t.tgrelid
                where not t.tgisinternal and c.relname in ('posts','publishing_destinations')
                order by tgname
            """)).all()
        operator_name = self.operator.url.username
        if not operator_name.replace("_", "").isalnum():
            raise RuntimeError("operator username must be a simple isolated role name")
        try:
            self.psql_file(rollback)
            with self.admin.connect() as db:
                self.assertIsNotNone(db.scalar(text("select to_regclass('public.facebook_image_reconciliation_audit')")))
                self.assertIsNone(db.scalar(text("select to_regprocedure('public.reconcile_facebook_image_publication(integer,uuid,uuid,varchar,varchar,varchar,text,timestamptz,varchar,varchar,varchar)')")))
        finally:
            self.psql_file(migration)
            parsed = urlparse(ADMIN_URL)
            grant = f'''GRANT EXECUTE ON FUNCTION public.reconcile_facebook_image_publication(integer,uuid,uuid,varchar,varchar,varchar,text,timestamptz,varchar,varchar,varchar) TO "{operator_name}";'''
            result = subprocess.run([
                "C:\\Program Files\\PostgreSQL\\18\\bin\\psql.exe", "-X", "-v", "ON_ERROR_STOP=1",
                "-h", parsed.hostname, "-p", str(parsed.port), "-U", parsed.username,
                "-d", parsed.path.lstrip("/"), "-c", grant,
            ], env=os.environ.copy(), capture_output=True, text=True)
            if result.returncode:
                raise AssertionError("operator grant failed: " + result.stderr[-2000:])
            with self.admin.connect() as db:
                self.assertIsNotNone(db.scalar(text("select to_regprocedure('public.reconcile_facebook_image_publication(integer,uuid,uuid,varchar,varchar,varchar,text,timestamptz,varchar,varchar,varchar)')")))
                audit_after = db.execute(text("select post_id,facebook_post_id,facebook_photo_id,evidence_hash from facebook_image_reconciliation_audit order by id")).all()
                unrelated_after = db.execute(text("""
                    select tgname, pg_get_triggerdef(t.oid)
                    from pg_trigger t join pg_class c on c.oid=t.tgrelid
                    where not t.tgisinternal and c.relname in ('posts','publishing_destinations')
                    order by tgname
                """)).all()
                self.assertEqual(audit_after, audit_before)
                self.assertEqual(unrelated_after, unrelated_before)
                self.assertTrue(db.scalar(text("select has_function_privilege(:operator_name, 'public.reconcile_facebook_image_publication(integer,uuid,uuid,varchar,varchar,varchar,text,timestamptz,varchar,varchar,varchar)', 'EXECUTE')"), {"operator_name": operator_name}))
                self.assertFalse(db.scalar(text("select has_table_privilege(:operator_name, 'public.posts', 'UPDATE')"), {"operator_name": operator_name}))


if __name__ == "__main__":
    unittest.main()
