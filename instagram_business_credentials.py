from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal, Sequence
from uuid import uuid4

from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session, aliased

from instagram_credentials import (
    ENCRYPTION_KEY_VERSION,
    _validate_account_id,
    decrypt_instagram_business_connection_token,
    encrypt_instagram_business_connection_token,
)
from instagram_oauth import INSTAGRAM_REQUIRED_PERMISSIONS
from models import (
    InstagramAccountCredential,
    InstagramBusinessConnection,
    InstagramBusinessConnectionPermission,
)


class InstagramBusinessCredentialError(Exception):
    pass


class InstagramBusinessConnectionConflict(InstagramBusinessCredentialError):
    pass


class InstagramBusinessConnectionConcurrencyError(InstagramBusinessCredentialError):
    pass


@dataclass(frozen=True)
class InstagramBusinessAccount:
    instagram_user_id: str
    username: str | None = None
    account_type: str | None = None


def _utc_datetime(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _normalize_permissions(values: Sequence[str], label: str) -> set[str]:
    if isinstance(values, (str, bytes)):
        raise ValueError("{} must be a sequence of permission names.".format(label))
    normalized = set()
    for value in values:
        if (
            not isinstance(value, str)
            or not value.strip()
            or len(value.strip()) > 128
            or any(ord(character) < 32 for character in value)
        ):
            raise ValueError("{} contains an invalid permission.".format(label))
        normalized.add(value.strip())
    return normalized


def _validate_expiry(
    token_expiry_kind: str,
    token_expires_at: datetime | None,
    now: datetime,
) -> datetime | None:
    if token_expiry_kind == "never":
        if token_expires_at is not None:
            raise ValueError(
                "A non-expiring token cannot have an expiration timestamp."
            )
        return None
    if token_expiry_kind != "finite" or token_expires_at is None:
        raise ValueError(
            "Token expiry must be explicitly classified as never or finite."
        )
    normalized_expiry = _utc_datetime(token_expires_at)
    if normalized_expiry <= now:
        raise ValueError("An active Instagram token must not already be expired.")
    return normalized_expiry


def _normalize_accounts(
    accounts: Sequence[InstagramBusinessAccount],
) -> list[InstagramBusinessAccount]:
    if isinstance(accounts, (str, bytes)) or not accounts:
        raise ValueError("At least one Instagram business account is required.")
    normalized = []
    seen = set()
    for account in accounts:
        if not isinstance(account, InstagramBusinessAccount):
            raise ValueError(
                "Instagram business accounts must use InstagramBusinessAccount."
            )
        instagram_user_id = _validate_account_id(
            account.instagram_user_id,
            "Instagram account ID",
        )
        if instagram_user_id in seen:
            raise ValueError("An Instagram account was supplied more than once.")
        seen.add(instagram_user_id)

        username = account.username
        if username is not None:
            username = _validate_account_id(
                username,
                "Instagram username",
            )
        account_type = account.account_type
        if account_type is not None:
            account_type = _validate_account_id(
                account_type,
                "Instagram account type",
                max_length=32,
            )
        normalized.append(
            InstagramBusinessAccount(
                instagram_user_id=instagram_user_id,
                username=username,
                account_type=account_type,
            )
        )
    return normalized


def _business_connection_for_owner(
    db: Session,
    internal_user_id: str,
    business_connection_id: str,
    *,
    for_update: bool = False,
) -> InstagramBusinessConnection | None:
    statement = select(InstagramBusinessConnection).where(
        InstagramBusinessConnection.id == business_connection_id,
        InstagramBusinessConnection.internal_user_id == internal_user_id,
    )
    if for_update:
        statement = statement.with_for_update()
    return db.scalar(statement)


def _connection_insert(db: Session):
    dialect = db.get_bind().dialect.name
    if dialect == "postgresql":
        return postgresql_insert(InstagramBusinessConnection)
    if dialect == "sqlite":
        return sqlite_insert(InstagramBusinessConnection)
    raise InstagramBusinessCredentialError(
        "Instagram business credentials require PostgreSQL or SQLite."
    )


def _store_requested_and_granted_permissions(
    db: Session,
    internal_user_id: str,
    business_connection_id: str,
    requested_permissions: set[str],
    verified_granted_permissions: set[str],
    now: datetime,
) -> None:
    db.execute(
        delete(InstagramBusinessConnectionPermission).where(
            InstagramBusinessConnectionPermission.business_connection_id
            == business_connection_id,
            InstagramBusinessConnectionPermission.internal_user_id
            == internal_user_id,
        )
    )
    db.add_all(
        InstagramBusinessConnectionPermission(
            business_connection_id=business_connection_id,
            internal_user_id=internal_user_id,
            permission=permission,
            requested_at=now,
            verified_granted_at=(
                now if permission in verified_granted_permissions else None
            ),
        )
        for permission in sorted(requested_permissions)
    )


def _store_account_associations(
    db: Session,
    internal_user_id: str,
    business_connection_id: str,
    accounts: list[InstagramBusinessAccount],
    explicitly_reactivate_account_ids: set[str],
) -> None:
    account_ids = [account.instagram_user_id for account in accounts]
    existing_rows = db.scalars(
        select(InstagramAccountCredential)
        .where(
            InstagramAccountCredential.internal_user_id == internal_user_id,
            InstagramAccountCredential.instagram_user_id.in_(account_ids),
        )
        .with_for_update()
    ).all()
    existing_by_id = {
        credential.instagram_user_id: credential for credential in existing_rows
    }

    for account in accounts:
        credential = existing_by_id.get(account.instagram_user_id)
        if credential is None:
            db.add(
                InstagramAccountCredential(
                    internal_user_id=internal_user_id,
                    business_connection_id=business_connection_id,
                    instagram_user_id=account.instagram_user_id,
                    instagram_username=account.username,
                    account_type=account.account_type,
                    encrypted_access_token=None,
                    token_expires_at=None,
                    granted_permissions=[],
                    encryption_key_version=ENCRYPTION_KEY_VERSION,
                    is_active=True,
                )
            )
            continue

        if (
            credential.business_connection_id is not None
            and credential.business_connection_id != business_connection_id
        ):
            raise InstagramBusinessConnectionConflict(
                "The Instagram account is already associated with another business connection."
            )

        credential.business_connection_id = business_connection_id
        credential.instagram_username = account.username
        credential.account_type = account.account_type
        if (
            not credential.is_active
            and account.instagram_user_id in explicitly_reactivate_account_ids
        ):
            credential.is_active = True
            credential.account_disconnected_at = None


def store_instagram_business_connection(
    db: Session,
    internal_user_id: str,
    client_business_id: str,
    config_id: str,
    access_token: str,
    accounts: Sequence[InstagramBusinessAccount],
    requested_permissions: Sequence[str],
    verified_granted_permissions: Sequence[str],
    token_expiry_kind: Literal["never", "finite"] | str,
    token_expires_at: datetime | None = None,
    expected_token_version: int | None = None,
    explicitly_reactivate_account_ids: Sequence[str] = (),
    now: datetime | None = None,
) -> InstagramBusinessConnection:
    internal_user_id = _validate_account_id(
        internal_user_id,
        "Internal user ID",
        max_length=36,
    )
    client_business_id = _validate_account_id(
        client_business_id,
        "Client business ID",
    )
    config_id = _validate_account_id(config_id, "Configuration ID")
    if not isinstance(access_token, str) or not access_token:
        raise ValueError("A non-empty Instagram system-user token is required.")

    current_time = _utc_datetime(now or datetime.now(timezone.utc))
    normalized_expiry = _validate_expiry(
        token_expiry_kind,
        token_expires_at,
        current_time,
    )
    normalized_accounts = _normalize_accounts(accounts)
    requested = _normalize_permissions(
        requested_permissions,
        "Requested permissions",
    )
    granted = _normalize_permissions(
        verified_granted_permissions,
        "Verified granted permissions",
    )
    if not requested:
        raise ValueError("At least one requested permission is required.")
    if not granted.issubset(requested):
        raise ValueError(
            "Verified granted permissions must be a subset of requested permissions."
        )
    reactivation_ids = {
        _validate_account_id(value, "Instagram account ID")
        for value in explicitly_reactivate_account_ids
    }
    if not reactivation_ids.issubset(
        {account.instagram_user_id for account in normalized_accounts}
    ):
        raise ValueError(
            "Only supplied Instagram accounts can be explicitly reactivated."
        )

    with db.begin_nested():
        existing = db.scalar(
            select(InstagramBusinessConnection)
            .where(
                InstagramBusinessConnection.internal_user_id == internal_user_id,
                InstagramBusinessConnection.client_business_id
                == client_business_id,
                InstagramBusinessConnection.config_id == config_id,
            )
            .with_for_update()
        )

        if existing is None:
            connection_id = str(uuid4())
            encrypted_token, key_version = (
                encrypt_instagram_business_connection_token(
                    access_token,
                    internal_user_id,
                    connection_id,
                )
            )
            statement = _connection_insert(db).values(
                id=connection_id,
                internal_user_id=internal_user_id,
                client_business_id=client_business_id,
                config_id=config_id,
                encrypted_system_user_token=encrypted_token,
                encryption_key_version=key_version,
                token_expiry_kind=token_expiry_kind,
                token_expires_at=normalized_expiry,
                token_version=1,
                connection_status="active",
                created_at=current_time,
                updated_at=current_time,
            )
            result = statement.on_conflict_do_nothing(
                index_elements=[
                    "internal_user_id",
                    "client_business_id",
                    "config_id",
                ]
            ).returning(InstagramBusinessConnection.id)
            inserted_connection_id = db.execute(
                result
            ).scalar_one_or_none()

            if inserted_connection_id is not None:
                connection_id_for_update = inserted_connection_id
                next_token_version = 1
            else:
                existing = db.scalar(
                    select(InstagramBusinessConnection)
                    .where(
                        InstagramBusinessConnection.internal_user_id
                        == internal_user_id,
                        InstagramBusinessConnection.client_business_id
                        == client_business_id,
                        InstagramBusinessConnection.config_id == config_id,
                    )
                    .with_for_update()
                )
                if existing is None:
                    raise InstagramBusinessCredentialError(
                        "Instagram business connection could not be stored."
                    )
                if expected_token_version != existing.token_version:
                    raise InstagramBusinessConnectionConcurrencyError(
                        "Instagram business connection changed during reconnection."
                    )
                connection_id_for_update = existing.id
                encrypted_token, key_version = (
                    encrypt_instagram_business_connection_token(
                        access_token,
                        internal_user_id,
                        connection_id_for_update,
                    )
                )
                update_result = db.execute(
                    update(InstagramBusinessConnection)
                    .where(
                        InstagramBusinessConnection.id
                        == connection_id_for_update,
                        InstagramBusinessConnection.internal_user_id
                        == internal_user_id,
                        InstagramBusinessConnection.token_version
                        == expected_token_version,
                    )
                    .values(
                        encrypted_system_user_token=encrypted_token,
                        encryption_key_version=key_version,
                        token_expiry_kind=token_expiry_kind,
                        token_expires_at=normalized_expiry,
                        token_version=InstagramBusinessConnection.token_version + 1,
                        connection_status="active",
                        updated_at=current_time,
                    )
                    .execution_options(synchronize_session=False)
                )
                if update_result.rowcount != 1:
                    raise InstagramBusinessConnectionConcurrencyError(
                        "Instagram business connection changed during reconnection."
                    )
                next_token_version = expected_token_version + 1
        else:
            if expected_token_version != existing.token_version:
                raise InstagramBusinessConnectionConcurrencyError(
                    "Instagram business connection changed during reconnection."
                )
            connection_id_for_update = existing.id
            encrypted_token, key_version = (
                encrypt_instagram_business_connection_token(
                    access_token,
                    internal_user_id,
                    connection_id_for_update,
                )
            )
            update_result = db.execute(
                update(InstagramBusinessConnection)
                .where(
                    InstagramBusinessConnection.id == connection_id_for_update,
                    InstagramBusinessConnection.internal_user_id
                    == internal_user_id,
                    InstagramBusinessConnection.token_version
                    == expected_token_version,
                )
                .values(
                    encrypted_system_user_token=encrypted_token,
                    encryption_key_version=key_version,
                    token_expiry_kind=token_expiry_kind,
                    token_expires_at=normalized_expiry,
                    token_version=InstagramBusinessConnection.token_version + 1,
                    connection_status="active",
                    updated_at=current_time,
                )
                .execution_options(synchronize_session=False)
            )
            if update_result.rowcount != 1:
                raise InstagramBusinessConnectionConcurrencyError(
                    "Instagram business connection changed during reconnection."
                )
            next_token_version = expected_token_version + 1

        connection = db.scalar(
            select(InstagramBusinessConnection)
            .where(
                InstagramBusinessConnection.id == connection_id_for_update,
                InstagramBusinessConnection.internal_user_id == internal_user_id,
            )
            .execution_options(populate_existing=True)
        )
        if connection is None or connection.token_version != next_token_version:
            raise InstagramBusinessCredentialError(
                "Instagram business connection could not be loaded."
            )

        _store_account_associations(
            db,
            internal_user_id,
            connection.id,
            normalized_accounts,
            reactivation_ids,
        )
        _store_requested_and_granted_permissions(
            db,
            internal_user_id,
            connection.id,
            requested,
            granted,
            current_time,
        )
        db.flush()
    return connection


def replace_instagram_business_connection_token(
    db: Session,
    internal_user_id: str,
    business_connection_id: str,
    access_token: str,
    token_expiry_kind: Literal["never", "finite"] | str,
    token_expires_at: datetime | None,
    expected_token_version: int,
    now: datetime | None = None,
) -> InstagramBusinessConnection:
    internal_user_id = _validate_account_id(
        internal_user_id,
        "Internal user ID",
        max_length=36,
    )
    business_connection_id = _validate_account_id(
        business_connection_id,
        "Business connection ID",
        max_length=36,
    )
    if not isinstance(access_token, str) or not access_token:
        raise ValueError("A non-empty Instagram system-user token is required.")
    if (
        isinstance(expected_token_version, bool)
        or not isinstance(expected_token_version, int)
        or expected_token_version <= 0
    ):
        raise ValueError("A positive expected token version is required.")
    current_time = _utc_datetime(now or datetime.now(timezone.utc))
    normalized_expiry = _validate_expiry(
        token_expiry_kind,
        token_expires_at,
        current_time,
    )

    with db.begin_nested():
        connection = _business_connection_for_owner(
            db,
            internal_user_id,
            business_connection_id,
            for_update=True,
        )
        if connection is None or connection.connection_status != "active":
            raise InstagramBusinessCredentialError(
                "An active Instagram business connection is required."
            )
        if connection.token_version != expected_token_version:
            raise InstagramBusinessConnectionConcurrencyError(
                "Instagram business connection changed during token replacement."
            )

        encrypted_token, key_version = (
            encrypt_instagram_business_connection_token(
                access_token,
                internal_user_id,
                business_connection_id,
            )
        )
        result = db.execute(
            update(InstagramBusinessConnection)
            .where(
                InstagramBusinessConnection.id == business_connection_id,
                InstagramBusinessConnection.internal_user_id == internal_user_id,
                InstagramBusinessConnection.connection_status == "active",
                InstagramBusinessConnection.token_version
                == expected_token_version,
            )
            .values(
                encrypted_system_user_token=encrypted_token,
                encryption_key_version=key_version,
                token_expiry_kind=token_expiry_kind,
                token_expires_at=normalized_expiry,
                token_version=InstagramBusinessConnection.token_version + 1,
                updated_at=current_time,
            )
            .execution_options(synchronize_session=False)
        )
        if result.rowcount != 1:
            raise InstagramBusinessConnectionConcurrencyError(
                "Instagram business connection changed during token replacement."
            )
        connection.encrypted_system_user_token = encrypted_token
        connection.encryption_key_version = key_version
        connection.token_expiry_kind = token_expiry_kind
        connection.token_expires_at = normalized_expiry
        connection.token_version += 1
        connection.updated_at = current_time
        db.flush()
    return connection


def instagram_publishing_binding(
    db: Session, internal_user_id: str, instagram_account_id: str
) -> tuple[str, datetime, str, int] | None:
    """Snapshot the rows already locked by get_instagram_publishing_token."""
    account = InstagramAccountCredential
    connection = InstagramBusinessConnection
    row = db.execute(
        select(account.id, account.updated_at, connection.id, connection.token_version)
        .join_from(
            account, connection,
            (connection.id == account.business_connection_id)
            & (connection.internal_user_id == account.internal_user_id),
        )
        .where(
            account.internal_user_id == internal_user_id,
            account.instagram_user_id == instagram_account_id,
            account.is_active.is_(True),
            connection.connection_status == "active",
        )
    ).one_or_none()
    return tuple(row) if row else None


def get_instagram_publishing_token(
    db: Session,
    internal_user_id: str,
    instagram_account_id: str,
    now: datetime | None = None,
) -> str | None:
    """Resolve only explicitly targeted business accounts with verified grants."""
    if (
        not isinstance(internal_user_id, str)
        or not 1 <= len(internal_user_id) <= 36
        or not internal_user_id.isprintable()
        or any(char.isspace() for char in internal_user_id)
        or not isinstance(instagram_account_id, str)
        or not 1 <= len(instagram_account_id) <= 64
        or not instagram_account_id.isascii()
        or not instagram_account_id.isdecimal()
    ):
        return None
    token = get_instagram_business_connection_token(
        db, internal_user_id, instagram_account_id, now, require_publishing=True
    )
    if not token or not token.isprintable() or any(char.isspace() for char in token):
        return None
    return token


def get_instagram_business_connection_token(
    db: Session,
    internal_user_id: str,
    instagram_user_id: str,
    now: datetime | None = None,
    *,
    require_publishing: bool = False,
) -> str | None:
    if not internal_user_id or not instagram_user_id:
        return None
    current_time = _utc_datetime(now or datetime.now(timezone.utc))
    # Read scalar values, never potentially stale ORM instances after token rotation.
    connection = InstagramBusinessConnection
    query = (
        select(
            connection.encrypted_system_user_token,
            connection.internal_user_id,
            connection.id,
            connection.encryption_key_version,
            connection.token_version,
            connection.token_expires_at,
        )
        .join_from(
            InstagramAccountCredential,
            InstagramBusinessConnection,
            (InstagramBusinessConnection.id
             == InstagramAccountCredential.business_connection_id)
            & (InstagramBusinessConnection.internal_user_id
               == InstagramAccountCredential.internal_user_id),
        )
        .where(
            InstagramAccountCredential.internal_user_id == internal_user_id,
            InstagramAccountCredential.instagram_user_id == instagram_user_id,
            InstagramAccountCredential.is_active.is_(True),
            InstagramBusinessConnection.connection_status == "active",
            InstagramBusinessConnection.encrypted_system_user_token.is_not(None),
            (
                ((connection.token_expiry_kind == "never")
                 & connection.token_expires_at.is_(None))
                | (
                    (InstagramBusinessConnection.token_expiry_kind == "finite")
                    & (
                        InstagramBusinessConnection.token_expires_at
                        > current_time
                    )
                )
            ),
        )
    )
    if require_publishing:
        # One statement binds every grant to the exact row/version supplying
        # the ciphertext. Keep the account, connection and grants locked until
        # the caller completes its transaction.
        for name in INSTAGRAM_REQUIRED_PERMISSIONS:
            grant = aliased(InstagramBusinessConnectionPermission)
            query = query.join_from(
                connection,
                grant,
                (grant.business_connection_id == connection.id)
                & (grant.internal_user_id == connection.internal_user_id)
                & (grant.permission == name)
                & grant.verified_granted_at.is_not(None),
            )
        query = query.where(connection.token_version > 0).with_for_update(read=True)
    row = db.execute(query).one_or_none()
    if row is None:
        return None
    # A lock wait may have outlasted a finite token.
    if require_publishing and row.token_expires_at is not None:
        if _utc_datetime(row.token_expires_at) <= _utc_datetime(now or datetime.now(timezone.utc)):
            return None
    return decrypt_instagram_business_connection_token(
        row.encrypted_system_user_token,
        row.internal_user_id,
        row.id,
        row.encryption_key_version,
    )


def _transition_business_connection(
    db: Session,
    internal_user_id: str,
    business_connection_id: str,
    target_status: Literal["disconnected", "revoked"],
    now: datetime,
) -> bool:
    with db.begin_nested():
        connection = _business_connection_for_owner(
            db,
            internal_user_id,
            business_connection_id,
            for_update=True,
        )
        if connection is None or connection.connection_status != "active":
            return False
        values = {
            "encrypted_system_user_token": None,
            "connection_status": target_status,
            "token_version": InstagramBusinessConnection.token_version + 1,
            "updated_at": now,
        }
        if target_status == "disconnected":
            values["last_disconnected_at"] = now
        else:
            values["last_revoked_at"] = now

        result = db.execute(
            update(InstagramBusinessConnection)
            .where(
                InstagramBusinessConnection.id == business_connection_id,
                InstagramBusinessConnection.internal_user_id == internal_user_id,
                InstagramBusinessConnection.connection_status == "active",
                InstagramBusinessConnection.token_version
                == connection.token_version,
            )
            .values(**values)
            .execution_options(synchronize_session=False)
        )
        if result.rowcount != 1:
            raise InstagramBusinessConnectionConcurrencyError(
                "Instagram business connection changed during disconnection."
            )
        connection.encrypted_system_user_token = None
        connection.connection_status = target_status
        connection.token_version += 1
        connection.updated_at = now
        if target_status == "disconnected":
            connection.last_disconnected_at = now
        else:
            connection.last_revoked_at = now
        db.flush()
    return True


def disconnect_instagram_business_connection(
    db: Session,
    internal_user_id: str,
    business_connection_id: str,
    now: datetime | None = None,
) -> bool:
    current_time = _utc_datetime(now or datetime.now(timezone.utc))
    return _transition_business_connection(
        db,
        internal_user_id,
        business_connection_id,
        "disconnected",
        current_time,
    )


def revoke_instagram_business_connection(
    db: Session,
    internal_user_id: str,
    business_connection_id: str,
    now: datetime | None = None,
) -> bool:
    current_time = _utc_datetime(now or datetime.now(timezone.utc))
    return _transition_business_connection(
        db,
        internal_user_id,
        business_connection_id,
        "revoked",
        current_time,
    )


def disconnect_instagram_business_account(
    db: Session,
    internal_user_id: str,
    instagram_user_id: str,
    now: datetime | None = None,
) -> bool:
    current_time = _utc_datetime(now or datetime.now(timezone.utc))
    internal_user_id = _validate_account_id(
        internal_user_id,
        "Internal user ID",
        max_length=36,
    )
    instagram_user_id = _validate_account_id(
        instagram_user_id,
        "Instagram account ID",
    )
    with db.begin_nested():
        account = db.scalar(
            select(InstagramAccountCredential)
            .where(
                InstagramAccountCredential.internal_user_id == internal_user_id,
                InstagramAccountCredential.instagram_user_id == instagram_user_id,
            )
            .with_for_update()
        )
        if (
            account is None
            or account.business_connection_id is None
            or not account.is_active
        ):
            return False
        business_connection_id = account.business_connection_id
        account.is_active = False
        account.account_disconnected_at = current_time
        account.encrypted_access_token = None
        account.token_expires_at = None
        account.granted_permissions = []
        account.updated_at = current_time
        db.flush()

        remaining_active_accounts = db.scalar(
            select(InstagramAccountCredential.id)
            .where(
                InstagramAccountCredential.internal_user_id == internal_user_id,
                InstagramAccountCredential.business_connection_id
                == business_connection_id,
                InstagramAccountCredential.is_active.is_(True),
            )
            .limit(1)
        )
        if remaining_active_accounts is None:
            _transition_business_connection(
                db,
                internal_user_id,
                business_connection_id,
                "disconnected",
                current_time,
            )
    return True
