"""Recover synthetic sessions in the isolated load-test database.

Dry-run is the default. Database commit and file replacement are separate
transactions; if file replacement fails after commit, rerun with the same key.
"""
import argparse, json, os, socket, subprocess, tempfile
from datetime import datetime, timezone
from pathlib import Path
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from facebook_oauth import FacebookProfile, backend_session_id_hash, create_backend_session, decode_backend_session
from models import BackendSessionRecord, User, UserIdentity

DB_URL = "postgresql+psycopg://loadtest_runtime@127.0.0.1:55432/socialmedia_load_test"
SESSION_FILE = Path(os.getenv("LOADTEST_SESSIONS_FILE", ".loadtest-sessions.json"))

def validate_environment():
    if os.getenv("PYTHON_DOTENV_DISABLED") != "1": raise RuntimeError("PYTHON_DOTENV_DISABLED=1 is required")
    if os.getenv("POSTGRES_USER") != "loadtest_runtime" or not os.getenv("POSTGRES_PASSWORD"): raise RuntimeError("isolated runtime credentials are required")
    if os.getenv("POSTGRES_HOST") != "127.0.0.1" or os.getenv("POSTGRES_PORT") != "55432" or os.getenv("POSTGRES_DB") != "socialmedia_load_test": raise RuntimeError("database isolation failed")
    if len(os.getenv("BACKEND_SESSION_SIGNING_KEY", "").strip()) < 32: raise RuntimeError("BACKEND_SESSION_SIGNING_KEY is required")
    if os.getenv("LOADTEST_META_BLOCK") != "1" or os.getenv("LOADTEST_WORKERS_DISABLED") != "1": raise RuntimeError("network blocking and workers must be enabled")

def reject_running_api():
    try:
        with socket.create_connection(("127.0.0.1", 8001), timeout=.25): raise RuntimeError("isolated API is running; stop it before recovery")
    except (ConnectionRefusedError, TimeoutError, OSError): return

def load_verified(db):
    users = db.scalars(select(User).order_by(User.id)).all()
    identities = db.scalars(select(UserIdentity).where(UserIdentity.provider == "facebook", UserIdentity.authority == "loadtest")).all()
    if len(users) != 100 or len(identities) != 100: raise RuntimeError("expected exactly 100 synthetic users and identities")
    by_owner = {}
    for identity in identities:
        if not identity.subject.startswith("loadtest-subject-"): raise RuntimeError("non-synthetic identity found")
        if identity.user_id in by_owner: raise RuntimeError("duplicate synthetic owner identity")
        by_owner[identity.user_id] = identity
    if {u.id for u in users} != set(by_owner): raise RuntimeError("synthetic identity ownership mismatch")
    records = db.scalars(select(BackendSessionRecord).where(BackendSessionRecord.internal_user_id.in_(by_owner))).all()
    if len(records) != 100 or len({r.internal_user_id for r in records}) != 100: raise RuntimeError("missing or duplicate synthetic sessions")
    return [(u, by_owner[u.id], next(r for r in records if r.internal_user_id == u.id)) for u in users]

def build_updates(rows):
    result=[]
    for number, (user, identity, old) in enumerate(rows, 1):
        profile = FacebookProfile(user_id="facebook:" + identity.subject, user_name=f"Load Test User {number}", authority="loadtest", subject=identity.subject)
        token, csrf, session_id, expires = create_backend_session(profile, user.id)
        claims = decode_backend_session(token)
        if claims.internal_user_id != user.id or claims.user_id != profile.user_id or claims.csrf_token != csrf: raise RuntimeError("session claim validation failed")
        result.append((old, {"session": token, "csrf": csrf, "owner": user.id}, backend_session_id_hash(session_id), profile.user_id, datetime.fromtimestamp(expires, timezone.utc)))
    return result

def secure_write(path, entries):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".loadtest-session-", suffix=".tmp", dir=str(path.parent), text=True)
    try:
        os.chmod(name, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle: json.dump(entries, handle); handle.flush(); os.fsync(handle.fileno())
        os.replace(name, path)
    except Exception:
        try: os.unlink(name)
        except OSError: pass
        raise

def main():
    parser=argparse.ArgumentParser(); parser.add_argument("--apply", action="store_true"); args=parser.parse_args(); validate_environment(); reject_running_api()
    engine=create_engine(DB_URL, hide_parameters=True); Session=sessionmaker(bind=engine)
    with Session.begin() as db:
        updates=build_updates(load_verified(db))
        if not args.apply: print("DRY-RUN: verified 100 synthetic session updates; no database or file changes made."); return
        for old, _, new_hash, user_id, expires in updates:
            old.session_id_hash=new_hash; old.user_id=user_id; old.expires_at=expires; old.revoked_at=None
    try: secure_write(SESSION_FILE, [entry for _, entry, *_ in updates])
    except Exception as exc: raise RuntimeError("database committed but session-file replacement failed; rerun with the same signing key") from exc
    print("Recovered 100 isolated synthetic sessions.")
if __name__ == "__main__": main()
