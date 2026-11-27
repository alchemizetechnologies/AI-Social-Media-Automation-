from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import (
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from database import Base


class User(Base):
    __tablename__ = "users"

    id = Column(String(36), primary_key=True, default=lambda: str(uuid4()))
    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=func.current_timestamp(),
    )


class UserIdentity(Base):
    __tablename__ = "user_identities"
    __table_args__ = (
        UniqueConstraint(
            "provider",
            "authority",
            "subject",
            name="uq_user_identities_provider_authority_subject",
        ),
        Index("ix_user_identities_user_id", "user_id"),
    )

    id = Column(String(36), primary_key=True, default=lambda: str(uuid4()))
    user_id = Column(
        String(36),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    provider = Column(String(32), nullable=False)
    authority = Column(String(255), nullable=False)
    subject = Column(String(255), nullable=False)
    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=func.current_timestamp(),
    )


class Post(Base):

    __tablename__ = "posts"
    __table_args__ = (Index("ix_posts_owner_user_id", "owner_user_id"),)

    id = Column(Integer, primary_key=True, index=True)
    caption = Column(Text)
    image_url = Column(String(500))
    platform = Column(String(50))
    status = Column(String(50))
    user_id = Column(String(255), nullable=True)
    owner_user_id = Column(
        String(36),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=True,
    )
    user_name = Column(String(255), nullable=True)
    media_type = Column(String(16), nullable=False, default="unknown")
    media_url = Column(Text, nullable=True)
    created_at = Column(
        DateTime(timezone=True),
        nullable=True,
        default=lambda: datetime.now(timezone.utc),
    )
    published_at = Column(DateTime(timezone=True), nullable=True)
    instagram_status = Column(String(50), nullable=True)
    instagram_container_id = Column(String(255), nullable=True)
    instagram_media_id = Column(String(255), nullable=True)
    instagram_permalink = Column(String(2048), nullable=True)
    instagram_publish_started_at = Column(DateTime(timezone=True), nullable=True)
    facebook_status = Column(String(50), nullable=True)
    facebook_post_id = Column(String(255), nullable=True)
    facebook_permalink = Column(String(2048), nullable=True)
    facebook_publish_started_at = Column(DateTime(timezone=True), nullable=True)


class BackendSessionRecord(Base):
    __tablename__ = "backend_sessions"
    __table_args__ = (
        Index("ix_backend_sessions_internal_user_id", "internal_user_id"),
    )

    session_id_hash = Column(String(64), primary_key=True)
    user_id = Column(String(255), nullable=False)
    internal_user_id = Column(
        String(36),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=True,
    )
    expires_at = Column(DateTime(timezone=True), nullable=False)
    revoked_at = Column(DateTime(timezone=True), nullable=True)