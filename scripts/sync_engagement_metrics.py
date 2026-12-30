"""Dedicated opt-in periodic engagement metrics worker."""
import os, threading
from database import SessionLocal
from engagement_metrics import run_periodic_sync

if __name__ == "__main__":
    if os.getenv("ENGAGEMENT_METRICS_SYNC_ENABLED", "0").lower() not in {"1","true","yes","on"}:
        raise SystemExit("Engagement metrics sync disabled; set ENGAGEMENT_METRICS_SYNC_ENABLED=1 in an approved worker environment.")
    owners=[x.strip() for x in os.getenv("ENGAGEMENT_METRICS_OWNER_IDS","").split(",") if x.strip()]
    if not owners: raise SystemExit("ENGAGEMENT_METRICS_OWNER_IDS is required.")
    interval=int(os.getenv("ENGAGEMENT_METRICS_INTERVAL_SECONDS","3600")); stop=threading.Event()
    try: print(f"synchronized={run_periodic_sync(SessionLocal,owners,interval,stop)}")
    except KeyboardInterrupt: stop.set()
