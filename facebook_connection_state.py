import hashlib
import secrets
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, exists, select, update
from sqlalchemy.orm import Session

from facebook_credentials import (
    decrypt_pending_user_access_token,
    encrypt_pending_user_access_token,
)
from facebook_oauth import backend_session_id_hash
from models import (
    BackendSessionRecord,
    FacebookOAuthConnectionState,
    FacebookOAuthPendingConnection,
)


FACEBOOK_CONNECTION_STATE_TTL_SECONDS = 600
FACEBOOK_PENDING_CONNECTION_TTL_SECONDS = 600


class FacebookConnectionStateError(Exception):
    pass


def _utc_datetime(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _is_active_backend_session(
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


def lock_active_facebook_connection_session(
    db: Session,
    internal_user_id: str,
    session_id: str,
    now: datetime | None = None,
) -> bool:
    if not internal_user_id or not session_id:
        return False
    current_time = _utc_datetime(now or datetime.now(timezone.utc))
    session_hash = backend_session_id_hash(session_id)
    session = db.scalar(
        select(BackendSessionRecord)
        .where(
            BackendSessionRecord.session_id_hash == session_hash,
            BackendSessionRecord.internal_user_id == internal_user_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return bool(
        session is not None
        and session.revoked_at is None
        and _utc_datetime(session.expires_at) > current_time
    )


def _state_hash(state: str) -> str:
    if not isinstance(state, str) or not state or len(state) > 256:
        raise FacebookConnectionStateError("Facebook connection state is invalid.")
    try:
        encoded_state = state.encode("utf-8")
    except UnicodeEncodeError:
        raise FacebookConnectionStateError(
            "Facebook connection state is invalid."
        ) from None
    return hashlib.sha256(encoded_state).hexdigest()


def create_facebook_connection_state(
    db: Session,
    internal_user_id: str,
    session_id: str,
    now: datetime | None = None,
    ttl_seconds: int = FACEBOOK_CONNECTION_STATE_TTL_SECONDS,
) -> tuple[str, FacebookOAuthConnectionState]:
    if not internal_user_id or not session_id or ttl_seconds <= 0:
        raise FacebookConnectionStateError(
            "An active backend session is required to connect a Facebook Page."
        )
    issued_at = _utc_datetime(now or datetime.now(timezone.utc))
    session_hash = backend_session_id_hash(session_id)
    if not _is_active_backend_session(db, internal_user_id, session_hash, issued_at):
        raise FacebookConnectionStateError(
            "An active backend session is required to connect a Facebook Page."
        )

    state = secrets.token_urlsafe(32)
    record = FacebookOAuthConnectionState(
        state_hash=_state_hash(state),
        internal_user_id=internal_user_id,
        session_id_hash=session_hash,
        created_at=issued_at,
        expires_at=issued_at + timedelta(seconds=ttl_seconds),
    )
    db.add(record)
    db.flush()
    return state, record


def is_facebook_connection_state_pending(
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
    except FacebookConnectionStateError:
        return False
    current_time = _utc_datetime(now or datetime.now(timezone.utc))
    session_hash = backend_session_id_hash(session_id)
    active_session = exists(
        select(1)
        .select_from(BackendSessionRecord)
        .where(
            BackendSessionRecord.session_id_hash
            == FacebookOAuthConnectionState.session_id_hash,
            BackendSessionRecord.internal_user_id
            == FacebookOAuthConnectionState.internal_user_id,
            BackendSessionRecord.revoked_at.is_(None),
            BackendSessionRecord.expires_at > current_time,
        )
    )
    return (
        db.scalar(
            select(FacebookOAuthConnectionState.state_hash).where(
                FacebookOAuthConnectionState.state_hash == hashed_state,
                FacebookOAuthConnectionState.internal_user_id == internal_user_id,
                FacebookOAuthConnectionState.session_id_hash == session_hash,
                FacebookOAuthConnectionState.consumed_at.is_(None),
                FacebookOAuthConnectionState.expires_at > current_time,
                active_session,
            )
        )
        is not None
    )


def consume_facebook_connection_state(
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
    except FacebookConnectionStateError:
        return False
    consumed_at = _utc_datetime(now or datetime.now(timezone.utc))
    session_hash = backend_session_id_hash(session_id)
    active_session = exists(
        select(1)
        .select_from(BackendSessionRecord)
        .where(
            BackendSessionRecord.session_id_hash
            == FacebookOAuthConnectionState.session_id_hash,
            BackendSessionRecord.internal_user_id
            == FacebookOAuthConnectionState.internal_user_id,
            BackendSessionRecord.revoked_at.is_(None),
            BackendSessionRecord.expires_at > consumed_at,
        )
    )
    result = db.execute(
        update(FacebookOAuthConnectionState)
        .where(
            FacebookOAuthConnectionState.state_hash == hashed_state,
            FacebookOAuthConnectionState.internal_user_id == internal_user_id,
            FacebookOAuthConnectionState.session_id_hash == session_hash,
            FacebookOAuthConnectionState.consumed_at.is_(None),
            FacebookOAuthConnectionState.expires_at > consumed_at,
            active_session,
        )
        .values(consumed_at=consumed_at)
        .execution_options(synchronize_session=False)
    )
    return result.rowcount == 1


def store_pending_facebook_connection(
    db: Session,
    state: str,
    internal_user_id: str,
    session_id: str,
    user_access_token: str,
    now: datetime | None = None,
    ttl_seconds: int = FACEBOOK_PENDING_CONNECTION_TTL_SECONDS,
) -> FacebookOAuthPendingConnection:
    if not internal_user_id or not session_id or ttl_seconds <= 0:
        raise FacebookConnectionStateError(
            "An active Facebook connection flow is required."
        )
    created_at = _utc_datetime(now or datetime.now(timezone.utc))
    hashed_state = _state_hash(state)
    session_hash = backend_session_id_hash(session_id)
    if not _is_active_backend_session(db, internal_user_id, session_hash, created_at):
        raise FacebookConnectionStateError(
            "An active Facebook connection flow is required."
        )

    state_record = db.scalar(
        select(FacebookOAuthConnectionState).where(
            FacebookOAuthConnectionState.state_hash == hashed_state,
            FacebookOAuthConnectionState.internal_user_id == internal_user_id,
            FacebookOAuthConnectionState.session_id_hash == session_hash,
            FacebookOAuthConnectionState.consumed_at.is_not(None),
            FacebookOAuthConnectionState.expires_at > created_at,
        )
    )
    if state_record is None:
        raise FacebookConnectionStateError(
            "An active Facebook connection flow is required."
        )
    session_record = db.get(BackendSessionRecord, session_hash)
    if (
        session_record is None
        or session_record.internal_user_id != internal_user_id
        or session_record.revoked_at is not None
        or _utc_datetime(session_record.expires_at) <= created_at
    ):
        raise FacebookConnectionStateError(
            "An active Facebook connection flow is required."
        )

    encrypted_token, key_version = encrypt_pending_user_access_token(
        user_access_token,
        internal_user_id,
        session_hash,
        hashed_state,
    )
    expires_at = min(
        created_at + timedelta(seconds=ttl_seconds),
        _utc_datetime(state_record.expires_at),
        _utc_datetime(session_record.expires_at),
    )
    pending = FacebookOAuthPendingConnection(
        state_hash=hashed_state,
        internal_user_id=internal_user_id,
        session_id_hash=session_hash,
        encrypted_user_access_token=encrypted_token,
        encryption_key_version=key_version,
        created_at=created_at,
        expires_at=expires_at,
    )
    db.add(pending)
    db.flush()
    return pending


def get_pending_facebook_user_access_token(
    db: Session,
    state: str,
    internal_user_id: str,
    session_id: str,
    now: datetime | None = None,
) -> str | None:
    if not internal_user_id or not session_id:
        return None
    try:
        hashed_state = _state_hash(state)
    except FacebookConnectionStateError:
        return None
    current_time = _utc_datetime(now or datetime.now(timezone.utc))
    session_hash = backend_session_id_hash(session_id)
    if not _is_active_backend_session(
        db,
        internal_user_id,
        session_hash,
        current_time,
    ):
        return None

    pending = db.scalar(
        select(FacebookOAuthPendingConnection).where(
            FacebookOAuthPendingConnection.state_hash == hashed_state,
            FacebookOAuthPendingConnection.internal_user_id == internal_user_id,
            FacebookOAuthPendingConnection.session_id_hash == session_hash,
            FacebookOAuthPendingConnection.expires_at > current_time,
        )
    )
    if pending is None:
        return None
    return decrypt_pending_user_access_token(
        pending.encrypted_user_access_token,
        pending.internal_user_id,
        pending.session_id_hash,
        pending.state_hash,
        pending.encryption_key_version,
    )


def consume_pending_facebook_connection(
    db: Session,
    state: str,
    internal_user_id: str,
    session_id: str,
    now: datetime | None = None,
) -> str | None:
    if not internal_user_id or not session_id:
        return None
    try:
        hashed_state = _state_hash(state)
    except FacebookConnectionStateError:
        return None
    consumed_at = _utc_datetime(now or datetime.now(timezone.utc))
    session_hash = backend_session_id_hash(session_id)
    active_session = exists(
        select(1)
        .select_from(BackendSessionRecord)
        .where(
            BackendSessionRecord.session_id_hash
            == FacebookOAuthPendingConnection.session_id_hash,
            BackendSessionRecord.internal_user_id
            == FacebookOAuthPendingConnection.internal_user_id,
            BackendSessionRecord.revoked_at.is_(None),
            BackendSessionRecord.expires_at > consumed_at,
        )
    )
    consumed_state = exists(
        select(1)
        .select_from(FacebookOAuthConnectionState)
        .where(
            FacebookOAuthConnectionState.state_hash
            == FacebookOAuthPendingConnection.state_hash,
            FacebookOAuthConnectionState.internal_user_id
            == FacebookOAuthPendingConnection.internal_user_id,
            FacebookOAuthConnectionState.session_id_hash
            == FacebookOAuthPendingConnection.session_id_hash,
            FacebookOAuthConnectionState.consumed_at.is_not(None),
            FacebookOAuthConnectionState.expires_at > consumed_at,
        )
    )
    row = (
        db.execute(
            delete(FacebookOAuthPendingConnection)
            .where(
                FacebookOAuthPendingConnection.state_hash == hashed_state,
                FacebookOAuthPendingConnection.internal_user_id
                == internal_user_id,
                FacebookOAuthPendingConnection.session_id_hash == session_hash,
                FacebookOAuthPendingConnection.expires_at > consumed_at,
                active_session,
                consumed_state,
            )
            .returning(
                FacebookOAuthPendingConnection.encrypted_user_access_token,
                FacebookOAuthPendingConnection.encryption_key_version,
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        return None
    return decrypt_pending_user_access_token(
        row["encrypted_user_access_token"],
        internal_user_id,
        session_hash,
        hashed_state,
        row["encryption_key_version"],
    )


def discard_pending_facebook_connection(
    db: Session,
    state: str,
    internal_user_id: str,
    session_id: str,
) -> bool:
    if not internal_user_id or not session_id:
        return False
    try:
        hashed_state = _state_hash(state)
    except FacebookConnectionStateError:
        return False
    result = db.execute(
        delete(FacebookOAuthPendingConnection).where(
            FacebookOAuthPendingConnection.state_hash == hashed_state,
            FacebookOAuthPendingConnection.internal_user_id == internal_user_id,
            FacebookOAuthPendingConnection.session_id_hash
            == backend_session_id_hash(session_id),
        )
    )
    return result.rowcount == 1


def cleanup_facebook_connection_flows(
    db: Session,
    now: datetime | None = None,
) -> tuple[int, int]:
    current_time = _utc_datetime(now or datetime.now(timezone.utc))
    active_state_session = exists(
        select(1)
        .select_from(BackendSessionRecord)
        .where(
            BackendSessionRecord.session_id_hash
            == FacebookOAuthConnectionState.session_id_hash,
            BackendSessionRecord.internal_user_id
            == FacebookOAuthConnectionState.internal_user_id,
            BackendSessionRecord.revoked_at.is_(None),
            BackendSessionRecord.expires_at > current_time,
        )
    )
    live_state = exists(
        select(1)
        .select_from(FacebookOAuthConnectionState)
        .where(
            FacebookOAuthConnectionState.state_hash
            == FacebookOAuthPendingConnection.state_hash,
            FacebookOAuthConnectionState.internal_user_id
            == FacebookOAuthPendingConnection.internal_user_id,
            FacebookOAuthConnectionState.session_id_hash
            == FacebookOAuthPendingConnection.session_id_hash,
            FacebookOAuthConnectionState.consumed_at.is_not(None),
            FacebookOAuthConnectionState.expires_at > current_time,
            exists(
                select(1)
                .select_from(BackendSessionRecord)
                .where(
                    BackendSessionRecord.session_id_hash
                    == FacebookOAuthConnectionState.session_id_hash,
                    BackendSessionRecord.internal_user_id
                    == FacebookOAuthConnectionState.internal_user_id,
                    BackendSessionRecord.revoked_at.is_(None),
                    BackendSessionRecord.expires_at > current_time,
                )
            ),
        )
    )
    pending_result = db.execute(
        delete(FacebookOAuthPendingConnection).where(
            (FacebookOAuthPendingConnection.expires_at <= current_time)
            | ~live_state
        )
        .execution_options(synchronize_session=False)
    )
    state_result = db.execute(
        delete(FacebookOAuthConnectionState)
        .where(
            (FacebookOAuthConnectionState.expires_at <= current_time)
            | ~active_state_session
        )
        .execution_options(synchronize_session=False)
    )
    return pending_result.rowcount, state_result.rowcount
