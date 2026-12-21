"""Real PostgreSQL trigger tests; only run against a disposable port-55432 DB."""
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4
from sqlalchemy import create_engine, text

ADMIN = os.getenv("FACEBOOK_VIDEO_RECONCILIATION_ADMIN_URL")
RUNTIME = os.getenv("FACEBOOK_VIDEO_RECONCILIATION_RUNTIME_URL")
OPERATOR = os.getenv("FACEBOOK_VIDEO_RECONCILIATION_TEST_DATABASE_URL")

@unittest.skipUnless(ADMIN and RUNTIME and OPERATOR, "set isolated admin, runtime and operator URLs")
class FacebookVideoReconciliationPostgresTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.admin=create_engine(ADMIN); cls.runtime=create_engine(RUNTIME); cls.operator=create_engine(OPERATOR)
    @classmethod
    def tearDownClass(cls):
        for e in (cls.admin,cls.runtime,cls.operator): e.dispose()
    def make_case(self):
        p=700000+int(uuid4().int%100000); g=str(uuid4()); a=str(uuid4()); u='owner-test'; pg='page-test'; v='video-'+uuid4().hex
        with self.admin.begin() as db:
            db.execute(text("insert into users(id) values (:u) on conflict do nothing"),{'u':u})
            db.execute(text("insert into facebook_page_credentials(id,internal_user_id,page_id,encrypted_access_token,encryption_key_version,created_at,updated_at) values (:id,:u,:pg,:token,1,now(),now()) on conflict (internal_user_id,page_id) do nothing"),{'id':str(uuid4()),'u':u,'pg':pg,'token':b'synthetic-encrypted-token'})
            db.execute(text("insert into media_assets(id,owner_user_id,storage_key,media_type,mime_type,file_size,sha256_hex) values (:a,:u,:k,'video','video/mp4',10,repeat('a',64))"),{'a':a,'u':u,'k':uuid4().hex+'.mp4'})
            db.execute(text("insert into posts(id,owner_user_id,platform,media_type,facebook_page_id,media_asset_id,status,facebook_status,caption) values (:p,:u,'facebook','video',:pg,:a,'reconciliation_required','reconciliation_required','caption')"),{'p':p,'u':u,'pg':pg,'a':a})
            db.execute(text("insert into publishing_groups(id,owner_user_id,idempotency_key,request_hash,caption,media_asset_id,media_type,scheduled_at,created_at,updated_at) values (:g,:u,:k,repeat('b',64),'caption',:a,'video',now(),now(),now())"),{'g':g,'u':u,'k':uuid4().hex,'a':a})
            db.execute(text("insert into publishing_destinations(id,group_id,post_id,owner_user_id,media_asset_id,media_type,platform,facebook_page_id,status,attempt_count,submitted_at,created_at,updated_at) values (:d,:g,:p,:u,:a,'video','facebook',:pg,'reconciliation_required',3,now(),now(),now())"),{'d':str(uuid4()),'g':g,'p':p,'u':u,'a':a,'pg':pg})
            db.execute(text("insert into facebook_video_jobs(post_id,owner_user_id,facebook_page_id,media_asset_id,state,phase,lease_generation,claim_count,created_at,updated_at) values (:p,:u,:pg,:a,'queued','preflight',0,2,now(),now())"),{'p':p,'u':u,'pg':pg,'a':a})
            db.execute(text("update facebook_video_jobs set state='processing',phase='submitting',external_request_started_at=now() where post_id=:p"),{'p':p})
            db.execute(text("update facebook_video_jobs set state='reconciliation_required' where post_id=:p"),{'p':p})
        return p,g,pg,v
    def call(self,c):
        p,g,pg,v=c
        with self.operator.begin() as db: return db.execute(text("select public.reconcile_facebook_video_publication(:p,:g,:v,:fp,:url,'test-operator',repeat('c',64))"),{'p':p,'g':g,'v':v,'fp':f'{pg}_{p}','url':'https://facebook.example/'+str(p)}).scalar()
    def test_success_preserves_marker_attempt_and_audits_session_user(self):
        c=self.make_case(); self.assertTrue(self.call(c))
        with self.admin.connect() as db:
            r=db.execute(text("select p.facebook_video_id,j.state,d.attempt_count,j.external_request_started_at,a.database_operator from posts p join facebook_video_jobs j on j.post_id=p.id join publishing_destinations d on d.post_id=p.id join facebook_video_reconciliation_audit a on a.post_id=p.id where p.id=:p"),{'p':c[0]}).one()
            self.assertEqual(r[0],c[3]); self.assertEqual(r[1],'published'); self.assertEqual(r[2],3); self.assertIsNotNone(r[3]); self.assertNotEqual(r[4],'facebook_video_reconciler')
    def test_runtime_cannot_execute_or_bypass_trigger(self):
        c=self.make_case()
        with self.runtime.connect() as db:
            with self.assertRaises(Exception): db.execute(text("select public.reconcile_facebook_video_publication(:p,:g,'v','p','https://x.invalid','x',repeat('c',64))"),{'p':c[0],'g':c[1]})
            with self.assertRaises(Exception): db.execute(text("update facebook_video_jobs set state='published' where post_id=:p"),{'p':c[0]})
    def test_operator_cannot_directly_update_posts_or_audit(self):
        c=self.make_case()
        with self.operator.connect() as db:
            with self.assertRaises(Exception): db.execute(text("update posts set caption='x' where id=:p"),{'p':c[0]})
            with self.assertRaises(Exception): db.execute(text("delete from facebook_video_reconciliation_audit"))
    def test_active_lease_rejected(self):
        c=self.make_case()
        with self.admin.begin() as db: db.execute(text("update facebook_video_jobs set worker_lease_owner='w',worker_lease_expires_at=now()+interval '1 hour' where post_id=:p"),{'p':c[0]})
        with self.assertRaises(Exception): self.call(c)
    def test_idempotent_and_concurrent_single_audit(self):
        c=self.make_case()
        with ThreadPoolExecutor(max_workers=2) as pool: self.assertEqual(list(pool.map(lambda _: self.call(c),range(2))).count(True),2)
        with self.admin.connect() as db: self.assertEqual(db.scalar(text("select count(*) from facebook_video_reconciliation_audit where post_id=:p"),{'p':c[0]}),1)
    def test_binding_failure_rolls_back(self):
        c=self.make_case(); bad=(c[0],str(uuid4()),c[2],c[3])
        with self.assertRaises(Exception): self.call(bad)
        with self.admin.connect() as db: self.assertEqual(db.scalar(text("select state from facebook_video_jobs where post_id=:p"),{'p':c[0]}),'reconciliation_required')
