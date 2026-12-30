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

from models import FacebookPageCredential, FacebookStoryEligibilityEvidence, FacebookUserCredential


ENCRYPTION_KEY_ENV = "FACEBOOK_PAGE_TOKEN_ENCRYPTION_KEY"
ENCRYPTION_KEY_VERSION = 1
AES_GCM_NONCE_SIZE = 12
AES_GCM_TAG_SIZE = 16


class FacebookCredentialError(Exception):
    pass


class FacebookCredentialConfigurationError(FacebookCredentialError):
    pass


class FacebookCredentialDecryptionError(FacebookCredentialError):
    pass


class FacebookPendingCredentialDecryptionError(FacebookCredentialError):
    pass


def _encryption_key() -> bytes:
    encoded_key = os.getenv(ENCRYPTION_KEY_ENV, "").strip()
    if not encoded_key:
        raise FacebookCredentialConfigurationError(
            "Facebook Page credential encryption is not configured."
        )
    try:
        key = base64.b64decode(
            encoded_key.encode("ascii"),
            altchars=b"-_",
            validate=True,
        )
    except (UnicodeEncodeError, binascii.Error, ValueError):
        raise FacebookCredentialConfigurationError(
            "Facebook Page credential encryption is misconfigured."
        ) from None
    if len(key) != 32:
        raise FacebookCredentialConfigurationError(
            "Facebook Page credential encryption is misconfigured."
        )
    return key


def _associated_data(internal_user_id: str, page_id: str, key_version: int) -> bytes:
    if (
        not internal_user_id
        or "\x00" in internal_user_id
        or not page_id
        or "\x00" in page_id
    ):
        raise ValueError("Internal user ID and Page ID are required.")
    return "\x00".join(
        (
            "facebook-page-credential",
            str(key_version),
            internal_user_id,
            page_id,
        )
    ).encode("utf-8")

def _user_associated_data(internal_user_id: str, provider_user_id: str, key_version: int) -> bytes:
    if not internal_user_id or not provider_user_id or "\x00" in internal_user_id or "\x00" in provider_user_id:
        raise ValueError("Internal and provider user IDs are required.")
    return "\x00".join(("facebook-user-credential", str(key_version), internal_user_id, provider_user_id)).encode("utf-8")

def encrypt_facebook_user_token(token: str, internal_user_id: str, provider_user_id: str) -> tuple[bytes, int]:
    if not isinstance(token, str) or not token:
        raise ValueError("A non-empty Facebook user access token is required.")
    version = ENCRYPTION_KEY_VERSION
    nonce = secrets.token_bytes(AES_GCM_NONCE_SIZE)
    return nonce + AESGCM(_encryption_key()).encrypt(nonce, token.encode(), _user_associated_data(internal_user_id, provider_user_id, version)), version

def decrypt_facebook_user_token(encrypted: bytes, internal_user_id: str, provider_user_id: str, version: int) -> str:
    if version != ENCRYPTION_KEY_VERSION or not isinstance(encrypted, bytes):
        raise FacebookCredentialDecryptionError("Facebook User credential cannot be decrypted.")
    try:
        plain = AESGCM(_encryption_key()).decrypt(encrypted[:AES_GCM_NONCE_SIZE], encrypted[AES_GCM_NONCE_SIZE:], _user_associated_data(internal_user_id, provider_user_id, version))
        return plain.decode()
    except (InvalidTag, UnicodeDecodeError, ValueError):
        raise FacebookCredentialDecryptionError("Facebook User credential cannot be decrypted.") from None

def store_facebook_user_credential(db: Session, internal_user_id: str, provider_user_id: str, token: str, token_expires_at=None, data_access_expires_at=None):
    encrypted, version = encrypt_facebook_user_token(token, internal_user_id, provider_user_id)
    credential = db.scalar(select(FacebookUserCredential).where(FacebookUserCredential.internal_user_id == internal_user_id, FacebookUserCredential.provider_user_id == provider_user_id).with_for_update())
    now = datetime.now(timezone.utc)
    if credential is None:
        credential = FacebookUserCredential(internal_user_id=internal_user_id, provider_user_id=provider_user_id)
        db.add(credential)
    credential.encrypted_access_token, credential.encryption_key_version = encrypted, version
    credential.token_expires_at, credential.data_access_expires_at = token_expires_at, data_access_expires_at
    credential.status, credential.revoked_at, credential.updated_at = "active", None, now
    db.flush()
    return credential


def encrypt_page_access_token(
    access_token: str,
    internal_user_id: str,
    page_id: str,
) -> tuple[bytes, int]:
    if not isinstance(access_token, str) or not access_token:
        raise ValueError("A non-empty Page access token is required.")

    key_version = ENCRYPTION_KEY_VERSION
    nonce = secrets.token_bytes(AES_GCM_NONCE_SIZE)
    encrypted_token = AESGCM(_encryption_key()).encrypt(
        nonce,
        access_token.encode("utf-8"),
        _associated_data(internal_user_id, page_id, key_version),
    )
    return nonce + encrypted_token, key_version


def decrypt_page_access_token(
    encrypted_access_token: bytes,
    internal_user_id: str,
    page_id: str,
    key_version: int,
) -> str:
    if key_version != ENCRYPTION_KEY_VERSION:
        raise FacebookCredentialDecryptionError(
            "Facebook Page credential cannot be decrypted."
        )
    if (
        not isinstance(encrypted_access_token, bytes)
        or len(encrypted_access_token) < AES_GCM_NONCE_SIZE + AES_GCM_TAG_SIZE
    ):
        raise FacebookCredentialDecryptionError(
            "Facebook Page credential cannot be decrypted."
        )

    nonce = encrypted_access_token[:AES_GCM_NONCE_SIZE]
    ciphertext = encrypted_access_token[AES_GCM_NONCE_SIZE:]
    try:
        plaintext = AESGCM(_encryption_key()).decrypt(
            nonce,
            ciphertext,
            _associated_data(internal_user_id, page_id, key_version),
        )
    except InvalidTag:
        raise FacebookCredentialDecryptionError(
            "Facebook Page credential cannot be decrypted."
        ) from None
    try:
        return plaintext.decode("utf-8")
    except UnicodeDecodeError:
        raise FacebookCredentialDecryptionError(
            "Facebook Page credential cannot be decrypted."
        ) from None


def _pending_token_associated_data(
    internal_user_id: str,
    session_id_hash: str,
    state_hash: str,
    key_version: int,
) -> bytes:
    if (
        not internal_user_id
        or "\x00" in internal_user_id
        or len(session_id_hash) != 64
        or len(state_hash) != 64
    ):
        raise ValueError("A valid user, session, and state binding is required.")
    return "\x00".join(
        (
            "facebook-oauth-pending-user-token",
            str(key_version),
            internal_user_id,
            session_id_hash,
            state_hash,
        )
    ).encode("utf-8")


def encrypt_pending_user_access_token(
    access_token: str,
    internal_user_id: str,
    session_id_hash: str,
    state_hash: str,
) -> tuple[bytes, int]:
    if not isinstance(access_token, str) or not access_token:
        raise ValueError("A non-empty Facebook user access token is required.")

    key_version = ENCRYPTION_KEY_VERSION
    nonce = secrets.token_bytes(AES_GCM_NONCE_SIZE)
    encrypted_token = AESGCM(_encryption_key()).encrypt(
        nonce,
        access_token.encode("utf-8"),
        _pending_token_associated_data(
            internal_user_id,
            session_id_hash,
            state_hash,
            key_version,
        ),
    )
    return nonce + encrypted_token, key_version


def decrypt_pending_user_access_token(
    encrypted_access_token: bytes,
    internal_user_id: str,
    session_id_hash: str,
    state_hash: str,
    key_version: int,
) -> str:
    if key_version != ENCRYPTION_KEY_VERSION:
        raise FacebookPendingCredentialDecryptionError(
            "Facebook pending credential cannot be decrypted."
        )
    if (
        not isinstance(encrypted_access_token, bytes)
        or len(encrypted_access_token) < AES_GCM_NONCE_SIZE + AES_GCM_TAG_SIZE
    ):
        raise FacebookPendingCredentialDecryptionError(
            "Facebook pending credential cannot be decrypted."
        )

    nonce = encrypted_access_token[:AES_GCM_NONCE_SIZE]
    ciphertext = encrypted_access_token[AES_GCM_NONCE_SIZE:]
    try:
        plaintext = AESGCM(_encryption_key()).decrypt(
            nonce,
            ciphertext,
            _pending_token_associated_data(
                internal_user_id,
                session_id_hash,
                state_hash,
                key_version,
            ),
        )
    except InvalidTag:
        raise FacebookPendingCredentialDecryptionError(
            "Facebook pending credential cannot be decrypted."
        ) from None
    try:
        return plaintext.decode("utf-8")
    except UnicodeDecodeError:
        raise FacebookPendingCredentialDecryptionError(
            "Facebook pending credential cannot be decrypted."
        ) from None


def store_facebook_page_credential(
    db: Session,
    internal_user_id: str,
    page_id: str,
    access_token: str,
    token_expires_at: datetime | None = None,
    page_name: str | None = None,
) -> FacebookPageCredential:
    # Any token replacement invalidates prior Page/task evidence, including
    # replacement with the same encryption key version.
    existing = db.scalar(select(FacebookPageCredential).where(
        FacebookPageCredential.internal_user_id == internal_user_id,
        FacebookPageCredential.page_id == page_id,
    ))
    if existing is not None:
        db.query(FacebookStoryEligibilityEvidence).filter_by(
            page_credential_id=existing.id
        ).delete(synchronize_session=False)
        db.flush()
    encrypted_token, key_version = encrypt_page_access_token(
        access_token,
        internal_user_id,
        page_id,
    )
    dialect_name = db.get_bind().dialect.name
    if dialect_name in {"postgresql", "sqlite"}:
        insert_function = (
            postgresql_insert if dialect_name == "postgresql" else sqlite_insert
        )
        now = datetime.now(timezone.utc)
        statement = insert_function(FacebookPageCredential).values(
            id=str(uuid4()),
            internal_user_id=internal_user_id,
            page_id=page_id,
            page_name=page_name,
            is_active=True,
            encrypted_access_token=encrypted_token,
            encryption_key_version=key_version,
            token_expires_at=token_expires_at,
            created_at=now,
            updated_at=now,
        )
        statement = statement.on_conflict_do_update(
            index_elements=["internal_user_id", "page_id"],
            set_={
                "page_name": page_name,
                "is_active": True,
                "encrypted_access_token": encrypted_token,
                "encryption_key_version": key_version,
                "token_expires_at": token_expires_at,
                "updated_at": func.current_timestamp(),
            },
        )
        db.execute(statement)
        credential = db.scalar(
            select(FacebookPageCredential).where(
                FacebookPageCredential.internal_user_id == internal_user_id,
                FacebookPageCredential.page_id == page_id,
            )
        )
        if credential is None:
            raise FacebookCredentialError(
                "Facebook Page credential could not be stored."
            )
        return credential

    credential = db.scalar(
        select(FacebookPageCredential).where(
            FacebookPageCredential.internal_user_id == internal_user_id,
            FacebookPageCredential.page_id == page_id,
        )
    )
    if credential is None:
        credential = FacebookPageCredential(
            internal_user_id=internal_user_id,
            page_id=page_id,
            page_name=page_name,
            is_active=True,
            encrypted_access_token=encrypted_token,
            encryption_key_version=key_version,
            token_expires_at=token_expires_at,
        )
        db.add(credential)
    else:
        credential.page_name = page_name
        credential.is_active = True
        credential.encrypted_access_token = encrypted_token
        credential.encryption_key_version = key_version
        credential.token_expires_at = token_expires_at

    db.flush()
    return credential


def get_facebook_page_access_token(
    db: Session,
    internal_user_id: str,
    page_id: str,
) -> str | None:
    credential = db.scalar(
        select(FacebookPageCredential).where(
            FacebookPageCredential.internal_user_id == internal_user_id,
            FacebookPageCredential.page_id == page_id,
        )
    )
    if credential is None:
        return None
    if not credential.is_active or credential.encrypted_access_token is None:
        return None
    return decrypt_page_access_token(
        credential.encrypted_access_token,
        credential.internal_user_id,
        credential.page_id,
        credential.encryption_key_version,
    )

def transition_facebook_user_credential(db: Session, internal_user_id: str, provider_user_id: str, state: str) -> bool:
    if state not in {"expired", "revoked", "reconnect_required"}:
        raise ValueError("Invalid Facebook User credential state.")
    credential = db.scalar(select(FacebookUserCredential).where(FacebookUserCredential.internal_user_id == internal_user_id, FacebookUserCredential.provider_user_id == provider_user_id).with_for_update())
    if credential is None:
        return False
    credential.status = state
    credential.revoked_at = datetime.now(timezone.utc) if state in {"revoked", "reconnect_required"} else credential.revoked_at
    db.flush()
    return True

def expire_due_facebook_user_credentials(db: Session, now=None) -> int:
    now = now or datetime.now(timezone.utc)
    rows = db.scalars(select(FacebookUserCredential).where(FacebookUserCredential.status == "active", FacebookUserCredential.token_expires_at.is_not(None), FacebookUserCredential.token_expires_at <= now).with_for_update()).all()
    for row in rows: row.status = "expired"
    db.flush()
    return len(rows)


def disconnect_facebook_page_credential(
    db: Session,
    internal_user_id: str,
    page_id: str,
) -> bool:
    credential = db.scalar(
        select(FacebookPageCredential).where(
            FacebookPageCredential.internal_user_id == internal_user_id,
            FacebookPageCredential.page_id == page_id,
        )
    )
    if credential is None or not credential.is_active:
        return False
    db.query(FacebookStoryEligibilityEvidence).filter_by(
        page_credential_id=credential.id
    ).delete(synchronize_session=False)
    credential.is_active = False
    credential.encrypted_access_token = None
    credential.token_expires_at = None
    remaining = db.scalar(select(FacebookPageCredential.id).where(FacebookPageCredential.internal_user_id == internal_user_id, FacebookPageCredential.is_active.is_(True), FacebookPageCredential.id != credential.id).limit(1))
    if remaining is None:
        db.query(FacebookStoryEligibilityEvidence).filter_by(internal_user_id=internal_user_id).delete(synchronize_session=False)
        users = db.scalars(select(FacebookUserCredential).where(FacebookUserCredential.internal_user_id == internal_user_id, FacebookUserCredential.status == "active").with_for_update()).all()
        for user in users:
            user.status = "revoked"
            user.revoked_at = datetime.now(timezone.utc)
    db.flush()
    return True
