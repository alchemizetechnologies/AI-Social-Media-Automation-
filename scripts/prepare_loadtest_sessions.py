"""Create 100 valid synthetic backend sessions in the isolated database only."""
import json, os, stat
from pathlib import Path
from uuid import uuid4
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from facebook_oauth import FacebookProfile, create_backend_session, backend_session_id_hash
from models import Base, BackendSessionRecord, User, UserIdentity
from scripts.loadtest_http import validate_environment

def main():
    database_url, _ = validate_environment()
    if os.getenv("PYTHON_DOTENV_DISABLED") != "1": raise RuntimeError("PYTHON_DOTENV_DISABLED=1 is required")
    if os.getenv("POSTGRES_USER") != "loadtest_runtime": raise RuntimeError("loadtest_runtime is required")
    if not os.getenv("POSTGRES_PASSWORD"): raise RuntimeError("POSTGRES_PASSWORD is required")
    if len(os.getenv("BACKEND_SESSION_SIGNING_KEY", "").strip()) < 32: raise RuntimeError("shared signing key is required and must be at least 32 characters")
    if os.getenv("LOADTEST_SESSION_COUNT", "100") != "100": raise RuntimeError("session count must be 100")
    engine = create_engine(database_url, pool_size=5, max_overflow=2, hide_parameters=True)
    Session = sessionmaker(bind=engine)
    sessions = []
    with Session.begin() as db:
        for number in range(100):
            owner = str(uuid4()); subject = f"loadtest-subject-{uuid4().hex}"
            db.add(User(id=owner))
            db.add(UserIdentity(user_id=owner, provider="facebook", authority="loadtest", subject=subject))
            profile = FacebookProfile(user_id=subject, user_name=f"Load Test User {number+1}", authority="loadtest", subject=subject)
            token, csrf, session_id, expires = create_backend_session(profile, owner)
            db.add(BackendSessionRecord(session_id_hash=backend_session_id_hash(session_id), user_id=subject, internal_user_id=owner, expires_at=__import__('datetime').datetime.fromtimestamp(expires, __import__('datetime').timezone.utc)))
            sessions.append({"session": token, "csrf": csrf, "owner": owner})
    target = Path(os.getenv("LOADTEST_SESSIONS_FILE", ".loadtest-sessions.json"))
    if target.exists(): raise RuntimeError(f"Refusing to overwrite existing session file: {target}")
    target.write_text(json.dumps(sessions), encoding="utf-8")
    try: target.chmod(stat.S_IRUSR | stat.S_IWUSR)
    except OSError: pass
    print("Created 100 synthetic authenticated sessions in the isolated database.")
if __name__ == "__main__": main()
