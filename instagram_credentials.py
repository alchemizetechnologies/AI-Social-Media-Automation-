import base64
import binascii
import os
import secrets
from datetime import datetime, timezone
from uuid import uuid4

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from models import InstagramAccountCredential


ENCRYPTION_KEY_ENV = "INSTAGRAM_ACCOUNT_TOKEN_ENCRYPTION_KEY"
ENCRYPTION_KEY_VERSION = 1
AES_GCM_NONCE_SIZE = 12
AES_GCM_TAG_SIZE = 16


class InstagramCredentialError(Exception):
    pass


class InstagramCredentialConfigurationError(InstagramCredentialError):
    pass


class InstagramCredentialDecryptionError(InstagramCredentialError):
    pass


def _encryption_key() -> bytes:
    encoded_key = os.getenv(ENCRYPTION_KEY_ENV, "").strip()
    if not encoded_key:
        raise InstagramCredentialConfigurationError(
            "Instagram account credential encryption is not configured."
        )
    try:
        key = base64.b64decode(
            encoded_key.encode("ascii"),
            altchars=b"-_",
            validate=True,
        )
    except (UnicodeEncodeError, binascii.Error, ValueError):
        raise InstagramCredentialConfigurationError(
            "Instagram account credential encryption is misconfigured."
        ) from None
    if len(key) != 32:
        raise InstagramCredentialConfigurationError(
            "Instagram account credential encryption is misconfigured."
        )
    return key


def validate_instagram_access_token_encryption_configuration() -> None:
    _encryption_key()


def _associated_data(
    internal_user_id: str,
    instagram_user_id: str,
    key_version: int,
) -> bytes:
    if (
        not internal_user_id
        or "\x00" in internal_user_id
        or not instagram_user_id
        or "\x00" in instagram_user_id
    ):
        raise ValueError("Internal user ID and Instagram account ID are required.")
    return "\x00".join(
        (
            "instagram-account-credential",
            str(key_version),
            internal_user_id,
            instagram_user_id,
        )
    ).encode("utf-8")


def _business_connection_associated_data(
    internal_user_id: str,
    business_connection_id: str,
    key_version: int,
) -> bytes:
    if (
        not internal_user_id
        or "\x00" in internal_user_id
        or not business_connection_id
        or "\x00" in business_connection_id
    ):
        raise ValueError(
            "Internal user ID and Instagram business connection ID are required."
        )
    return "\x00".join(
        (
            "instagram-business-system-user-token",
            str(key_version),
            internal_user_id,
            business_connection_id,
        )
    ).encode("utf-8")


def encrypt_instagram_access_token(
    access_token: str,
    internal_user_id: str,
    instagram_user_id: str,
) -> tuple[bytes, int]:
    if not isinstance(access_token, str) or not access_token:
        raise ValueError("A non-empty Instagram access token is required.")

    key_version = ENCRYPTION_KEY_VERSION
    nonce = secrets.token_bytes(AES_GCM_NONCE_SIZE)
    encrypted_token = AESGCM(_encryption_key()).encrypt(
        nonce,
        access_token.encode("utf-8"),
        _associated_data(internal_user_id, instagram_user_id, key_version),
    )
    return nonce + encrypted_token, key_version


def encrypt_instagram_business_connection_token(
    access_token: str,
    internal_user_id: str,
    business_connection_id: str,
) -> tuple[bytes, int]:
    if not isinstance(access_token, str) or not access_token:
        raise ValueError("A non-empty Instagram access token is required.")

    key_version = ENCRYPTION_KEY_VERSION
    nonce = secrets.token_bytes(AES_GCM_NONCE_SIZE)
    encrypted_token = AESGCM(_encryption_key()).encrypt(
        nonce,
        access_token.encode("utf-8"),
        _business_connection_associated_data(
            internal_user_id,
            business_connection_id,
            key_version,
        ),
    )
    return nonce + encrypted_token, key_version


def decrypt_instagram_access_token(
    encrypted_access_token: bytes,
    internal_user_id: str,
    instagram_user_id: str,
    key_version: int,
) -> str:
    if key_version != ENCRYPTION_KEY_VERSION:
        raise InstagramCredentialDecryptionError(
            "Instagram account credential cannot be decrypted."
        )
    if (
        not isinstance(encrypted_access_token, bytes)
        or len(encrypted_access_token) < AES_GCM_NONCE_SIZE + AES_GCM_TAG_SIZE
    ):
        raise InstagramCredentialDecryptionError(
            "Instagram account credential cannot be decrypted."
        )

    nonce = encrypted_access_token[:AES_GCM_NONCE_SIZE]
    ciphertext = encrypted_access_token[AES_GCM_NONCE_SIZE:]
    try:
        plaintext = AESGCM(_encryption_key()).decrypt(
            nonce,
            ciphertext,
            _associated_data(internal_user_id, instagram_user_id, key_version),
        )
    except InvalidTag:
        raise InstagramCredentialDecryptionError(
            "Instagram account credential cannot be decrypted."
        ) from None
    try:
        return plaintext.decode("utf-8")
    except UnicodeDecodeError:
        raise InstagramCredentialDecryptionError(
            "Instagram account credential cannot be decrypted."
        ) from None


def decrypt_instagram_business_connection_token(
    encrypted_access_token: bytes,
    internal_user_id: str,
    business_connection_id: str,
    key_version: int,
) -> str:
    if key_version != ENCRYPTION_KEY_VERSION:
        raise InstagramCredentialDecryptionError(
            "Instagram business connection token cannot be decrypted."
        )
    if (
        not isinstance(encrypted_access_token, bytes)
        or len(encrypted_access_token) < AES_GCM_NONCE_SIZE + AES_GCM_TAG_SIZE
    ):
        raise InstagramCredentialDecryptionError(
            "Instagram business connection token cannot be decrypted."
        )

    nonce = encrypted_access_token[:AES_GCM_NONCE_SIZE]
    ciphertext = encrypted_access_token[AES_GCM_NONCE_SIZE:]
    try:
        plaintext = AESGCM(_encryption_key()).decrypt(
            nonce,
            ciphertext,
            _business_connection_associated_data(
                internal_user_id,
                business_connection_id,
                key_version,
            ),
        )
    except InvalidTag:
        raise InstagramCredentialDecryptionError(
            "Instagram business connection token cannot be decrypted."
        ) from None
    try:
        return plaintext.decode("utf-8")
    except UnicodeDecodeError:
        raise InstagramCredentialDecryptionError(
            "Instagram business connection token cannot be decrypted."
        ) from None


def _validate_account_id(value: str, label: str, max_length: int = 255) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or "\x00" in value
        or len(value) > max_length
    ):
        raise ValueError("{} is invalid.".format(label))
    return value.strip()


def _normalize_permissions(
    granted_permissions: list[str] | tuple[str, ...],
) -> list[str]:
    if not isinstance(granted_permissions, (list, tuple)) or not all(
        isinstance(permission, str) and permission.strip()
        for permission in granted_permissions
    ):
        raise ValueError("Granted Instagram permissions must be non-empty strings.")
    return sorted({permission.strip() for permission in granted_permissions})


def store_instagram_account_credential(
    db: Session,
    internal_user_id: str,
    instagram_user_id: str,
    access_token: str,
    instagram_username: str | None = None,
    account_type: str | None = None,
    token_expires_at: datetime | None = None,
    granted_permissions: list[str] | tuple[str, ...] = (),
) -> InstagramAccountCredential:
    internal_user_id = _validate_account_id(
        internal_user_id,
        "Internal user ID",
        max_length=36,
    )
    instagram_user_id = _validate_account_id(
        instagram_user_id,
        "Instagram account ID",
    )
    normalized_permissions = _normalize_permissions(granted_permissions)
    encrypted_token, key_version = encrypt_instagram_access_token(
        access_token,
        internal_user_id,
        instagram_user_id,
    )
    existing_connection = db.scalar(
        select(InstagramAccountCredential.business_connection_id).where(
            InstagramAccountCredential.internal_user_id == internal_user_id,
            InstagramAccountCredential.instagram_user_id == instagram_user_id,
        )
    )
    if existing_connection is not None:
        raise InstagramCredentialError(
            "The Instagram account is linked to a business connection."
        )

    dialect_name = db.get_bind().dialect.name
    if dialect_name in {"postgresql", "sqlite"}:
        insert_function = (
            postgresql_insert if dialect_name == "postgresql" else sqlite_insert
        )
        now = datetime.now(timezone.utc)
        statement = insert_function(InstagramAccountCredential).values(
            id=str(uuid4()),
            internal_user_id=internal_user_id,
            instagram_user_id=instagram_user_id,
            instagram_username=instagram_username,
            account_type=account_type,
            encrypted_access_token=encrypted_token,
            token_expires_at=token_expires_at,
            granted_permissions=normalized_permissions,
            encryption_key_version=key_version,
            is_active=True,
            created_at=now,
            updated_at=now,
        )
        statement = statement.on_conflict_do_update(
            index_elements=["internal_user_id", "instagram_user_id"],
            set_={
                "instagram_username": instagram_username,
                "account_type": account_type,
                "encrypted_access_token": encrypted_token,
                "token_expires_at": token_expires_at,
                "granted_permissions": normalized_permissions,
                "encryption_key_version": key_version,
                "is_active": True,
                "updated_at": func.current_timestamp(),
            },
        )
        db.execute(statement)
        credential = db.scalar(
            select(InstagramAccountCredential).where(
                InstagramAccountCredential.internal_user_id == internal_user_id,
                InstagramAccountCredential.instagram_user_id == instagram_user_id,
            )
        )
        if credential is None:
            raise InstagramCredentialError(
                "Instagram account credential could not be stored."
            )
        return credential

    credential = db.scalar(
        select(InstagramAccountCredential).where(
            InstagramAccountCredential.internal_user_id == internal_user_id,
            InstagramAccountCredential.instagram_user_id == instagram_user_id,
        )
    )
    if credential is None:
        credential = InstagramAccountCredential(
            internal_user_id=internal_user_id,
            instagram_user_id=instagram_user_id,
            instagram_username=instagram_username,
            account_type=account_type,
            encrypted_access_token=encrypted_token,
            token_expires_at=token_expires_at,
            granted_permissions=normalized_permissions,
            encryption_key_version=key_version,
            is_active=True,
            account_disconnected_at=None,
        )
        db.add(credential)
    else:
        credential.instagram_username = instagram_username
        credential.account_type = account_type
        credential.encrypted_access_token = encrypted_token
        credential.token_expires_at = token_expires_at
        credential.granted_permissions = normalized_permissions
        credential.encryption_key_version = key_version
        credential.is_active = True
        credential.account_disconnected_at = None

    db.flush()
    return credential


def _utc_datetime(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def get_instagram_account_access_token(
    db: Session,
    internal_user_id: str,
    instagram_user_id: str,
    now: datetime | None = None,
) -> str | None:
    credential = db.scalar(
        select(InstagramAccountCredential).where(
            InstagramAccountCredential.internal_user_id == internal_user_id,
            InstagramAccountCredential.instagram_user_id == instagram_user_id,
        )
    )
    if (
        credential is None
        or not credential.is_active
        or credential.business_connection_id is not None
        or credential.encrypted_access_token is None
    ):
        return None
    current_time = _utc_datetime(now or datetime.now(timezone.utc))
    if (
        credential.token_expires_at is not None
        and _utc_datetime(credential.token_expires_at) <= current_time
    ):
        return None
    return decrypt_instagram_access_token(
        credential.encrypted_access_token,
        credential.internal_user_id,
        credential.instagram_user_id,
        credential.encryption_key_version,
    )


def disconnect_instagram_account_credential(
    db: Session,
    internal_user_id: str,
    instagram_user_id: str,
) -> bool:
    credential = db.scalar(
        select(InstagramAccountCredential).where(
            InstagramAccountCredential.internal_user_id == internal_user_id,
            InstagramAccountCredential.instagram_user_id == instagram_user_id,
        )
    )
    if credential is None or not credential.is_active:
        return False
    credential.is_active = False
    credential.encrypted_access_token = None
    credential.token_expires_at = None
    credential.granted_permissions = []
    credential.account_disconnected_at = datetime.now(timezone.utc)
    db.flush()
    return True
