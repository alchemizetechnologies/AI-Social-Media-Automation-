from datetime import datetime, timezone
import re
from uuid import uuid4

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    JSON,
    LargeBinary,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import relationship, validates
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


class FacebookPageCredential(Base):
    __tablename__ = "facebook_page_credentials"
    __table_args__ = (
        UniqueConstraint(
            "internal_user_id",
            "page_id",
            name="uq_facebook_page_credentials_user_page",
        ),
        CheckConstraint(
            "encryption_key_version > 0",
            name="ck_facebook_page_credentials_key_version_positive",
        ),
        CheckConstraint(
            "(is_active AND encrypted_access_token IS NOT NULL) OR "
            "(NOT is_active AND encrypted_access_token IS NULL)",
            name="ck_facebook_page_credentials_active_token_consistency",
        ),
    )

    id = Column(String(36), primary_key=True, default=lambda: str(uuid4()))
    internal_user_id = Column(
        String(36),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    page_id = Column(String(255), nullable=False)
    page_name = Column(String(255), nullable=True)
    is_active = Column(
        Boolean,
        nullable=False,
        default=True,
        server_default=text("TRUE"),
    )
    encrypted_access_token = Column(LargeBinary, nullable=True)
    encryption_key_version = Column(
        SmallInteger,
        nullable=False,
        default=1,
        server_default=text("1"),
    )
    token_expires_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=func.current_timestamp(),
    )
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=func.current_timestamp(),
        server_default=func.current_timestamp(),
    )


class InstagramBusinessConnection(Base):
    __tablename__ = "instagram_business_connections"
    __table_args__ = (
        UniqueConstraint(
            "internal_user_id",
            "client_business_id",
            "config_id",
            name="uq_instagram_business_connections_owner_business_config",
        ),
        UniqueConstraint(
            "id",
            "internal_user_id",
            name="uq_instagram_business_connections_id_owner",
        ),
        CheckConstraint(
            "length(client_business_id) > 0",
            name="ck_instagram_business_connections_business_id_nonempty",
        ),
        CheckConstraint(
            "length(config_id) > 0",
            name="ck_instagram_business_connections_config_id_nonempty",
        ),
        CheckConstraint(
            "encryption_key_version > 0",
            name="ck_instagram_business_connections_key_version_positive",
        ),
        CheckConstraint(
            "token_version > 0",
            name="ck_instagram_business_connections_token_version_positive",
        ),
        CheckConstraint(
            "connection_status IN "
            "('active', 'disconnected', 'revoked', 'reauth_required')",
            name="ck_instagram_business_connections_status",
        ),
        CheckConstraint(
            "(token_expiry_kind = 'never' AND token_expires_at IS NULL) OR "
            "(token_expiry_kind = 'finite' AND token_expires_at IS NOT NULL)",
            name="ck_instagram_business_connections_expiry_kind",
        ),
        CheckConstraint(
            "connection_status = 'active' "
            "AND encrypted_system_user_token IS NOT NULL OR "
            "connection_status <> 'active' "
            "AND encrypted_system_user_token IS NULL",
            name="ck_instagram_business_connections_active_token_consistency",
        ),
        Index(
            "ix_instagram_business_connections_owner_status",
            "internal_user_id",
            "connection_status",
        ),
    )

    id = Column(String(36), primary_key=True, default=lambda: str(uuid4()))
    internal_user_id = Column(
        String(36),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    client_business_id = Column(String(255), nullable=False)
    config_id = Column(String(255), nullable=False)
    encrypted_system_user_token = Column(LargeBinary, nullable=True)
    encryption_key_version = Column(
        SmallInteger,
        nullable=False,
        default=1,
        server_default=text("1"),
    )
    token_expiry_kind = Column(String(8), nullable=False)
    token_expires_at = Column(DateTime(timezone=True), nullable=True)
    token_version = Column(Integer, nullable=False, default=1, server_default=text("1"))
    connection_status = Column(
        String(24),
        nullable=False,
        default="active",
        server_default=text("'active'"),
    )
    last_disconnected_at = Column(DateTime(timezone=True), nullable=True)
    last_revoked_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=func.current_timestamp(),
    )
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=func.current_timestamp(),
        server_default=func.current_timestamp(),
    )

    account_credentials = relationship(
        "InstagramAccountCredential",
        back_populates="business_connection",
    )
    permissions = relationship(
        "InstagramBusinessConnectionPermission",
        back_populates="business_connection",
        cascade="all, delete-orphan",
    )


class InstagramBusinessConnectionPermission(Base):
    __tablename__ = "instagram_business_connection_permissions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["business_connection_id", "internal_user_id"],
            [
                "instagram_business_connections.id",
                "instagram_business_connections.internal_user_id",
            ],
            ondelete="CASCADE",
            name="fk_instagram_business_connection_permissions_owner",
        ),
        CheckConstraint(
            "length(permission) > 0",
            name="ck_instagram_business_connection_permissions_nonempty",
        ),
        CheckConstraint(
            "verified_granted_at IS NULL OR verified_granted_at >= requested_at",
            name="ck_instagram_business_connection_permission_grant_verified",
        ),
        Index(
            "ix_instagram_business_connection_permissions_owner",
            "internal_user_id",
            "business_connection_id",
        ),
    )

    business_connection_id = Column(
        String(36),
        primary_key=True,
    )
    internal_user_id = Column(
        String(36),
        ForeignKey("users.id", ondelete="RESTRICT"),
        primary_key=True,
    )
    permission = Column(String(128), primary_key=True)
    requested_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=func.current_timestamp(),
    )
    verified_granted_at = Column(DateTime(timezone=True), nullable=True)

    business_connection = relationship(
        "InstagramBusinessConnection",
        back_populates="permissions",
    )


class InstagramAccountCredential(Base):
    __tablename__ = "instagram_account_credentials"
    __table_args__ = (
        UniqueConstraint(
            "internal_user_id",
            "instagram_user_id",
            name="uq_instagram_account_credentials_user_account",
        ),
        CheckConstraint(
            "length(instagram_user_id) > 0",
            name="ck_instagram_account_credentials_account_id_nonempty",
        ),
        CheckConstraint(
            "encryption_key_version > 0",
            name="ck_instagram_account_credentials_key_version_positive",
        ),
        CheckConstraint(
            "(is_active AND (encrypted_access_token IS NOT NULL "
            "OR business_connection_id IS NOT NULL)) OR "
            "(NOT is_active AND encrypted_access_token IS NULL)",
            name="ck_instagram_account_credentials_active_token_consistency",
        ),
        Index(
            "ix_instagram_account_credentials_owner_active",
            "internal_user_id",
            "is_active",
        ),
        Index(
            "ix_instagram_account_credentials_business_connection",
            "internal_user_id",
            "business_connection_id",
            "is_active",
        ),
        ForeignKeyConstraint(
            ["business_connection_id", "internal_user_id"],
            [
                "instagram_business_connections.id",
                "instagram_business_connections.internal_user_id",
            ],
            ondelete="RESTRICT",
            name="fk_instagram_account_credentials_business_connection_owner",
        ),
    )

    id = Column(String(36), primary_key=True, default=lambda: str(uuid4()))
    internal_user_id = Column(
        String(36),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    business_connection_id = Column(String(36), nullable=True)
    instagram_user_id = Column(String(255), nullable=False)
    instagram_username = Column(String(255), nullable=True)
    account_type = Column(String(32), nullable=True)
    encrypted_access_token = Column(LargeBinary, nullable=True)
    token_expires_at = Column(DateTime(timezone=True), nullable=True)
    granted_permissions = Column(
        JSON().with_variant(JSONB(), "postgresql"),
        nullable=False,
        default=list,
        server_default=text("'[]'"),
    )
    encryption_key_version = Column(
        SmallInteger,
        nullable=False,
        default=1,
        server_default=text("1"),
    )
    is_active = Column(
        Boolean,
        nullable=False,
        default=True,
        server_default=text("TRUE"),
    )
    account_disconnected_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=func.current_timestamp(),
    )
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=func.current_timestamp(),
        server_default=func.current_timestamp(),
    )

    business_connection = relationship(
        "InstagramBusinessConnection",
        back_populates="account_credentials",
    )


class FacebookOAuthConnectionState(Base):
    __tablename__ = "facebook_oauth_connection_states"
    __table_args__ = (
        UniqueConstraint(
            "state_hash",
            "internal_user_id",
            "session_id_hash",
            name="uq_facebook_oauth_connection_state_binding",
        ),
        ForeignKeyConstraint(
            ["session_id_hash", "internal_user_id"],
            [
                "backend_sessions.session_id_hash",
                "backend_sessions.internal_user_id",
            ],
            ondelete="CASCADE",
            name="fk_facebook_oauth_connection_state_session_owner",
        ),
        CheckConstraint(
            "expires_at > created_at",
            name="ck_facebook_oauth_connection_state_expiry",
        ),
        CheckConstraint(
            "length(state_hash) = 64",
            name="ck_facebook_oauth_connection_state_hash",
        ),
        Index(
            "ix_facebook_oauth_connection_states_expires_at",
            "expires_at",
        ),
    )

    state_hash = Column(String(64), primary_key=True)
    internal_user_id = Column(
        String(36),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    session_id_hash = Column(
        String(64),
        ForeignKey("backend_sessions.session_id_hash", ondelete="CASCADE"),
        nullable=False,
    )
    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=func.current_timestamp(),
    )
    expires_at = Column(DateTime(timezone=True), nullable=False)
    consumed_at = Column(DateTime(timezone=True), nullable=True)


class InstagramOAuthConnectionState(Base):
    __tablename__ = "instagram_oauth_connection_states"
    __table_args__ = (
        ForeignKeyConstraint(
            ["session_id_hash", "internal_user_id"],
            [
                "backend_sessions.session_id_hash",
                "backend_sessions.internal_user_id",
            ],
            ondelete="CASCADE",
            name="fk_instagram_oauth_connection_state_session_owner",
        ),
        CheckConstraint(
            "expires_at > created_at",
            name="ck_instagram_oauth_connection_state_expiry",
        ),
        CheckConstraint(
            "length(state_hash) = 64",
            name="ck_instagram_oauth_connection_state_hash",
        ),
        Index(
            "ix_instagram_oauth_connection_states_expires_at",
            "expires_at",
        ),
    )

    state_hash = Column(String(64), primary_key=True)
    internal_user_id = Column(
        String(36),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    session_id_hash = Column(
        String(64),
        ForeignKey("backend_sessions.session_id_hash", ondelete="CASCADE"),
        nullable=False,
    )
    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=func.current_timestamp(),
    )
    expires_at = Column(DateTime(timezone=True), nullable=False)
    consumed_at = Column(DateTime(timezone=True), nullable=True)


class FacebookOAuthPendingConnection(Base):
    __tablename__ = "facebook_oauth_pending_connections"
    __table_args__ = (
        ForeignKeyConstraint(
            ["state_hash", "internal_user_id", "session_id_hash"],
            [
                "facebook_oauth_connection_states.state_hash",
                "facebook_oauth_connection_states.internal_user_id",
                "facebook_oauth_connection_states.session_id_hash",
            ],
            ondelete="CASCADE",
            name="fk_facebook_oauth_pending_connection_state_binding",
        ),
        CheckConstraint(
            "encryption_key_version > 0",
            name="ck_facebook_oauth_pending_connection_key_version_positive",
        ),
        CheckConstraint(
            "expires_at > created_at",
            name="ck_facebook_oauth_pending_connection_expiry",
        ),
        Index(
            "ix_facebook_oauth_pending_connections_expires_at",
            "expires_at",
        ),
    )

    state_hash = Column(String(64), primary_key=True)
    internal_user_id = Column(String(36), nullable=False)
    session_id_hash = Column(String(64), nullable=False)
    encrypted_user_access_token = Column(LargeBinary, nullable=False)
    encryption_key_version = Column(SmallInteger, nullable=False)
    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=func.current_timestamp(),
    )
    expires_at = Column(DateTime(timezone=True), nullable=False)


class MediaAsset(Base):
    __tablename__ = "media_assets"
    __table_args__ = (
        UniqueConstraint(
            "storage_key",
            name="uq_media_assets_storage_key",
        ),
        UniqueConstraint(
            "id",
            "owner_user_id",
            "media_type",
            name="uq_media_assets_id_owner_type",
        ),
        CheckConstraint(
            "length(storage_key) > 0",
            name="ck_media_assets_storage_key_nonempty",
        ),
        CheckConstraint(
            "media_type IN ('image', 'video', 'reel')",
            name="ck_media_assets_media_type",
        ),
        CheckConstraint(
            "(media_type = 'image' AND mime_type IN ('image/jpeg', 'image/png')) "
            "OR (media_type IN ('video', 'reel') AND mime_type = 'video/mp4')",
            name="ck_media_assets_mime_matches_type",
        ),
        CheckConstraint(
            "file_size > 0",
            name="ck_media_assets_file_size_positive",
        ),
        CheckConstraint(
            "sha256_hex ~ '^[0-9a-f]{64}$'",
            name="ck_media_assets_sha256_hex",
        ).ddl_if(dialect="postgresql"),
        Index(
            "ix_media_assets_owner_created_at",
            "owner_user_id",
            "created_at",
        ),
    )

    id = Column(
        Uuid(as_uuid=False),
        primary_key=True,
        default=lambda: str(uuid4()),
    )
    owner_user_id = Column(
        String(36),
        ForeignKey(
            "users.id",
            ondelete="RESTRICT",
            name="fk_media_assets_owner",
        ),
        nullable=False,
    )
    storage_key = Column(String(255), nullable=False)
    media_type = Column(String(16), nullable=False)
    mime_type = Column(String(127), nullable=False)
    file_size = Column(BigInteger, nullable=False)
    sha256_hex = Column(String(64), nullable=False)
    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=func.current_timestamp(),
    )

    @validates("sha256_hex")
    def validate_sha256_hex(self, _key, value):
        if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None:
            raise ValueError("sha256_hex must be a lowercase 64-character SHA-256 digest.")
        return value


class Post(Base):

    __tablename__ = "posts"
    __table_args__ = (
        UniqueConstraint("id", "owner_user_id", name="uq_posts_id_owner"),
        Index("ix_posts_owner_user_id", "owner_user_id"),
        Index(
            "uq_posts_facebook_video_id",
            "facebook_video_id",
            unique=True,
            postgresql_where=text("facebook_video_id IS NOT NULL"),
            sqlite_where=text("facebook_video_id IS NOT NULL"),
        ),
        Index(
            "ix_posts_owner_facebook_page_id",
            "owner_user_id",
            "facebook_page_id",
        ),
        Index(
            "ix_posts_owner_instagram_account_id",
            "owner_user_id",
            "instagram_account_id",
        ),
        Index(
            "ix_posts_owner_media_asset_id",
            "owner_user_id",
            "media_asset_id",
        ),
        UniqueConstraint(
            "id",
            "owner_user_id",
            "facebook_page_id",
            "media_asset_id",
            "platform",
            "media_type",
            name="uq_posts_facebook_video_job_binding",
        ),
        UniqueConstraint(
            "id", "owner_user_id", "instagram_account_id", "media_asset_id", "platform", "media_type",
            name="uq_posts_instagram_video_job_binding",
        ),
        ForeignKeyConstraint(
            ["owner_user_id", "facebook_page_id"],
            [
                "facebook_page_credentials.internal_user_id",
                "facebook_page_credentials.page_id",
            ],
            ondelete="RESTRICT",
            name="fk_posts_owner_facebook_page",
        ),
        ForeignKeyConstraint(
            ["owner_user_id", "instagram_account_id"],
            [
                "instagram_account_credentials.internal_user_id",
                "instagram_account_credentials.instagram_user_id",
            ],
            ondelete="RESTRICT",
            name="fk_posts_owner_instagram_account",
        ),
        ForeignKeyConstraint(
            ["media_asset_id", "owner_user_id", "media_type"],
            [
                "media_assets.id",
                "media_assets.owner_user_id",
                "media_assets.media_type",
            ],
            onupdate="RESTRICT",
            ondelete="RESTRICT",
            name="fk_posts_owner_media_asset_type",
        ),
        CheckConstraint(
            "facebook_page_id IS NULL OR owner_user_id IS NOT NULL",
            name="ck_posts_facebook_page_requires_owner",
        ),
        CheckConstraint(
            "instagram_account_id IS NULL OR owner_user_id IS NOT NULL",
            name="ck_posts_instagram_account_requires_owner",
        ),
        CheckConstraint(
            "media_asset_id IS NULL OR owner_user_id IS NOT NULL",
            name="ck_posts_media_asset_requires_owner",
        ),
    )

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
    facebook_page_id = Column(String(255), nullable=True)
    instagram_account_id = Column(String(255), nullable=True)
    media_asset_id = Column(Uuid(as_uuid=False), nullable=True)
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
    facebook_video_id = Column(String(255), nullable=True)
    facebook_permalink = Column(String(2048), nullable=True)
    facebook_publish_started_at = Column(DateTime(timezone=True), nullable=True)


class PublishingGroup(Base):
    __tablename__ = "publishing_groups"
    __table_args__ = (
        UniqueConstraint("owner_user_id", "idempotency_key", name="uq_publishing_owner_key"),
        UniqueConstraint("id", "owner_user_id", "media_asset_id", "media_type",
                         name="uq_publishing_group_binding"),
        UniqueConstraint("id", "owner_user_id", name="uq_publishing_id_owner"),
        ForeignKeyConstraint(
            ["media_asset_id", "owner_user_id", "media_type"],
            ["media_assets.id", "media_assets.owner_user_id", "media_assets.media_type"],
            name="fk_publishing_group_asset", ondelete="RESTRICT", onupdate="RESTRICT",
        ),
        CheckConstraint("length(trim(idempotency_key)) > 0 AND length(request_hash) = 64",
                        name="ck_publishing_request"),
        CheckConstraint("cancelled_at IS NULL OR completed_at IS NULL", name="ck_publishing_group_end"),
        Index("ix_publishing_history", "owner_user_id", "created_at", "id"),
        Index("ix_publishing_group_due", "scheduled_at", "id",
              postgresql_where=text("cancelled_at IS NULL AND completed_at IS NULL")),
    )

    id = Column(Uuid(as_uuid=False), primary_key=True, default=lambda: str(uuid4()))
    owner_user_id = Column(String(36), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    idempotency_key = Column(String(128), nullable=False)
    request_hash = Column(String(64), nullable=False)
    caption = Column(String(2200), nullable=False)
    media_asset_id = Column(Uuid(as_uuid=False), nullable=False)
    media_type = Column(String(16), nullable=False)
    scheduled_at = Column(DateTime(timezone=True), nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False)
    updated_at = Column(DateTime(timezone=True), nullable=False)
    cancelled_at = Column(DateTime(timezone=True))
    completed_at = Column(DateTime(timezone=True))


class Campaign(Base):
    __tablename__ = "campaigns"
    __table_args__ = (
        UniqueConstraint("id", "owner_user_id", name="uq_campaigns_id_owner"),
        CheckConstraint("length(trim(name)) > 0", name="ck_campaigns_name_nonempty"),
        CheckConstraint("end_date >= start_date", name="ck_campaigns_date_range"),
        CheckConstraint(
            "status IN ('draft','scheduled','active','completed','cancelled','failed')",
            name="ck_campaigns_status",
        ),
        Index("ix_campaigns_owner_created", "owner_user_id", "created_at", "id"),
        Index("ix_campaigns_owner_status", "owner_user_id", "status"),
        Index("ix_campaigns_owner_dates", "owner_user_id", "start_date", "end_date"),
    )

    id = Column(Uuid(as_uuid=False), primary_key=True, default=lambda: str(uuid4()))
    owner_user_id = Column(String(36), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    name = Column(String(255), nullable=False)
    description = Column(Text)
    start_date = Column(DateTime(timezone=True), nullable=False)
    end_date = Column(DateTime(timezone=True), nullable=False)
    status = Column(String(32), nullable=False, server_default=text("'draft'"))
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.current_timestamp())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.current_timestamp())
    deleted_at = Column(DateTime(timezone=True))


class CampaignPost(Base):
    __tablename__ = "campaign_posts"
    __table_args__ = (
        UniqueConstraint("campaign_id", "publishing_group_id", name="uq_campaign_posts_campaign_group"),
        ForeignKeyConstraint(
            ["campaign_id", "owner_user_id"],
            ["campaigns.id", "campaigns.owner_user_id"],
            name="fk_campaign_posts_campaign_owner", ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["post_id", "owner_user_id"],
            ["posts.id", "posts.owner_user_id"],
            name="fk_campaign_posts_post_owner", ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["publishing_group_id", "owner_user_id"],
            ["publishing_groups.id", "publishing_groups.owner_user_id"],
            name="fk_campaign_posts_group_owner", ondelete="RESTRICT",
        ),
        Index("ix_campaign_posts_campaign_schedule", "campaign_id", "created_at", "id"),
        Index("ix_campaign_posts_owner_post", "owner_user_id", "post_id"),
    )

    id = Column(Uuid(as_uuid=False), primary_key=True, default=lambda: str(uuid4()))
    campaign_id = Column(Uuid(as_uuid=False), nullable=False)
    owner_user_id = Column(String(36), nullable=False)
    # Representative child post for compatibility; the logical identity is the group.
    post_id = Column(Integer, nullable=True)
    # Scheduling is authoritative in PublishingGroup.scheduled_at. This link is nullable
    # until the normal publishing-group creation flow attaches the post.
    publishing_group_id = Column(Uuid(as_uuid=False), nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.current_timestamp())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.current_timestamp())


class PublishingDestination(Base):
    __tablename__ = "publishing_destinations"
    __table_args__ = (
        UniqueConstraint("group_id", "platform", name="uq_publishing_platform"),
        Index("uq_ig_sync_destination", "group_id", "owner_user_id", "facebook_page_id", "media_type",
              unique=True),
        UniqueConstraint("post_id", name="uq_publishing_post"),
        ForeignKeyConstraint(
            ["group_id", "owner_user_id", "media_asset_id", "media_type"],
            ["publishing_groups.id", "publishing_groups.owner_user_id",
             "publishing_groups.media_asset_id", "publishing_groups.media_type"],
            name="fk_publishing_group", ondelete="RESTRICT", onupdate="RESTRICT",
        ),
        # Exactly one non-null target activates its matching composite post FK.
        *(
            ForeignKeyConstraint(
                ["post_id", "owner_user_id", target, "media_asset_id", "platform", "media_type"],
                ["posts.id", "posts.owner_user_id", "posts." + target,
                 "posts.media_asset_id", "posts.platform", "posts.media_type"],
                name="fk_publishing_" + platform + "_post", ondelete="RESTRICT", onupdate="RESTRICT",
            )
            for platform, target in (("facebook", "facebook_page_id"), ("instagram", "instagram_account_id"))
        ),
        CheckConstraint(
            "(platform = 'facebook' AND facebook_page_id IS NOT NULL AND instagram_account_id IS NULL "
            "AND media_type IN ('image','video','reel')) OR (platform = 'instagram' AND instagram_account_id "
            "IS NOT NULL AND facebook_page_id IS NULL AND media_type IN ('image','video','reel'))",
            name="ck_publishing_target",
        ),
        CheckConstraint("status IN ('pending','claimed','submitted','retry_wait','published',"
                        "'failed','reconciliation_required','cancelled')", name="ck_publishing_status"),
        CheckConstraint("attempt_count >= 0 AND claim_generation >= 0", name="ck_publishing_counters"),
        CheckConstraint(
            "(status = 'claimed' AND claimed_at IS NOT NULL AND lease_owner IS NOT NULL "
            "AND length(trim(lease_owner)) > 0 AND lease_expires_at IS NOT NULL "
            "AND lease_expires_at > claimed_at AND claim_generation > 0) OR "
            "(status <> 'claimed' AND lease_owner IS NULL AND lease_expires_at IS NULL)",
            name="ck_publishing_lease",
        ),
        CheckConstraint("(status = 'retry_wait') = (next_retry_at IS NOT NULL)", name="ck_publishing_retry"),
        CheckConstraint("(status = 'cancelled') = (cancelled_at IS NOT NULL)", name="ck_publishing_cancel"),
        CheckConstraint("(status IN ('published','failed')) = (completed_at IS NOT NULL)",
                        name="ck_publishing_complete"),
        Index("ix_publishing_pending", "status", "group_id"),
        Index("ix_publishing_retry", "next_retry_at", "id", postgresql_where=text("status = 'retry_wait'")),
        Index("ix_publishing_lease", "lease_expires_at", "id", postgresql_where=text("status = 'claimed'")),
    )

    id = Column(Uuid(as_uuid=False), primary_key=True, default=lambda: str(uuid4()))
    group_id = Column(Uuid(as_uuid=False), nullable=False)
    post_id = Column(Integer, nullable=False)
    owner_user_id = Column(String(36), nullable=False)
    media_asset_id = Column(Uuid(as_uuid=False), nullable=False)
    media_type = Column(String(16), nullable=False)
    platform = Column(String(50), nullable=False)
    facebook_page_id = Column(String(255))
    instagram_account_id = Column(String(255))
    status = Column(String(32), nullable=False, server_default=text("'pending'"))
    attempt_count = Column(Integer, nullable=False, server_default=text("0"))
    claim_generation = Column(BigInteger, nullable=False, server_default=text("0"))
    lease_owner = Column(String(128))
    lease_expires_at = Column(DateTime(timezone=True))
    claimed_at = Column(DateTime(timezone=True))
    submitted_at = Column(DateTime(timezone=True))
    next_retry_at = Column(DateTime(timezone=True))
    error_code = Column(String(64))
    created_at = Column(DateTime(timezone=True), nullable=False)
    updated_at = Column(DateTime(timezone=True), nullable=False)
    cancelled_at = Column(DateTime(timezone=True))
    completed_at = Column(DateTime(timezone=True))


class InstagramVideoJob(Base):
    __tablename__ = "instagram_video_jobs"
    __table_args__ = (
        ForeignKeyConstraint(
            ["post_id", "owner_user_id", "account_id", "asset_id", "platform", "media_type"],
            ["posts.id", "posts.owner_user_id", "posts.instagram_account_id",
             "posts.media_asset_id", "posts.platform", "posts.media_type"],
            onupdate="RESTRICT", ondelete="RESTRICT", name="fk_instagram_video_post",
        ),
        ForeignKeyConstraint(
            ["owner_user_id", "account_id"],
            ["instagram_account_credentials.internal_user_id", "instagram_account_credentials.instagram_user_id"],
            onupdate="RESTRICT", ondelete="RESTRICT", name="fk_instagram_video_account",
        ),
        ForeignKeyConstraint(
            ["asset_id", "owner_user_id", "media_type"],
            ["media_assets.id", "media_assets.owner_user_id", "media_assets.media_type"],
            onupdate="RESTRICT", ondelete="RESTRICT", name="fk_instagram_video_asset",
        ),
        CheckConstraint("platform = 'instagram'", name="ck_instagram_video_platform"),
        CheckConstraint("length(account_id) BETWEEN 1 AND 64", name="ck_instagram_video_account"),
        CheckConstraint("media_type IN ('video', 'reel')", name="ck_instagram_video_type"),
        CheckConstraint("generation > 0", name="ck_instagram_video_generation"),
        CheckConstraint(
            "(state IN ('queued','creating','processing','publishing')) = (due_at IS NOT NULL)",
            name="ck_instagram_video_due",
        ),
        CheckConstraint(
            "(state IN ('creating','processing')) = (capability_hash IS NOT NULL) "
            "AND (capability_hash IS NULL OR expires_at IS NOT NULL)",
            name="ck_instagram_video_capability",
        ),
        CheckConstraint(
            "state NOT IN ('processing','publishing','published') OR container_id IS NOT NULL",
            name="ck_instagram_video_container",
        ),
        CheckConstraint(
            "state IN ('queued','creating','processing','publishing','failed',"
            "'reconciliation_required','published')",
            name="ck_instagram_video_state",
        ),
        Index("ix_instagram_video_due", "state", "due_at"),
    )

    post_id = Column(Integer, primary_key=True, autoincrement=False)
    owner_user_id = Column(String(36), nullable=False)
    account_id = Column(String(255), nullable=False)
    asset_id = Column(Uuid(as_uuid=False), nullable=False)
    platform = Column(String(50), nullable=False, server_default=text("'instagram'"))
    media_type = Column(String(16), nullable=False)
    binding = Column(String(64), nullable=False)
    state = Column(String(32), nullable=False)
    generation = Column(Integer, nullable=False)
    container_id = Column(String(255))
    capability_hash = Column(String(64), unique=True)
    expires_at = Column(DateTime(timezone=True))
    due_at = Column(DateTime(timezone=True))
    created_at = Column(DateTime(timezone=True), nullable=False)
    updated_at = Column(DateTime(timezone=True), nullable=False)
    error_code = Column(String(64))


class FacebookReelJob(Base):
    __tablename__ = "facebook_reel_jobs"
    __table_args__ = (
        ForeignKeyConstraint(["post_id"], ["publishing_destinations.post_id"],
                             name="fk_fb_reel_destination", onupdate="RESTRICT", ondelete="RESTRICT"),
        ForeignKeyConstraint(
            ["post_id", "owner_user_id", "facebook_page_id", "media_asset_id", "platform", "media_type"],
            ["posts.id", "posts.owner_user_id", "posts.facebook_page_id", "posts.media_asset_id",
             "posts.platform", "posts.media_type"],
            name="fk_fb_reel_post", onupdate="RESTRICT", ondelete="RESTRICT"),
        ForeignKeyConstraint(
            ["owner_user_id", "facebook_page_id"],
            ["facebook_page_credentials.internal_user_id", "facebook_page_credentials.page_id"],
            name="fk_fb_reel_page", onupdate="RESTRICT", ondelete="RESTRICT"),
        ForeignKeyConstraint(
            ["media_asset_id", "owner_user_id", "media_type"],
            ["media_assets.id", "media_assets.owner_user_id", "media_assets.media_type"],
            name="fk_fb_reel_asset", onupdate="RESTRICT", ondelete="RESTRICT"),
        UniqueConstraint("remote_reel_id", name="uq_fb_reel_remote"),
        CheckConstraint("(credential_binding IS NULL OR length(credential_binding) = 64) "
                        "AND (content_binding IS NULL OR length(content_binding) = 64)",
                        name="ck_fb_reel_binding"),
        CheckConstraint("upload_url IS NULL OR (remote_reel_id IS NOT NULL AND "
                        "substr(upload_url, 1, 42) = 'https://rupload.facebook.com/video-upload/')",
                        name="ck_fb_reel_upload_url"),
        CheckConstraint("upload_started_at IS NULL OR remote_reel_id IS NOT NULL",
                        name="ck_fb_reel_upload_marker"),
        CheckConstraint("platform = 'facebook' AND media_type = 'reel' AND length(trim(facebook_page_id)) > 0",
                        name="ck_fb_reel_target"),
        CheckConstraint("state IN ('queued','initializing','uploading','publishing','verifying',"
                        "'published','failed','reconciliation_required','cancelled')", name="ck_fb_reel_state"),
        CheckConstraint("generation >= 0 AND attempt_count >= 0 AND upload_attempts BETWEEN 0 AND 3 "
                        "AND uploaded_bytes BETWEEN 0 AND 300000000",
                        name="ck_fb_reel_counters"),
        CheckConstraint("(lease_owner IS NULL AND lease_expires_at IS NULL) OR "
                        "(lease_owner IS NOT NULL AND length(trim(lease_owner)) > 0 AND lease_expires_at IS NOT NULL "
                        "AND generation > 0 AND state IN ('queued','initializing','uploading','publishing','verifying'))",
                        name="ck_fb_reel_lease"),
        CheckConstraint("(state IN ('queued','initializing','uploading','publishing','verifying')) "
                        "= (due_at IS NOT NULL)", name="ck_fb_reel_due"),
        CheckConstraint("(remote_reel_id IS NULL AND uploaded_bytes = 0 AND state IN "
                        "('queued','initializing','failed','cancelled','reconciliation_required')) OR "
                        "(remote_reel_id IS NOT NULL AND length(trim(remote_reel_id)) > 0 "
                        "AND state NOT IN ('queued','initializing'))", name="ck_fb_reel_remote"),
        CheckConstraint("(publish_started_at IS NOT NULL AND remote_reel_id IS NOT NULL AND state IN "
                        "('publishing','verifying','published','reconciliation_required')) OR "
                        "(publish_started_at IS NULL AND state NOT IN ('publishing','verifying','published'))",
                        name="ck_fb_reel_attempt"),
        CheckConstraint("(state = 'published') = (published_at IS NOT NULL) "
                        "AND (permalink IS NULL OR state = 'published')", name="ck_fb_reel_result"),
        Index("ix_fb_reel_due", "due_at", "post_id", postgresql_where=text("due_at IS NOT NULL")),
        Index("ix_fb_reel_lease", "lease_expires_at", postgresql_where=text("lease_expires_at IS NOT NULL")),
        Index("ix_fb_reel_page_attempt", "facebook_page_id", "publish_started_at"),
    )

    post_id = Column(Integer, primary_key=True, autoincrement=False)
    owner_user_id = Column(String(36), nullable=False)
    facebook_page_id = Column(String(255), nullable=False)
    media_asset_id = Column(Uuid(as_uuid=False), nullable=False)
    platform = Column(String(50), nullable=False, server_default=text("'facebook'"))
    media_type = Column(String(16), nullable=False, server_default=text("'reel'"))
    state = Column(String(32), nullable=False, server_default=text("'queued'"))
    remote_reel_id = Column(String(255))
    credential_binding = Column(String(64))
    content_binding = Column(String(64))
    upload_url = Column(String(512))
    upload_started_at = Column(DateTime(timezone=True))
    upload_attempts = Column(Integer, nullable=False, server_default=text("0"))
    deadline_at = Column(DateTime(timezone=True))
    uploaded_bytes = Column(BigInteger, nullable=False, server_default=text("0"))
    attempt_count = Column(Integer, nullable=False, server_default=text("0"))
    generation = Column(BigInteger, nullable=False, server_default=text("0"))
    lease_owner = Column(String(128))
    lease_expires_at = Column(DateTime(timezone=True))
    due_at = Column(DateTime(timezone=True), server_default=func.now())
    publish_started_at = Column(DateTime(timezone=True))
    published_at = Column(DateTime(timezone=True))
    permalink = Column(String(2048))
    error_code = Column(String(64))
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())


class FacebookVideoJob(Base):
    __tablename__ = "facebook_video_jobs"
    __table_args__ = (
        ForeignKeyConstraint(
            [
                "post_id",
                "owner_user_id",
                "facebook_page_id",
                "media_asset_id",
                "platform",
                "media_type",
            ],
            [
                "posts.id",
                "posts.owner_user_id",
                "posts.facebook_page_id",
                "posts.media_asset_id",
                "posts.platform",
                "posts.media_type",
            ],
            onupdate="RESTRICT",
            ondelete="RESTRICT",
            name="fk_facebook_video_jobs_post_binding",
        ),
        CheckConstraint(
            "platform = 'facebook'",
            name="ck_facebook_video_jobs_platform",
        ),
        CheckConstraint(
            "media_type = 'video'",
            name="ck_facebook_video_jobs_media_type",
        ),
        CheckConstraint(
            "state IN ('queued', 'processing', 'published', 'failed', "
            "'reconciliation_required', 'cancelled')",
            name="ck_facebook_video_jobs_state",
        ),
        CheckConstraint(
            "phase IN ('preflight', 'submitting', 'processing', "
            "'publishing', 'complete')",
            name="ck_facebook_video_jobs_phase",
        ),
        CheckConstraint(
            "(worker_lease_owner IS NULL AND worker_lease_expires_at IS NULL) "
            "OR (worker_lease_owner IS NOT NULL "
            "AND worker_lease_expires_at IS NOT NULL)",
            name="ck_facebook_video_jobs_lease_pair",
        ),
        CheckConstraint(
            "lease_generation >= 0 AND claim_count >= 0",
            name="ck_facebook_video_jobs_counters",
        ),
        CheckConstraint(
            "state <> 'published' OR "
            "(phase = 'complete' AND completed_at IS NOT NULL "
            "AND meta_publish_verified_at IS NOT NULL)",
            name="ck_facebook_video_jobs_published_complete",
        ),
        CheckConstraint(
            "meta_publish_verified_at IS NULL OR state = 'published'",
            name="ck_facebook_video_jobs_verified_published",
        ),
        CheckConstraint(
            "phase <> 'complete' OR state = 'published'",
            name="ck_facebook_video_jobs_complete_state",
        ),
        CheckConstraint(
            "state <> 'reconciliation_required' "
            "OR external_request_started_at IS NOT NULL",
            name="ck_facebook_video_jobs_reconciliation_started",
        ),
        CheckConstraint(
            "state <> 'processing' "
            "OR (external_request_started_at IS NOT NULL AND phase <> 'preflight')",
            name="ck_facebook_video_jobs_processing_started",
        ),
        CheckConstraint(
            "state <> 'queued' OR "
            "(phase = 'preflight' AND external_request_started_at IS NULL)",
            name="ck_facebook_video_jobs_queued_preflight",
        ),
        CheckConstraint(
            "phase <> 'submitting' OR external_request_started_at IS NOT NULL",
            name="ck_facebook_video_jobs_submitting_started",
        ),
        CheckConstraint(
            "state <> 'cancelled' OR external_request_started_at IS NULL",
            name="ck_facebook_video_jobs_cancelled_before_submit",
        ),
        Index(
            "ix_facebook_video_jobs_due",
            "state",
            "next_poll_at",
            "worker_lease_expires_at",
            postgresql_where=text("state IN ('queued', 'processing')"),
            sqlite_where=text("state IN ('queued', 'processing')"),
        ),
        Index(
            "ix_facebook_video_jobs_owner_state",
            "owner_user_id",
            "state",
            "created_at",
        ),
    )

    post_id = Column(Integer, primary_key=True)
    owner_user_id = Column(String(36), nullable=False)
    facebook_page_id = Column(String(255), nullable=False)
    media_asset_id = Column(Uuid(as_uuid=False), nullable=False)
    platform = Column(
        String(50),
        nullable=False,
        default="facebook",
        server_default=text("'facebook'"),
    )
    media_type = Column(
        String(16),
        nullable=False,
        default="video",
        server_default=text("'video'"),
    )
    state = Column(
        String(32),
        nullable=False,
        default="queued",
        server_default=text("'queued'"),
    )
    phase = Column(
        String(24),
        nullable=False,
        default="preflight",
        server_default=text("'preflight'"),
    )
    worker_lease_owner = Column(String(128), nullable=True)
    worker_lease_expires_at = Column(DateTime(timezone=True), nullable=True)
    lease_generation = Column(
        BigInteger,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    claim_count = Column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=func.current_timestamp(),
    )
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=func.current_timestamp(),
        server_default=func.current_timestamp(),
    )
    external_request_started_at = Column(DateTime(timezone=True), nullable=True)
    last_polled_at = Column(DateTime(timezone=True), nullable=True)
    next_poll_at = Column(DateTime(timezone=True), nullable=True)
    completed_at = Column(DateTime(timezone=True), nullable=True)
    meta_publish_verified_at = Column(DateTime(timezone=True), nullable=True)

    error_code = Column(String(64), nullable=True)
    error_message = Column(String(500), nullable=True)


class FacebookRetryRecoveryRecord(Base):
    __tablename__ = "facebook_retry_recoveries"
    __table_args__ = (
        Index("ix_facebook_retry_recoveries_post_id", "post_id"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    post_id = Column(
        Integer,
        ForeignKey("posts.id", ondelete="RESTRICT"),
        nullable=False,
    )
    prior_facebook_publish_started_at = Column(DateTime(timezone=True), nullable=False)
    recovered_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=func.current_timestamp(),
    )
    operator_name = Column(String(255), nullable=False)


class FacebookImageReconciliationAudit(Base):
    __tablename__ = "facebook_image_reconciliation_audit"
    __table_args__ = (
        UniqueConstraint("post_id", "facebook_post_id", name="uq_fb_image_reconcile_post_remote"),
        Index("ix_fb_image_reconcile_post_id", "post_id"),
    )

    id = Column(Uuid(as_uuid=False), primary_key=True, default=lambda: str(uuid4()))
    post_id = Column(Integer, ForeignKey("posts.id", ondelete="RESTRICT"), nullable=False)
    publishing_group_id = Column(Uuid(as_uuid=False), ForeignKey("publishing_groups.id", ondelete="RESTRICT"), nullable=False)
    facebook_post_id = Column(String(255), nullable=False)
    facebook_photo_id = Column(String(255), nullable=False)
    permalink = Column(String(2048), nullable=False)
    caption = Column(Text, nullable=False)
    published_at = Column(DateTime(timezone=True), nullable=False)
    evidence_hash = Column(String(64), nullable=False)
    operator_label = Column(String(255), nullable=False)
    database_operator = Column(String(255), nullable=False)
    reconciled_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc), server_default=func.current_timestamp())


class BackendSessionRecord(Base):
    __tablename__ = "backend_sessions"
    __table_args__ = (
        Index("ix_backend_sessions_internal_user_id", "internal_user_id"),
        UniqueConstraint(
            "session_id_hash",
            "internal_user_id",
            name="uq_backend_sessions_session_owner",
        ),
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


def _sync_constraints(prefix):
    return (
        ForeignKeyConstraint(
            ["owner_user_id", "instagram_account_id"],
            ["instagram_account_credentials.internal_user_id", "instagram_account_credentials.instagram_user_id"],
            name=f"fk_{prefix}_instagram", ondelete="RESTRICT", onupdate="RESTRICT"),
        ForeignKeyConstraint(
            ["owner_user_id", "facebook_page_id"],
            ["facebook_page_credentials.internal_user_id", "facebook_page_credentials.page_id"],
            name=f"fk_{prefix}_page", ondelete="RESTRICT", onupdate="RESTRICT"),
        CheckConstraint(
            "claim_generation >= 0 AND ((lease_owner IS NULL AND claimed_at IS NULL AND lease_expires_at IS NULL) "
            "OR (lease_owner IS NOT NULL AND length(trim(lease_owner)) > 0 AND claimed_at IS NOT NULL "
            "AND lease_expires_at IS NOT NULL AND lease_expires_at > claimed_at AND claim_generation > 0))",
            name=f"ck_{prefix}_lease"),
    )


class InstagramAutoSyncSettings(Base):
    __tablename__ = "instagram_auto_sync_settings"
    __table_args__ = (
        *_sync_constraints("ig_sync"),
        CheckConstraint("enabled = native_sharing_disabled_confirmed", name="ck_ig_sync_confirmation"),
        CheckConstraint("sync_photos OR sync_videos OR sync_reels", name="ck_ig_sync_preferences"),
        CheckConstraint(
            "(enabled AND activated_at IS NOT NULL AND next_poll_at IS NOT NULL AND next_poll_at >= activated_at) "
            "OR (NOT enabled AND activated_at IS NULL AND next_poll_at IS NULL AND lease_owner IS NULL)",
            name="ck_ig_sync_activation"),
        CheckConstraint("poll_failures >= 0", name="ck_ig_sync_failures"),
        Index("ix_ig_sync_poll", "next_poll_at", postgresql_where=text("enabled")),
    )

    owner_user_id = Column(String(36), ForeignKey("users.id", ondelete="RESTRICT"), primary_key=True)
    instagram_account_id = Column(String(255), nullable=False)
    facebook_page_id = Column(String(255), nullable=False)
    enabled = Column(Boolean, nullable=False, server_default=text("false"))
    sync_photos = Column(Boolean, nullable=False, server_default=text("true"))
    native_sharing_disabled_confirmed = Column(Boolean, nullable=False, server_default=text("false"))
    next_work_at = Column(DateTime(timezone=True))
    sync_videos = Column(Boolean, nullable=False, server_default=text("true"))
    sync_reels = Column(Boolean, nullable=False, server_default=text("true"))
    include_caption = Column(Boolean, nullable=False, server_default=text("true"))
    activated_at = Column(DateTime(timezone=True))
    last_polled_at = Column(DateTime(timezone=True))
    next_poll_at = Column(DateTime(timezone=True))
    rate_limited_until = Column(DateTime(timezone=True))
    poll_failures = Column(Integer, nullable=False, server_default=text("0"))
    claim_generation = Column(BigInteger, nullable=False, server_default=text("0"))
    lease_owner = Column(String(64))
    claimed_at = Column(DateTime(timezone=True))
    lease_expires_at = Column(DateTime(timezone=True))
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())


class InstagramAutoSyncItem(Base):
    __tablename__ = "instagram_auto_sync_items"
    __table_args__ = (
        *_sync_constraints("ig_sync_item"),
        UniqueConstraint("instagram_account_id", "instagram_media_id", "facebook_page_id",
                         name="uq_ig_sync_source_page"),
        UniqueConstraint("publishing_group_id", name="uq_ig_sync_group"),
        ForeignKeyConstraint(
            ["media_asset_id", "owner_user_id", "media_type"],
            ["media_assets.id", "media_assets.owner_user_id", "media_assets.media_type"],
            name="fk_ig_sync_asset", ondelete="RESTRICT", onupdate="RESTRICT"),
        ForeignKeyConstraint(
            ["publishing_group_id", "owner_user_id", "media_asset_id", "media_type"],
            ["publishing_groups.id", "publishing_groups.owner_user_id",
             "publishing_groups.media_asset_id", "publishing_groups.media_type"],
            name="fk_ig_sync_group_asset", ondelete="RESTRICT", onupdate="RESTRICT"),
        CheckConstraint("status NOT IN ('imported','submitted','published') OR media_asset_id IS NOT NULL",
                        name="ck_ig_sync_import"),
        ForeignKeyConstraint(
            ["publishing_group_id", "owner_user_id", "facebook_page_id", "media_type"],
            ["publishing_destinations.group_id", "publishing_destinations.owner_user_id",
             "publishing_destinations.facebook_page_id", "publishing_destinations.media_type"],
            name="fk_ig_sync_destination", ondelete="RESTRICT", onupdate="RESTRICT"),
        CheckConstraint("length(trim(instagram_media_id)) > 0 AND media_type IN ('image','video','reel')",
                        name="ck_ig_sync_source"),
        CheckConstraint("published_at > activated_at", name="ck_ig_sync_after_activation"),
        CheckConstraint("status IN ('pending','deferred','claimed','retry_wait','imported','submitted','published','skipped','failed')",
                        name="ck_ig_sync_status"),
        CheckConstraint("(status = 'claimed') = (lease_owner IS NOT NULL)", name="ck_ig_sync_claim"),
        CheckConstraint("attempt_count BETWEEN 0 AND 3 AND (status <> 'pending' OR attempt_count = 0) "
                        "AND (status <> 'claimed' OR attempt_count > 0) "
                        "AND (status = 'retry_wait') = (next_retry_at IS NOT NULL) "
                        "AND (status <> 'retry_wait' OR attempt_count BETWEEN 1 AND 2)",
                        name="ck_ig_sync_retry"),
        CheckConstraint("(status IN ('submitted','published') AND publishing_group_id IS NOT NULL) "
                        "OR (status NOT IN ('submitted','published') AND publishing_group_id IS NULL) "
                        "OR status = 'failed'", name="ck_ig_sync_submission"),
        Index("ix_ig_sync_history", "owner_user_id", "created_at", "id"),
        Index("ix_ig_sync_handoff", "owner_user_id", "status", "dispatch_after"),
        CheckConstraint("dispatch_attempts BETWEEN 0 AND 3 AND (dispatch_after IS NULL OR status = 'imported')",
                        name="ck_ig_sync_dispatch"),
        Index("ix_ig_sync_retry", "status", "next_retry_at"),
        Index("ix_ig_sync_lease", "lease_expires_at", postgresql_where=text("status = 'claimed'")),
    )

    id = Column(Uuid(as_uuid=False), primary_key=True, default=lambda: str(uuid4()))
    owner_user_id = Column(String(36), ForeignKey("instagram_auto_sync_settings.owner_user_id",
                                                ondelete="RESTRICT"), nullable=False)
    instagram_account_id = Column(String(255), nullable=False)
    facebook_page_id = Column(String(255), nullable=False)
    instagram_media_id = Column(String(255), nullable=False)
    media_asset_id = Column(Uuid(as_uuid=False))
    caption = Column(Text, nullable=False, server_default=text("''"))
    reason = Column(String(64))
    dispatch_after = Column(DateTime(timezone=True))
    dispatch_attempts = Column(Integer, nullable=False, server_default=text("0"))
    media_type = Column(String(16), nullable=False)
    activated_at = Column(DateTime(timezone=True), nullable=False)
    published_at = Column(DateTime(timezone=True), nullable=False)
    publishing_group_id = Column(Uuid(as_uuid=False))
    status = Column(String(16), nullable=False, server_default=text("'pending'"))
    attempt_count = Column(Integer, nullable=False, server_default=text("0"))
    next_retry_at = Column(DateTime(timezone=True))
    claim_generation = Column(BigInteger, nullable=False, server_default=text("0"))
    lease_owner = Column(String(64))
    claimed_at = Column(DateTime(timezone=True))
    lease_expires_at = Column(DateTime(timezone=True))
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())
