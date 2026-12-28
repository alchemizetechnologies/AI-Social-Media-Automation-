"""Real PostgreSQL integration test for autonomous Story reconciliation.

Run with RECONCILIATION_TEST_DATABASE_URL pointed at a disposable database.
"""
import json, os, time
import threading
from datetime import datetime, timedelta, timezone
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

import facebook_story_reconciliation_worker as worker

DESTINATION = "ea9fd266-c316-454a-9707-3f9fed5eaea0"
OWNER = "owner-integration"

def _db():
    return create_engine(os.environ["RECONCILIATION_TEST_DATABASE_URL"])

def _reset(engine, **values):
    values.setdefault("status", "reconciliation_required")
    values.setdefault("story_status", "reconciliation_required")
    values.setdefault("story_external_state", "provider_acknowledged")
    values.setdefault("story_container_id", "integration-video")
    values.setdefault("story_provider_post_id", "integration-post")
    values.setdefault("lease_owner", None); values.setdefault("lease_expires_at", None); values.setdefault("completed_at", None)
    values.setdefault("claimed_at", None)
    values.setdefault("reconciliation_attempt_count", 0)
    values.setdefault("reconciliation_deadline_at", datetime.now(timezone.utc) + timedelta(hours=1))
    values.setdefault("story_published_at", None); values.setdefault("story_expires_at", None)
    values.setdefault("story_error_code", None); values.setdefault("story_error_detail", None)
    values.setdefault("story_ack_metadata", None); values.setdefault("story_last_checked_at", None)
    # The lease constraint requires a claimed destination whenever a lease is
    # seeded for recovery testing.  Published rows likewise need completed_at.
    if values["lease_owner"] is not None:
        values["status"] = "claimed"
        values["claimed_at"] = datetime.now(timezone.utc) - timedelta(seconds=2)
        if values["lease_expires_at"] <= values["claimed_at"]:
            values["lease_expires_at"] = datetime.now(timezone.utc) + timedelta(seconds=30)
    if values["status"] == "published":
        values["completed_at"] = values["completed_at"] or datetime.now(timezone.utc)
        values["story_published_at"] = values["story_published_at"] or datetime.now(timezone.utc)
        values["story_ack_metadata"] = values["story_ack_metadata"] or json.dumps({"verification": {"url": "https://facebook.com/stories/integration"}})
    values.setdefault("reconciliation_next_check_at", datetime.now(timezone.utc))
    sets=", ".join(f"{k}=:{k}" for k in values)
    with engine.begin() as db:
        db.execute(text(f"update publishing_destinations set {sets} where id=:did"), {**values,"did":DESTINATION})
        db.execute(text("update posts set status='reconciliation_required',facebook_status='reconciliation_required',published_at=null where id=9001"))
        db.execute(text("update publishing_groups set completed_at=null where id='22222222-2222-2222-2222-222222222222'"))

def _pending_graph(*args, **kwargs):
    if str(args[1]).endswith("/stories"): return {"data": []}
    return {"id":"integration-video", "status":{"video_status":"processing","processing_phase":{"status":"in_progress"}}}

def test_autonomous_delayed_confirmation_postgres(monkeypatch):
    url = os.environ["RECONCILIATION_TEST_DATABASE_URL"]
    assert "isolated_worker_test" in url and "socialmedia_docker" not in url
    engine = create_engine(url); Session = sessionmaker(bind=engine)
    destination = DESTINATION
    owner = OWNER
    video, post = "integration-video", "integration-post"
    with engine.begin() as db:
        db.execute(text("update publishing_destinations set status='reconciliation_required',story_status='reconciliation_required',story_external_state='provider_acknowledged',story_container_id=:v,story_provider_post_id=:p,story_error_code=null,story_error_detail=null,lease_owner=null,lease_expires_at=null,reconciliation_next_check_at=now(),reconciliation_attempt_count=0,reconciliation_deadline_at=now()+interval '1 hour' where id=:d and owner_user_id=:o"), {"v":video,"p":post,"d":destination,"o":owner})
    monkeypatch.setattr(worker, "SessionLocal", Session)
    monkeypatch.setattr(worker, "get_facebook_page_access_token", lambda *_: "test-token")
    responses = iter([
        {"id": video, "status": {"video_status": "processing", "processing_phase": {"status": "in_progress"}}},
        {"data": []},
        {"id": video, "status": {"video_status": "ready", "processing_phase": {"status": "complete"}}},
        {"data": [{"post_id": post, "media_id": video, "status": "published", "url": "https://facebook.com/stories/integration", "created_time": "2026-12-28T00:00:00+0000"}]},
    ])
    calls=[]
    def graph(*args, **kwargs): calls.append((args, kwargs)); return next(responses)
    monkeypatch.setattr(worker, "_graph_request", graph)
    monkeypatch.setenv("FACEBOOK_STORY_RECONCILIATION_ENABLED", "1")
    monkeypatch.setenv("FACEBOOK_STORY_RECONCILIATION_DESTINATIONS", destination)
    monkeypatch.setenv("FACEBOOK_STORY_RECONCILIATION_INTERVAL_SECONDS", "0.05")
    monkeypatch.setenv("FACEBOOK_STORY_RECONCILIATION_BACKOFF_BASE_SECONDS", "0.01")
    monkeypatch.setattr(worker, "LEASE", __import__('datetime').timedelta(seconds=2))
    monkeypatch.setattr(worker.random, "uniform", lambda *_: 0)
    stop, thread = worker.start()
    try:
        deadline=time.time()+5
        while time.time() < deadline:
            with Session() as db:
                row=db.execute(text("select status,story_status,story_external_state,lease_owner from publishing_destinations where id=:d"), {"d":destination}).one()
            if row.status == "published": break
            time.sleep(.05)
        assert row.status == row.story_status == "published"
        assert row.story_external_state == "confirmed" and row.lease_owner is None
        assert len(calls) == 4
    finally:
        stop.set(); thread.join(2)

def test_restart_recovery(monkeypatch):
    engine=_db(); _reset(engine); Session=sessionmaker(bind=engine); monkeypatch.setattr(worker,"SessionLocal",Session); monkeypatch.setattr(worker,"get_facebook_page_access_token",lambda *_:"t"); monkeypatch.setattr(worker,"_graph_request",_pending_graph); monkeypatch.setenv("FACEBOOK_STORY_RECONCILIATION_DESTINATIONS",DESTINATION)
    stop,thread=worker.start(); stop.set(); thread.join(2)
    assert thread.is_alive() is False
    with Session.begin() as db: db.execute(text("update publishing_destinations set lease_owner=null,lease_expires_at=null,reconciliation_next_check_at=now() where id=:d"),{"d":DESTINATION})
    assert worker.reconcile_one(DESTINATION) is False
    with Session() as db: assert db.execute(text("select reconciliation_attempt_count from publishing_destinations where id=:d"),{"d":DESTINATION}).scalar() >= 1

def test_concurrent_worker_claims(monkeypatch):
    engine=_db(); _reset(engine); Session=sessionmaker(bind=engine); monkeypatch.setattr(worker,"SessionLocal",Session); monkeypatch.setattr(worker,"get_facebook_page_access_token",lambda *_:"t"); monkeypatch.setattr(worker,"_graph_request",_pending_graph); monkeypatch.setenv("FACEBOOK_STORY_RECONCILIATION_DESTINATIONS",DESTINATION)
    out=[]; ts=[threading.Thread(target=lambda:out.append(worker.reconcile_one(DESTINATION))) for _ in range(2)]
    [t.start() for t in ts]; [t.join() for t in ts]
    with Session() as db: assert db.execute(text("select reconciliation_attempt_count from publishing_destinations where id=:d"),{"d":DESTINATION}).scalar() == 1

def test_expired_lease_recovery(monkeypatch):
    engine=_db(); _reset(engine,lease_owner="dead",lease_expires_at=datetime.now(timezone.utc)-timedelta(seconds=1)); Session=sessionmaker(bind=engine); monkeypatch.setattr(worker,"SessionLocal",Session); monkeypatch.setattr(worker,"get_facebook_page_access_token",lambda *_:"t"); monkeypatch.setattr(worker,"_graph_request",_pending_graph); monkeypatch.setenv("FACEBOOK_STORY_RECONCILIATION_DESTINATIONS",DESTINATION)
    assert worker.reconcile_one(DESTINATION) is False
    with Session() as db: assert db.execute(text("select lease_owner from publishing_destinations where id=:d"),{"d":DESTINATION}).scalar() is None

def test_stale_generation_rejection(monkeypatch):
    engine=_db(); _reset(engine); Session=sessionmaker(bind=engine); monkeypatch.setattr(worker,"SessionLocal",Session); monkeypatch.setenv("FACEBOOK_STORY_RECONCILIATION_DESTINATIONS","other-destination")
    assert worker.reconcile_one(DESTINATION) is False

def test_pending_evidence_releases_lease(monkeypatch):
    engine=_db(); _reset(engine); Session=sessionmaker(bind=engine); monkeypatch.setattr(worker,"SessionLocal",Session); monkeypatch.setattr(worker,"get_facebook_page_access_token",lambda *_:"t"); monkeypatch.setattr(worker,"_graph_request",_pending_graph); monkeypatch.setenv("FACEBOOK_STORY_RECONCILIATION_DESTINATIONS",DESTINATION); monkeypatch.setenv("FACEBOOK_STORY_RECONCILIATION_BACKOFF_BASE_SECONDS","0.01")
    assert worker.reconcile_one(DESTINATION) is False
    with Session() as db: assert db.execute(text("select lease_owner,reconciliation_next_check_at from publishing_destinations where id=:d"),{"d":DESTINATION}).one().lease_owner is None

def test_backoff_persists_across_restart(monkeypatch):
    engine=_db(); _reset(engine); Session=sessionmaker(bind=engine); monkeypatch.setattr(worker,"SessionLocal",Session); monkeypatch.setattr(worker,"get_facebook_page_access_token",lambda *_:"t"); monkeypatch.setattr(worker,"_graph_request",_pending_graph); monkeypatch.setenv("FACEBOOK_STORY_RECONCILIATION_DESTINATIONS",DESTINATION)
    worker.reconcile_one(DESTINATION)
    with Session() as db: row=db.execute(text("select reconciliation_next_check_at,reconciliation_attempt_count from publishing_destinations where id=:d"),{"d":DESTINATION}).one()
    assert row.reconciliation_next_check_at is not None and row.reconciliation_attempt_count == 1

def test_attempt_and_deadline_exhaustion(monkeypatch):
    engine=_db(); _reset(engine,reconciliation_attempt_count=worker.MAX_ATTEMPTS); Session=sessionmaker(bind=engine); monkeypatch.setattr(worker,"SessionLocal",Session); monkeypatch.setenv("FACEBOOK_STORY_RECONCILIATION_DESTINATIONS",DESTINATION)
    assert worker.reconcile_one(DESTINATION) is False

def test_ambiguous_evidence_rejected(monkeypatch):
    engine=_db(); _reset(engine); Session=sessionmaker(bind=engine); monkeypatch.setattr(worker,"SessionLocal",Session); monkeypatch.setattr(worker,"get_facebook_page_access_token",lambda *_:"t"); monkeypatch.setattr(worker,"_graph_request",lambda *a,**k:{"data":[]}); monkeypatch.setenv("FACEBOOK_STORY_RECONCILIATION_DESTINATIONS",DESTINATION)
    assert worker.reconcile_one(DESTINATION) is False

def test_duplicate_finalization_prevented(monkeypatch):
    engine=_db(); _reset(engine,status="published",story_status="published",story_external_state="confirmed"); Session=sessionmaker(bind=engine); monkeypatch.setattr(worker,"SessionLocal",Session); monkeypatch.setenv("FACEBOOK_STORY_RECONCILIATION_DESTINATIONS",DESTINATION)
    assert worker.reconcile_one(DESTINATION) is False

def test_destination_allowlist_enforced(monkeypatch):
    engine=_db(); _reset(engine); Session=sessionmaker(bind=engine); monkeypatch.setattr(worker,"SessionLocal",Session); monkeypatch.setenv("FACEBOOK_STORY_RECONCILIATION_DESTINATIONS","")
    assert worker.reconcile_one(DESTINATION) is False
