from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from models import User, UserIdentity


class IdentityResolutionError(Exception):
    pass


def resolve_internal_user_id(
    db: Session,
    provider: str,
    authority: str,
    subject: str,
) -> str:
    if (
        provider not in {"facebook", "oidc"}
        or not authority.strip()
        or len(authority) > 255
        or not subject.strip()
        or len(subject) > 255
    ):
        raise IdentityResolutionError("The verified identity is invalid.")

    identity_filter = (
        UserIdentity.provider == provider,
        UserIdentity.authority == authority,
        UserIdentity.subject == subject,
    )
    try:
        identity = db.scalar(select(UserIdentity).where(*identity_filter))
        if identity is not None:
            return identity.user_id

        user = User()
        db.add(user)
        db.flush()
        db.add(
            UserIdentity(
                user_id=user.id,
                provider=provider,
                authority=authority,
                subject=subject,
            )
        )
        db.commit()
        return user.id
    except IntegrityError:
        try:
            db.rollback()
        except SQLAlchemyError:
            raise IdentityResolutionError(
                "The verified identity transaction could not be rolled back."
            ) from None
        try:
            identity = db.scalar(select(UserIdentity).where(*identity_filter))
        except SQLAlchemyError:
            raise IdentityResolutionError(
                "The verified identity could not be resolved."
            ) from None
        if identity is not None:
            return identity.user_id
        raise IdentityResolutionError(
            "The verified identity could not be resolved."
        ) from None
    except SQLAlchemyError:
        try:
            db.rollback()
        except SQLAlchemyError:
            raise IdentityResolutionError(
                "The verified identity transaction could not be rolled back."
            ) from None
        raise IdentityResolutionError(
            "The verified identity could not be resolved."
        ) from None
