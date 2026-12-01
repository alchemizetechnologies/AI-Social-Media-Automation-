import hmac
import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import urlopen

import jwt
from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.exc import SQLAlchemyError
from jwt.exceptions import (
    PyJWKClientConnectionError,
    PyJWKClientError,
    PyJWTError,
)

from facebook_oauth import (
    BACKEND_CSRF_COOKIE,
    BACKEND_SESSION_COOKIE,
    SAFE_HTTP_METHODS,
    FacebookOAuthError,
    InvalidBackendSession,
    backend_session_id_hash,
    decode_backend_session,
)
from database import SessionLocal
from identity_resolution import IdentityResolutionError, resolve_internal_user_id
from models import BackendSessionRecord


DISCOVERY_TIMEOUT_SECONDS = 5
ALLOWED_JWT_ALGORITHMS = (
    "RS256",
    "RS384",
    "RS512",
    "ES256",
    "ES384",
    "PS256",
    "PS384",
    "PS512",
)

bearer_scheme = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class AuthenticatedUser:
    user_id: str
    user_name: str
    internal_user_id: str
    session_id: str | None = None


class OIDCConfigurationError(Exception):
    pass


def _oidc_settings() -> tuple[str, str, str]:
    issuer = os.getenv("OIDC_ISSUER", "").strip()
    audience = os.getenv("OIDC_AUDIENCE", "").strip()
    name_claim = os.getenv("OIDC_NAME_CLAIM", "name").strip()
    if not issuer or not audience or not name_claim:
        raise OIDCConfigurationError

    try:
        parsed = urlsplit(issuer)
    except ValueError:
        raise OIDCConfigurationError from None
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise OIDCConfigurationError
    try:
        parsed.port
    except ValueError:
        raise OIDCConfigurationError from None
    return issuer, audience, name_claim


@lru_cache(maxsize=4)
def _jwks_client(issuer: str) -> jwt.PyJWKClient:
    discovery_url = issuer.rstrip("/") + "/.well-known/openid-configuration"
    try:
        with urlopen(discovery_url, timeout=DISCOVERY_TIMEOUT_SECONDS) as response:
            metadata = json.loads(response.read().decode("utf-8"))
    except (OSError, TimeoutError, URLError, UnicodeDecodeError, ValueError):
        raise OIDCConfigurationError from None

    if not isinstance(metadata, dict) or metadata.get("issuer") != issuer:
        raise OIDCConfigurationError
    jwks_uri = metadata.get("jwks_uri")
    if not isinstance(jwks_uri, str):
        raise OIDCConfigurationError
    try:
        parsed_jwks_uri = urlsplit(jwks_uri)
    except ValueError:
        raise OIDCConfigurationError from None
    if (
        parsed_jwks_uri.scheme != "https"
        or not parsed_jwks_uri.hostname
        or parsed_jwks_uri.username is not None
        or parsed_jwks_uri.password is not None
        or parsed_jwks_uri.fragment
    ):
        raise OIDCConfigurationError
    try:
        parsed_jwks_uri.port
    except ValueError:
        raise OIDCConfigurationError from None
    return jwt.PyJWKClient(jwks_uri, timeout=DISCOVERY_TIMEOUT_SECONDS)


def _is_backend_session_active(
    session_id: str,
    user_id: str,
    internal_user_id: str,
) -> bool:
    try:
        with SessionLocal() as db:
            record = db.get(
                BackendSessionRecord,
                backend_session_id_hash(session_id),
            )
            if (
                record is None
                or record.revoked_at is not None
                or record.user_id != user_id
                or record.internal_user_id != internal_user_id
            ):
                return False
            expires_at = record.expires_at
    except SQLAlchemyError:
        raise HTTPException(
            status_code=503,
            detail="Backend session status could not be verified.",
        ) from None

    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    return expires_at > datetime.now(timezone.utc)


def get_current_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> AuthenticatedUser:
    if credentials is not None:
        if credentials.scheme.casefold() != "bearer":
            raise HTTPException(
                status_code=401,
                detail="A valid bearer access token is required.",
                headers={"WWW-Authenticate": "Bearer"},
            )
        return _authenticate_oidc(credentials)

    session_token = request.cookies.get(BACKEND_SESSION_COOKIE)
    if session_token:
        try:
            session = decode_backend_session(session_token)
        except FacebookOAuthError:
            raise HTTPException(
                status_code=503,
                detail="Backend session authentication is not configured.",
            ) from None
        except InvalidBackendSession:
            raise HTTPException(
                status_code=401,
                detail="The backend session is invalid or expired.",
                headers={"WWW-Authenticate": "Bearer"},
            ) from None

        if not _is_backend_session_active(
            session.session_id,
            session.user_id,
            session.internal_user_id,
        ):
            raise HTTPException(
                status_code=401,
                detail="The backend session is revoked, invalid, or expired.",
                headers={"WWW-Authenticate": "Bearer"},
            )

        if request.method.upper() not in SAFE_HTTP_METHODS:
            csrf_cookie = request.cookies.get(BACKEND_CSRF_COOKIE, "")
            csrf_header = request.headers.get("X-CSRF-Token", "")
            if not (
                csrf_cookie
                and csrf_header
                and hmac.compare_digest(session.csrf_token, csrf_cookie)
                and hmac.compare_digest(session.csrf_token, csrf_header)
            ):
                raise HTTPException(
                    status_code=403,
                    detail="A valid CSRF token is required for this request.",
                )
        return AuthenticatedUser(
            user_id=session.user_id,
            user_name=session.user_name,
            internal_user_id=session.internal_user_id,
            session_id=session.session_id,
        )

    raise HTTPException(
        status_code=401,
        detail="Authentication required.",
        headers={"WWW-Authenticate": "Bearer"},
    )


def _authenticate_oidc(
    credentials: HTTPAuthorizationCredentials,
) -> AuthenticatedUser:
    try:
        issuer, audience, name_claim = _oidc_settings()
    except OIDCConfigurationError:
        raise HTTPException(
            status_code=503,
            detail="OIDC authentication is not configured.",
        ) from None

    try:
        client = _jwks_client(issuer)
        signing_key = client.get_signing_key_from_jwt(credentials.credentials)
        claims = jwt.decode(
            credentials.credentials,
            signing_key.key,
            algorithms=list(ALLOWED_JWT_ALGORITHMS),
            audience=audience,
            issuer=issuer,
            options={"require": ["exp", "iss", "aud", "sub"]},
        )
    except PyJWKClientConnectionError:
        raise HTTPException(
            status_code=503,
            detail="OIDC signing keys are temporarily unavailable.",
        ) from None
    except (OIDCConfigurationError, PyJWKClientError):
        raise HTTPException(
            status_code=503,
            detail="OIDC provider configuration could not be verified.",
        ) from None
    except PyJWTError:
        raise HTTPException(
            status_code=401,
            detail="The bearer access token is invalid or expired.",
            headers={"WWW-Authenticate": "Bearer"},
        ) from None

    if not isinstance(claims, dict):
        raise HTTPException(status_code=401, detail="The access token has invalid claims.")
    user_id = claims.get("sub")
    user_name = claims.get(name_claim)
    if (
        not isinstance(user_id, str)
        or not user_id.strip()
        or len(user_id) > 255
        or not isinstance(user_name, str)
        or not user_name.strip()
        or len(user_name.strip()) > 255
    ):
        raise HTTPException(
            status_code=401,
            detail="The verified access token must contain a subject and name claim.",
        )
    try:
        with SessionLocal() as db:
            internal_user_id = resolve_internal_user_id(
                db,
                provider="oidc",
                authority=issuer,
                subject=user_id,
            )
    except IdentityResolutionError:
        raise HTTPException(
            status_code=503,
            detail="The verified identity could not be resolved.",
        ) from None

    return AuthenticatedUser(
        user_id=user_id,
        user_name=user_name.strip(),
        internal_user_id=internal_user_id,
    )
