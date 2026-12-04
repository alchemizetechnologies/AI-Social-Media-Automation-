import hashlib
import secrets
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, exists, select, update
from sqlalchemy.orm import Session

from facebook_oauth import backend_session_id_hash
from models import BackendSessionRecord, InstagramOAuthConnectionState


INSTAGRAM_CONNECTION_STATE_TTL_SECONDS = 600


class InstagramConnectionStateError(Exception):
    pass


def _utc_datetime(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _state_hash(state: str) -> str:
    if not isinstance(state, str) or not state or len(state) > 256:
        raise InstagramConnectionStateError(
            "Instagram connection state is invalid."
        )
    try:
        encoded_state = state.encode("utf-8")
    except UnicodeEncodeError:
        raise InstagramConnectionStateError(
            "Instagram connection state is invalid."
        ) from None
    return hashlib.sha256(encoded_state).hexdigest()


def _active_backend_session(
    db: Session,
    internal_user_id: str,
    session_hash: str,
    now: datetime,
) -> bool:
    session = db.get(BackendSessionRecord, session_hash)
    if (
        session is None
        or session.internal_user_id != internal_user_id
        or session.revoked_at is not None
    ):
        return False
    return _utc_datetime(session.expires_at) > now


def create_instagram_connection_state(
    db: Session,
    internal_user_id: str,
    session_id: str,
    now: datetime | None = None,
    ttl_seconds: int = INSTAGRAM_CONNECTION_STATE_TTL_SECONDS,
) -> tuple[str, InstagramOAuthConnectionState]:
    if not internal_user_id or not session_id or ttl_seconds <= 0:
        raise InstagramConnectionStateError(
            "An active backend session is required to connect an Instagram account."
        )
    issued_at = _utc_datetime(now or datetime.now(timezone.utc))
    session_hash = backend_session_id_hash(session_id)
    if not _active_backend_session(
        db,
        internal_user_id,
        session_hash,
        issued_at,
    ):
        raise InstagramConnectionStateError(
            "An active backend session is required to connect an Instagram account."
        )

    state = secrets.token_urlsafe(32)
    record = InstagramOAuthConnectionState(
        state_hash=_state_hash(state),
        internal_user_id=internal_user_id,
        session_id_hash=session_hash,
        created_at=issued_at,
        expires_at=issued_at + timedelta(seconds=ttl_seconds),
    )
    db.add(record)
    db.flush()
    return state, record


def is_instagram_connection_state_pending(
    db: Session,
    state: str,
    internal_user_id: str,
    session_id: str,
    now: datetime | None = None,
) -> bool:
    if not internal_user_id or not session_id:
        return False
    try:
        hashed_state = _state_hash(state)
    except InstagramConnectionStateError:
        return False

    current_time = _utc_datetime(now or datetime.now(timezone.utc))
    session_hash = backend_session_id_hash(session_id)
    active_session = exists(
        select(1)
        .select_from(BackendSessionRecord)
        .where(
            BackendSessionRecord.session_id_hash
            == InstagramOAuthConnectionState.session_id_hash,
            BackendSessionRecord.internal_user_id
            == InstagramOAuthConnectionState.internal_user_id,
            BackendSessionRecord.revoked_at.is_(None),
            BackendSessionRecord.expires_at > current_time,
        )
    )
    return (
        db.scalar(
            select(InstagramOAuthConnectionState.state_hash).where(
                InstagramOAuthConnectionState.state_hash == hashed_state,
                InstagramOAuthConnectionState.internal_user_id == internal_user_id,
                InstagramOAuthConnectionState.session_id_hash == session_hash,
                InstagramOAuthConnectionState.consumed_at.is_(None),
                InstagramOAuthConnectionState.expires_at > current_time,
                active_session,
            )
        )
        is not None
    )


def consume_instagram_connection_state(
    db: Session,
    state: str,
    internal_user_id: str,
    session_id: str,
    now: datetime | None = None,
) -> bool:
    if not internal_user_id or not session_id:
        return False
    try:
        hashed_state = _state_hash(state)
    except InstagramConnectionStateError:
        return False

    consumed_at = _utc_datetime(now or datetime.now(timezone.utc))
    session_hash = backend_session_id_hash(session_id)
    active_session = exists(
        select(1)
        .select_from(BackendSessionRecord)
        .where(
            BackendSessionRecord.session_id_hash
            == InstagramOAuthConnectionState.session_id_hash,
            BackendSessionRecord.internal_user_id
            == InstagramOAuthConnectionState.internal_user_id,
            BackendSessionRecord.revoked_at.is_(None),
            BackendSessionRecord.expires_at > consumed_at,
        )
    )
    result = db.execute(
        update(InstagramOAuthConnectionState)
        .where(
            InstagramOAuthConnectionState.state_hash == hashed_state,
            InstagramOAuthConnectionState.internal_user_id == internal_user_id,
            InstagramOAuthConnectionState.session_id_hash == session_hash,
            InstagramOAuthConnectionState.consumed_at.is_(None),
            InstagramOAuthConnectionState.expires_at > consumed_at,
            active_session,
        )
        .values(consumed_at=consumed_at)
        .execution_options(synchronize_session=False)
    )
    return result.rowcount == 1


def cleanup_instagram_connection_states(
    db: Session,
    now: datetime | None = None,
) -> int:
    current_time = _utc_datetime(now or datetime.now(timezone.utc))
    active_session = exists(
        select(1)
        .select_from(BackendSessionRecord)
        .where(
            BackendSessionRecord.session_id_hash
            == InstagramOAuthConnectionState.session_id_hash,
            BackendSessionRecord.internal_user_id
            == InstagramOAuthConnectionState.internal_user_id,
            BackendSessionRecord.revoked_at.is_(None),
            BackendSessionRecord.expires_at > current_time,
        )
    )
    result = db.execute(
        delete(InstagramOAuthConnectionState)
        .where(
            (InstagramOAuthConnectionState.expires_at <= current_time)
            | ~active_session
        )
        .execution_options(synchronize_session=False)
    )
    return result.rowcount
