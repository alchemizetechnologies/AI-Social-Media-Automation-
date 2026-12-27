"""Focused PostgreSQL concurrency tests for Facebook Story scheduler claims."""
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

import publishing_scheduler as scheduler
from disposable_facebook_story_fixture import create_facebook_story_fixture
from models import PublishingDestination


def main():
    os.environ["FACEBOOK_STORY_EXPERIMENTAL_ENABLED"] = "1"
    engine = create_engine(os.environ["STORY_PG_URL"], pool_pre_ping=True,
                           connect_args={"connect_timeout": 5})
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    with factory.begin() as db:
        fixture = create_facebook_story_fixture(db)
        destination_id = fixture["destination"].id
    print("FIXTURE_COMMITTED", flush=True)

    barrier = threading.Barrier(2)
    def claim(worker):
        barrier.wait(timeout=10)
        return scheduler.claim_specific(factory, worker, destination_id)

    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = list(pool.map(claim, ("worker-a", "worker-b")))
    winners = [claim for claim in claims if claim is not None]
    assert len(winners) == 1
    winning_claim = winners[0]
    print(f"CONCURRENT_CLAIMS_OK winners=1 generation={winning_claim.generation}", flush=True)

    with factory() as db:
        row = db.scalar(select(PublishingDestination).where(PublishingDestination.id == destination_id))
        assert row.status == "claimed"
        assert row.lease_owner == winning_claim.worker
        assert row.claim_generation == winning_claim.generation
    print("CLAIM_STATE_INDEPENDENT_READ_OK", flush=True)

    stale_claim = winning_claim
    with factory.begin() as db:
        row = db.scalar(select(PublishingDestination).where(PublishingDestination.id == destination_id).with_for_update())
        expired_claimed = datetime.now(timezone.utc) - timedelta(seconds=2)
        row.claimed_at = expired_claimed
        row.lease_expires_at = expired_claimed + timedelta(seconds=1)
    newer_claim = scheduler.claim_next(factory, "newer-worker")
    assert newer_claim is not None
    assert newer_claim.generation > stale_claim.generation
    print(f"NEWER_CLAIM_OK generation={newer_claim.generation}", flush=True)

    try:
        with factory.begin() as db:
            scheduler._lock(db, stale_claim)
    except scheduler.LostLease:
        print("STALE_GENERATION_FENCED_OK", flush=True)
    else:
        raise AssertionError("stale claim was allowed to acquire the newer lease")

    with factory() as db:
        row = db.scalar(select(PublishingDestination).where(PublishingDestination.id == destination_id))
        assert row.lease_owner == "newer-worker"
        assert row.claim_generation == newer_claim.generation
    print("NEWER_STATE_PRESERVED_OK", flush=True)
    engine.dispose()
    print("FACEBOOK_STORY_CONCURRENCY_PG_OK tests=3 failures=0", flush=True)


if __name__ == "__main__":
    main()
