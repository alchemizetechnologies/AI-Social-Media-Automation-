"""Guarded, explicitly ordered PostgreSQL rollback verification for 018."""
import os, subprocess, unittest, socket, ntpath
from datetime import datetime, timezone, timedelta
from pathlib import Path
from uuid import uuid4
from sqlalchemy import create_engine, text, inspect
from sqlalchemy.orm import Session
from models import User, MediaAsset, Post, PublishingGroup, PublishingDestination, FacebookPageCredential

ROOT=Path(__file__).resolve().parents[1]; HOST=os.getenv('CAMPAIGN_ROLLBACK_HOST'); PORT=os.getenv('CAMPAIGN_ROLLBACK_PORT')
DB=os.getenv('CAMPAIGN_ROLLBACK_DB'); CLUSTER=os.getenv('CAMPAIGN_ROLLBACK_CLUSTER'); PSQL=os.getenv('CAMPAIGN_ROLLBACK_PSQL')
ADMIN_URL=os.getenv('CAMPAIGN_ROLLBACK_ADMIN_URL'); RUNTIME_URL=os.getenv('CAMPAIGN_ROLLBACK_RUNTIME_URL')
ENABLED=os.getenv('CAMPAIGN_ROLLBACK_TEST_ENABLED')=='1'
MIGRATION=ROOT/'migrations/postgres/018_add_campaign_management.sql'; ROLLBACK=ROOT/'migrations/postgres/rollback/018_rollback_campaign_management.sql'
FAILED_SYNTHETIC_IDS=('035d4bc0-a61a-4fbd-8012-de9675858925','b9a7b148-85b7-499d-b2d9-b4767be18a68')
CAMPAIGN_TABLES=frozenset({'campaigns','campaign_posts'})
MIGRATION_CONSTRAINTS=frozenset({'uq_posts_id_owner','uq_publishing_id_owner','uq_campaigns_id_owner','uq_campaign_posts_campaign_group','fk_campaign_posts_campaign_owner','fk_campaign_posts_post_owner','fk_campaign_posts_group_owner'})

def classify_constraint_rows(rows):
    """Classify public pg_constraint rows by owning table, never by prefix."""
    ordinary=[]; migration=[]; campaign=[]
    for row in rows:
        schema, table, name, kind, definition = tuple(row)
        if schema != 'public':
            continue
        item=(schema, table, name, kind, definition)
        if table in CAMPAIGN_TABLES:
            campaign.append(item)
        elif name in MIGRATION_CONSTRAINTS:
            migration.append(item)
        else:
            ordinary.append(item)
    key=lambda item: item[0:4] + (item[4] or '',)
    return tuple(sorted(ordinary,key=key)), tuple(sorted(migration,key=key)), tuple(sorted(campaign,key=key))

def cleanup_plan(campaign_tables):
    """Return FK-safe statements for the detected schema state.

    A partially present campaign schema is unsafe and is rejected rather than
    guessed at.  The ordinary publishing tables exist in both schema states.
    """
    tables = set(campaign_tables)
    if tables not in (set(), {'campaigns', 'campaign_posts'}):
        raise RuntimeError(f'Unexpected partial campaign schema: {sorted(tables)}')
    campaign_cleanup = (
        ('DELETE FROM campaign_posts WHERE owner_user_id IN (:a,:b)',
         'DELETE FROM campaigns WHERE owner_user_id IN (:a,:b)')
        if tables else ()
    )
    return campaign_cleanup + (
        'DELETE FROM publishing_destinations WHERE owner_user_id IN (:a,:b)',
        'DELETE FROM posts WHERE owner_user_id IN (:a,:b)',
        'DELETE FROM publishing_groups WHERE owner_user_id IN (:a,:b)',
        'DELETE FROM media_assets WHERE owner_user_id IN (:a,:b)',
        'DELETE FROM facebook_page_credentials WHERE internal_user_id IN (:a,:b)',
        'DELETE FROM users WHERE id IN (:a,:b)',
    )

def configured():
    if not ENABLED: return False
    if (HOST,PORT,DB,CLUSTER)!=("127.0.0.1","55432","socialmedia_campaign_pre018_verify",r"D:\PostgreSQL\reconciliation-test-cluster"):
        raise RuntimeError('Rollback target is not approved.')
    if not all((Path(CLUSTER).is_dir(),Path(PSQL).is_file(),ADMIN_URL,RUNTIME_URL)): raise RuntimeError('Rollback prerequisites missing.')
    return True

def normalize_cluster(value):
    return ntpath.normcase(ntpath.normpath(str(value).replace('/', '\\')))

def validate_identity(actual, expected_db, expected_role, expected_host, expected_port, expected_cluster):
    expected=(expected_db, expected_role, expected_host, int(expected_port), normalize_cluster(expected_cluster))
    observed=(str(actual[0]), str(actual[1]), str(actual[2]), int(actual[3]), normalize_cluster(actual[4]))
    if observed != expected:
        raise RuntimeError(f"Database identity guard failed; expected={[(x,type(x).__name__) for x in expected]} actual={[(x,type(x).__name__) for x in observed]}")

def validate_runtime_identity(actual, expected_db, expected_role, expected_host, expected_port):
    expected=(expected_db, expected_role, expected_host, int(expected_port))
    observed=(str(actual[0]), str(actual[1]), str(actual[2]), int(actual[3]))
    if observed != expected:
        raise RuntimeError(f"Runtime identity guard failed; expected={[(x,type(x).__name__) for x in expected]} actual={[(x,type(x).__name__) for x in observed]}")

def build_psql_identity_guard():
    return ("SET lock_timeout='5s'; SET statement_timeout='60s'; DO $$ BEGIN "
            "IF current_database() <> 'socialmedia_campaign_pre018_verify' THEN "
            "RAISE EXCEPTION 'identity mismatch field=database actual=% expected=%',current_database(),'socialmedia_campaign_pre018_verify'; END IF; "
            "IF current_user <> 'postgres' THEN RAISE EXCEPTION 'identity mismatch field=role actual=% expected=%',current_user,'postgres'; END IF; "
            "IF inet_server_addr() IS DISTINCT FROM '127.0.0.1'::inet THEN RAISE EXCEPTION 'identity mismatch field=host actual=% expected=%',inet_server_addr(),'127.0.0.1'; END IF; "
            "IF inet_server_port() IS DISTINCT FROM 55432 THEN RAISE EXCEPTION 'identity mismatch field=port actual=% expected=%',inet_server_port(),55432; END IF; "
            "IF current_setting('data_directory') <> 'D:/PostgreSQL/reconciliation-test-cluster' THEN RAISE EXCEPTION 'identity mismatch field=cluster actual=% expected=%',current_setting('data_directory'),'D:/PostgreSQL/reconciliation-test-cluster'; END IF; "
            "END $$;")

def build_psql_args(path):
    return [PSQL,'-v','ON_ERROR_STOP=1','-X','-h','127.0.0.1','-p','55432','-U','postgres','-d','socialmedia_campaign_pre018_verify','-c',build_psql_identity_guard(),'-f',str(path)]

class IdentityGuardUnitTests(unittest.TestCase):
    def test_psql_guard_and_arguments_use_fixed_approved_identity(self):
        guard=build_psql_identity_guard(); args=build_psql_args(ROLLBACK)
        for value in ('socialmedia_campaign_pre018_verify','postgres','127.0.0.1','55432','D:/PostgreSQL/reconciliation-test-cluster'):
            self.assertIn(value,guard)
        self.assertEqual(args[args.index('-d')+1],'socialmedia_campaign_pre018_verify')
        self.assertEqual(args[args.index('-p')+1],'55432')
        self.assertEqual(args[args.index('-h')+1],'127.0.0.1')
        self.assertEqual(args[args.index('-U')+1],'postgres')
        self.assertEqual(args[args.index('-f')+1],str(ROLLBACK))
        self.assertIn("inet_server_addr() IS DISTINCT FROM '127.0.0.1'::inet", guard)
        self.assertIn('inet_server_port() IS DISTINCT FROM 55432', guard)
        self.assertNotIn("inet_server_addr()::text <> '127.0.0.1'", guard)
    def test_native_inet_guard_accepts_ipv4_32_and_rejects_nulls(self):
        guard=build_psql_identity_guard()
        self.assertIn("inet_server_addr() IS DISTINCT FROM '127.0.0.1'::inet", guard)
        self.assertIn('inet_server_port() IS DISTINCT FROM 55432', guard)
        self.assertNotIn('inet_server_addr()::text', guard)
        self.assertNotIn('inet_server_port() <> 55432', guard)
    def test_accepts_postgres_forward_slash_cluster(self):
        validate_identity(('socialmedia_campaign_pre018_verify','postgres','127.0.0.1',55432,'D:/PostgreSQL/reconciliation-test-cluster'), 'socialmedia_campaign_pre018_verify','postgres','127.0.0.1','55432',r'D:\PostgreSQL\reconciliation-test-cluster')
    def test_rejects_wrong_database(self):
        with self.assertRaises(RuntimeError): validate_identity(('wrong','postgres','127.0.0.1',55432,'D:/PostgreSQL/reconciliation-test-cluster'),'socialmedia_campaign_pre018_verify','postgres','127.0.0.1',55432,r'D:\PostgreSQL\reconciliation-test-cluster')
    def test_rejects_wrong_role(self):
        with self.assertRaises(RuntimeError): validate_identity(('socialmedia_campaign_pre018_verify','wrong','127.0.0.1',55432,'D:/PostgreSQL/reconciliation-test-cluster'),'socialmedia_campaign_pre018_verify','postgres','127.0.0.1',55432,r'D:\PostgreSQL\reconciliation-test-cluster')
    def test_rejects_wrong_host_or_port(self):
        for actual in (('socialmedia_campaign_pre018_verify','postgres','localhost',55432,'D:/PostgreSQL/reconciliation-test-cluster'), ('socialmedia_campaign_pre018_verify','postgres','127.0.0.1',5432,'D:/PostgreSQL/reconciliation-test-cluster')):
            with self.assertRaises(RuntimeError): validate_identity(actual,'socialmedia_campaign_pre018_verify','postgres','127.0.0.1',55432,r'D:\PostgreSQL\reconciliation-test-cluster')
    def test_rejects_wrong_cluster(self):
        with self.assertRaises(RuntimeError): validate_identity(('socialmedia_campaign_pre018_verify','postgres','127.0.0.1',55432,'D:/Other'),'socialmedia_campaign_pre018_verify','postgres','127.0.0.1',55432,r'D:\PostgreSQL\reconciliation-test-cluster')
    def test_accepts_runtime_identity_without_cluster_setting(self):
        validate_runtime_identity(('socialmedia_campaign_pre018_verify','campaign_compat_runtime','127.0.0.1',55432),'socialmedia_campaign_pre018_verify','campaign_compat_runtime','127.0.0.1',55432)
    def test_runtime_rejects_wrong_identity(self):
        for actual in (('wrong','campaign_compat_runtime','127.0.0.1',55432), ('socialmedia_campaign_pre018_verify','wrong','127.0.0.1',55432), ('socialmedia_campaign_pre018_verify','campaign_compat_runtime','localhost',55432), ('socialmedia_campaign_pre018_verify','campaign_compat_runtime','127.0.0.1',5432)):
            with self.assertRaises(RuntimeError): validate_runtime_identity(actual,'socialmedia_campaign_pre018_verify','campaign_compat_runtime','127.0.0.1',55432)
    def test_failed_fixture_cleanup_uses_exact_owner_ids_and_fk_order(self):
        self.assertEqual(FAILED_SYNTHETIC_IDS, tuple(FAILED_SYNTHETIC_IDS))
        plan=cleanup_plan(('campaigns', 'campaign_posts'))
        self.assertIn(':a,:b', ''.join(plan))
        ordered=list(plan)
        self.assertLess(ordered.index('DELETE FROM campaign_posts WHERE owner_user_id IN (:a,:b)'), ordered.index('DELETE FROM campaigns WHERE owner_user_id IN (:a,:b)'))
        self.assertLess(ordered.index('DELETE FROM campaigns WHERE owner_user_id IN (:a,:b)'), ordered.index('DELETE FROM publishing_destinations WHERE owner_user_id IN (:a,:b)'))
        self.assertLess(ordered.index('DELETE FROM publishing_destinations WHERE owner_user_id IN (:a,:b)'), ordered.index('DELETE FROM posts WHERE owner_user_id IN (:a,:b)'))
        self.assertLess(ordered.index('DELETE FROM posts WHERE owner_user_id IN (:a,:b)'), ordered.index('DELETE FROM facebook_page_credentials WHERE internal_user_id IN (:a,:b)'))
        self.assertTrue(plan[-1].endswith('users WHERE id IN (:a,:b)'))
    def test_cleanup_skips_campaign_tables_in_pre018_state(self):
        plan = cleanup_plan(())
        self.assertFalse(any('campaign_' in statement or 'FROM campaigns ' in statement for statement in plan))
    def test_cleanup_rejects_partial_campaign_schema(self):
        for tables in (('campaigns',), ('campaign_posts',)):
            with self.assertRaises(RuntimeError): cleanup_plan(tables)
    def test_catalog_classification_handles_pg18_not_null_and_nonpublic_rows(self):
        ordinary, migration, campaign = classify_constraint_rows((
            ('public','publishing_groups','uq_publishing_id_owner','u','UNIQUE (id, owner_user_id)'),
            ('public','campaign_posts','campaign_posts_campaign_id_not_null','n','NOT NULL campaign_id'),
            ('public','campaigns','uq_campaigns_id_owner','u','UNIQUE (id, owner_user_id)'),
            ('public','posts','uq_posts_id_owner','u','UNIQUE (id, owner_user_id)'),
            ('information_schema','table_constraints','fake','u','UNIQUE (x)'),
        ))
        self.assertEqual({row[2] for row in ordinary}, set())
        self.assertEqual({row[2] for row in migration}, {'uq_posts_id_owner','uq_publishing_id_owner'})
        self.assertEqual({row[2] for row in campaign}, {'campaign_posts_campaign_id_not_null','uq_campaigns_id_owner'})

@unittest.skipUnless(configured(), 'explicit isolated rollback harness disabled')
class CampaignRollbackWorkflow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.admin=create_engine(ADMIN_URL,hide_parameters=True); cls.runtime=create_engine(RUNTIME_URL,hide_parameters=True)
        cls.identity(cls.admin,'postgres',True)
        cls.identity(cls.runtime,'campaign_compat_runtime',False)
        from scripts import loadtest_meta_block  # noqa: F401
        try: socket.getaddrinfo('graph.facebook.com', 443)
        except OSError as exc:
            if 'blocked' not in str(exc).lower(): raise
        else: raise RuntimeError('Meta DNS blocker is not active.')
        with cls.runtime.connect() as db:
            if {db.scalar(text('SELECT to_regclass(:n)'),{'n':n}) for n in ('public.campaigns','public.campaign_posts')} != {'campaigns','campaign_posts'}: raise RuntimeError('Complete Post018 schema required.')
            if db.scalar(text('SELECT count(*) FROM campaigns')) or db.scalar(text('SELECT count(*) FROM campaign_posts')): raise RuntimeError('Campaign tables must be empty before suite.')
            if db.scalar(text("SELECT count(*) FROM pg_constraint WHERE confrelid IN ('public.campaigns'::regclass,'public.campaign_posts'::regclass) AND conrelid NOT IN ('public.campaigns'::regclass,'public.campaign_posts'::regclass)")): raise RuntimeError('Unexpected external dependency exists.')
        cls.initial_schema=cls.schema_snapshot()
    @classmethod
    def identity(cls,engine,role,admin_cluster):
        if admin_cluster:
            with engine.connect() as db: row=db.execute(text("SELECT current_database(),current_user,host(inet_server_addr()),inet_server_port(),current_setting('data_directory')")).one()
            validate_identity(row,DB,role,HOST,55432,CLUSTER)
        else:
            with engine.connect() as db: row=db.execute(text("SELECT current_database(),current_user,host(inet_server_addr()),inet_server_port()")).one()
            validate_runtime_identity(row,DB,role,HOST,55432)
    @classmethod
    def tearDownClass(cls): cls.admin.dispose(); cls.runtime.dispose()
    def cleanup_owned(self):
        with self.admin.begin() as db:
            db.execute(text('DROP TABLE IF EXISTS public.rollback_external_dependency'))
            tables = tuple(db.scalars(text("""
                SELECT table_name FROM information_schema.tables
                WHERE table_schema='public' AND table_name IN ('campaigns','campaign_posts')
                ORDER BY table_name
            """)))
            for statement in cleanup_plan(tables):
                db.execute(text(statement),{'a':self.owner,'b':self.other})
            remaining = db.scalar(text("SELECT count(*) FROM users WHERE id IN (:a,:b)"), {'a':self.owner,'b':self.other})
            if remaining:
                raise RuntimeError(f'Synthetic users remain after cleanup: {remaining}')
    def setUp(self):
        self.owner=str(uuid4()); self.other=str(uuid4())
        with Session(self.admin) as db:
            try:
                db.add_all([User(id=self.owner),User(id=self.other)]); db.flush()
                page_id='page-'+self.owner
                db.add(FacebookPageCredential(internal_user_id=self.owner,page_id=page_id,encrypted_access_token=b'synthetic',encryption_key_version=1)); db.flush()
                a=MediaAsset(owner_user_id=self.owner,storage_key=uuid4().hex+'.jpg',media_type='image',mime_type='image/jpeg',file_size=10,sha256_hex='a'*64); db.add(a); db.flush()
                p=Post(owner_user_id=self.owner,platform='facebook',media_type='image',media_asset_id=a.id,caption='rollback synthetic',status='scheduled',facebook_page_id=page_id); db.add(p); db.flush(); now=datetime.now(timezone.utc)
                g=PublishingGroup(owner_user_id=self.owner,idempotency_key=uuid4().hex,request_hash='b'*64,caption='rollback synthetic',media_asset_id=a.id,media_type='image',scheduled_at=now+timedelta(hours=1),created_at=now,updated_at=now); db.add(g); db.flush()
                db.add(PublishingDestination(group_id=g.id,post_id=p.id,owner_user_id=self.owner,media_asset_id=a.id,media_type='image',platform='facebook',facebook_page_id=page_id,instagram_account_id=None,status='pending',created_at=now,updated_at=now)); db.flush(); db.commit()
            except Exception:
                db.rollback()
                self.cleanup_owned()
                raise
    def tearDown(self):
        self.cleanup_owned()
    def snapshot(self):
        with self.admin.connect() as db:
            tables=tuple(db.scalars(text("SELECT table_name FROM information_schema.tables WHERE table_schema='public' AND table_name IN ('campaigns','campaign_posts') ORDER BY table_name")))
            catalog_rows=db.execute(text("""SELECT ns.nspname, rel.relname, con.conname, con.contype, pg_get_constraintdef(con.oid, true)
                FROM pg_constraint AS con JOIN pg_namespace AS ns ON ns.oid=con.connamespace
                JOIN pg_class AS rel ON rel.oid=con.conrelid
                WHERE ns.nspname='public' AND rel.relkind IN ('r','p')
                ORDER BY ns.nspname, rel.relname, con.conname""")).all()
            ordinary_cons, migration_cons, campaign_cons = classify_constraint_rows(catalog_rows)
            grants=tuple(db.execute(text("SELECT grantee,table_name,privilege_type FROM information_schema.table_privileges WHERE table_schema='public' AND table_name IN ('campaigns','campaign_posts') ORDER BY grantee,table_name,privilege_type")))
            rows=tuple(db.execute(text("SELECT 'groups',count(*) FROM publishing_groups WHERE owner_user_id=:o UNION ALL SELECT 'posts',count(*) FROM posts WHERE owner_user_id=:o UNION ALL SELECT 'destinations',count(*) FROM publishing_destinations WHERE owner_user_id=:o"),{'o':self.owner}))
            return {'campaign_tables': tables, 'migration_constraints': tuple(x[2] for x in migration_cons),
                    'campaign_grants': grants, 'ordinary_rows': rows,
                    'ordinary_constraints': ordinary_cons, 'campaign_constraints': campaign_cons}
    @classmethod
    def schema_snapshot(cls):
        with cls.admin.connect() as db:
            i=inspect(db); result={}
            for table in ('campaigns','campaign_posts','posts','publishing_groups','publishing_destinations'):
                if table in i.get_table_names():
                    result[f'public.{table}']={
                        'columns':tuple((x['name'],x['type'].__class__.__name__,x['nullable'],str(x.get('default') or '')) for x in i.get_columns(table)),
                        'indexes':tuple(sorted((x['name'],str(x.get('dialect_options',{}))) for x in i.get_indexes(table))),
                        'checks':tuple(sorted((x['name'],str(x.get('sqltext') or '')) for x in i.get_check_constraints(table) if x['name'])),
                        'uniques':tuple(sorted((x['name'],) for x in i.get_unique_constraints(table) if x['name'])),
                        'fks':tuple(sorted((x['name'],tuple(x.get('constrained_columns') or ()),x.get('referred_schema') or 'public',x.get('referred_table') or '',tuple(x.get('referred_columns') or ())) for x in i.get_foreign_keys(table) if x['name']))}
            return result
    def report_final_state(self):
        self.identity(self.admin,'postgres',True)
        with self.admin.connect() as db:
            tables=tuple(db.scalars(text("SELECT table_name FROM information_schema.tables WHERE table_schema='public' AND table_name IN ('campaigns','campaign_posts') ORDER BY table_name")))
            constraints=tuple(db.scalars(text("SELECT conname FROM pg_constraint WHERE conname IN ('uq_posts_id_owner','uq_publishing_id_owner','uq_campaigns_id_owner','uq_campaign_posts_campaign_group','fk_campaign_posts_campaign_owner','fk_campaign_posts_post_owner','fk_campaign_posts_group_owner') ORDER BY conname")))
            print(f'FINAL_SCHEMA_STATE database={DB} tables={tables} migration_constraints={constraints}')
    def sql(self,path,expected=None):
        self.identity(self.admin,'postgres',True)
        r=subprocess.run(build_psql_args(path),env=os.environ.copy(),capture_output=True,text=True,timeout=90)
        if expected: self.assertNotEqual(r.returncode,0,r.stdout+r.stderr); self.assertIn(expected,r.stderr)
        else: self.assertEqual(r.returncode,0,r.stdout+r.stderr)
    def test_ordered_refusal_rollback_reapply_workflow(self):
        try:
            self._ordered_refusal_rollback_reapply_workflow()
        finally:
            try: self.report_final_state()
            except Exception as exc: print(f'FINAL_SCHEMA_STATE_UNAVAILABLE {type(exc).__name__}: {exc}')

    def _ordered_refusal_rollback_reapply_workflow(self):
        # Refusal: data, then association, then external dependency. Each state is restored before the next phase.
        with self.admin.begin() as db: db.execute(text("INSERT INTO campaigns(id,owner_user_id,name,start_date,end_date) VALUES (:i,:o,'x',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"),{'i':str(uuid4()),'o':self.owner})
        before=self.snapshot(); self.sql(ROLLBACK,'Rollback 018 refused: campaign data exists'); self.assertEqual(before,self.snapshot())
        with self.admin.begin() as db: db.execute(text('DELETE FROM campaigns WHERE owner_user_id=:o'),{'o':self.owner})
        with self.admin.begin() as db:
            cid=str(uuid4()); pid=db.scalar(text('SELECT id FROM posts WHERE owner_user_id=:o'),{'o':self.owner}); gid=db.scalar(text('SELECT id FROM publishing_groups WHERE owner_user_id=:o'),{'o':self.owner}); db.execute(text("INSERT INTO campaigns(id,owner_user_id,name,start_date,end_date) VALUES (:i,:o,'x',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"),{'i':cid,'o':self.owner}); db.execute(text('INSERT INTO campaign_posts(id,campaign_id,owner_user_id,post_id,publishing_group_id) VALUES (:i,:c,:o,:p,:g)'),{'i':str(uuid4()),'c':cid,'o':self.owner,'p':pid,'g':gid})
        before=self.snapshot(); self.sql(ROLLBACK,'Rollback 018 refused: campaign data exists'); self.assertEqual(before,self.snapshot())
        with self.admin.begin() as db: db.execute(text('DELETE FROM campaign_posts WHERE owner_user_id=:o'),{'o':self.owner}); db.execute(text('DELETE FROM campaigns WHERE owner_user_id=:o'),{'o':self.owner})
        with self.admin.begin() as db: db.execute(text('CREATE TABLE public.rollback_external_dependency(id uuid PRIMARY KEY REFERENCES public.campaigns(id))'))
        before=self.snapshot(); self.sql(ROLLBACK,'Rollback 018 refused: unexpected external dependencies exist'); self.assertEqual(before,self.snapshot())
        with self.admin.begin() as db: db.execute(text('DROP TABLE public.rollback_external_dependency'))
        before=self.snapshot(); self.sql(ROLLBACK); after=self.snapshot()
        self.assertEqual(before['ordinary_rows'], after['ordinary_rows'])
        self.assertEqual(before['ordinary_constraints'], after['ordinary_constraints'])
        self.assertEqual(after['campaign_tables'], ())
        self.assertEqual(after['migration_constraints'], ())
        self.assertEqual(after['campaign_grants'], ())
        self.sql(MIGRATION)
        reapplied=self.snapshot()
        self.assertEqual(reapplied['ordinary_rows'], before['ordinary_rows'])
        self.assertEqual(reapplied['migration_constraints'], before['migration_constraints'])
        self.assertEqual(self.initial_schema,self.schema_snapshot())
        with self.admin.connect() as db:
            i=inspect(db); self.assertEqual({c['name'] for c in i.get_columns('campaign_posts')}.__contains__('publishing_group_id'),True); self.assertFalse(i.get_columns('campaign_posts')[4]['nullable']); self.assertTrue({'fk_campaign_posts_campaign_owner','fk_campaign_posts_post_owner','fk_campaign_posts_group_owner'} <= {x['name'] for x in i.get_foreign_keys('campaign_posts')})
