"""Opt-in discovery, import and handoff. Facebook submission stays with Phase 4."""
import logging
import os
import signal
from datetime import timedelta
from hashlib import sha256
from threading import Event

from sqlalchemy import and_, or_, select
from sqlalchemy.exc import SQLAlchemyError

from database import SessionLocal
from instagram_auto_sync import globally_enabled
from instagram_sync_dispatch import dispatch_once
from instagram_sync_pipeline import poll_once, import_once
from models import InstagramAutoSyncSettings as Settings, InstagramAutoSyncItem as Item
from publishing import database_now

log = logging.getLogger(__name__)


def _due(now):
    work = select(Item.id).where(Item.owner_user_id == Settings.owner_user_id, or_(
        and_(Item.status == "imported", or_(Item.dispatch_after.is_(None), Item.dispatch_after <= now)),
        Item.status == "pending",
        and_(Item.status == "retry_wait", Item.next_retry_at <= now),
        and_(Item.status == "claimed", Item.lease_expires_at <= now),
        and_(Item.status == "deferred", Item.updated_at <= now - timedelta(minutes=5)),
    )).exists()
    return (select(Settings).where(
        Settings.enabled.is_(True), Settings.native_sharing_disabled_confirmed.is_(True),
        or_(Settings.next_work_at.is_(None), Settings.next_work_at <= now),
        or_(Settings.rate_limited_until.is_(None), Settings.rate_limited_until <= now),
        or_(work, and_(Settings.next_poll_at <= now,
                       or_(Settings.lease_expires_at.is_(None), Settings.lease_expires_at <= now))))
        .order_by(Settings.next_work_at.asc().nullsfirst(), Settings.next_poll_at, Settings.owner_user_id)
        .limit(1).with_for_update(skip_locked=True))


def _pick(factory, seen):
    with factory.begin() as db:
        now = database_now(db)
        row = db.scalar(_due(now).where(Settings.owner_user_id.not_in(seen)))
        if not row:
            return None
        # Spread first scans and queue draining. Individual stages own the durable
        # leases, so no account lock spans discovery, decoding or download.
        owner = row.owner_user_id
        delay = 1 + int(sha256(owner.encode()).hexdigest()[:8], 16) % 15
        initial = row.next_work_at is None
        row.next_work_at = now + timedelta(seconds=delay if initial else 5)
        return owner, initial


def run_batch(factory, limit=10, interval=300, stop=None):
    if not globally_enabled():
        return 0
    if not 1 <= limit <= 100 or not 30 <= interval <= 86400:
        raise ValueError("Invalid auto sync batch size or poll interval.")
    seen = set()
    for _ in range(limit):
        if stop and stop.is_set():
            break
        picked = _pick(factory, seen)
        if not picked:
            break
        owner, initial = picked
        seen.add(owner)
        if initial:
            continue
        try:
            poll_once(factory, owner, interval)
            if not stop or not stop.is_set():
                import_once(factory, owner)
            if not stop or not stop.is_set():
                dispatch_once(factory, owner)
        except SQLAlchemyError:
            log.error("Auto sync transaction failed. Outstanding leases will expire.")
    return len(seen)


def run():
    if not globally_enabled():
        log.warning("Instagram auto sync is disabled.")
        return
    interval = int(os.getenv("INSTAGRAM_AUTO_SYNC_POLL_SECONDS", "300"))
    limit = int(os.getenv("INSTAGRAM_AUTO_SYNC_BATCH_SIZE", "10"))
    stop = Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    while not stop.is_set():
        try:
            run_batch(SessionLocal, limit, interval, stop)
        except SQLAlchemyError:
            log.error("Auto sync database unavailable.")
        stop.wait(2)


if __name__ == "__main__":
    run()
