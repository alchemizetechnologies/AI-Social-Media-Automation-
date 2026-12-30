from datetime import datetime, timezone
from typing import Literal
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictStr,
    field_validator,
    model_validator,
)


def _validate_facebook_page_id(value: str | None) -> str | None:
    if value is not None and (
        not value.strip()
        or value != value.strip()
        or len(value) > 255
        or any(ord(character) < 32 for character in value)
    ):
        raise ValueError("Provide a valid Facebook Page ID.")
    return value


class PostCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    caption: str = Field(max_length=2200)
    platform: Literal["instagram", "facebook"]
    media_type: Literal["image", "video", "reel", "text"]
    content_intent: Literal["feed", "story"] = "feed"
    media_url: str | None = None
    image_url: str | None = None
    media_asset_id: UUID | None = None
    facebook_page_id: StrictStr | None = Field(default=None, max_length=255)
    instagram_account_id: StrictStr | None = Field(
        default=None, max_length=64, pattern=r"^[0-9]+$"
    )

    @field_validator("facebook_page_id")
    @classmethod
    def validate_facebook_page_id(cls, value: str | None) -> str | None:
        return _validate_facebook_page_id(value)

    @model_validator(mode="after")
    def validate_media_fields(self):
        if self.media_type == "text":
            if self.platform != "facebook" or self.content_intent != "feed":
                raise ValueError("Facebook text-only posts are feed-only.")
            if self.media_url or self.image_url or self.media_asset_id is not None:
                raise ValueError("Facebook text-only posts cannot include media.")
            if not self.caption.strip():
                raise ValueError("Facebook text-only posts require a non-empty caption.")
            if self.facebook_page_id is None:
                raise ValueError("Facebook posts require a facebook_page_id.")
            return self
        if not self.media_url and not self.image_url and self.media_asset_id is None:
            raise ValueError(
                "Provide media_asset_id, media_url, or the legacy image_url field."
            )
        if (
            self.media_url
            and self.image_url
            and self.media_url != self.image_url
        ):
            raise ValueError("media_url and image_url must refer to the same URL.")
        if self.platform == "facebook" and self.media_type == "reel":
            if not isinstance(self, _PublishingChild) or not self.media_asset_id:
                raise ValueError("Facebook Reels require a registered asset and a publishing group.")
        if self.platform == "facebook" and self.facebook_page_id is None:
            raise ValueError("Facebook posts require a facebook_page_id.")
        if self.content_intent == "story" and self.media_type not in {"image", "video"}:
            raise ValueError("Stories support image or video assets only.")
        return self


class _PublishingChild(PostCreate):
    """Constructed only by the unified request, never a manual API input."""


class PublishingSchedule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scheduled_at: AwareDatetime | None = Field(description="ISO 8601 with UTC offset, or null for now.")

    @field_validator("scheduled_at", mode="before")
    @classmethod
    def require_timestamp(cls, value):
        if value is not None and not isinstance(value, datetime) and (
            not isinstance(value, str) or "T" not in value.upper()
        ):
            raise ValueError("Use an ISO 8601 timestamp with a timezone.")
        return value

    @field_validator("scheduled_at")
    @classmethod
    def normalize_utc(cls, value):
        if value is None:
            return None
        try:
            return value.astimezone(timezone.utc)
        except OverflowError:
            raise ValueError("Timestamp is outside the supported UTC range.") from None


class PublishingRetry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    destination_id: UUID

class InstagramStoryEligibilityConfirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: StrictStr = Field(min_length=1, max_length=255)
    evidence: StrictStr = Field(min_length=10, max_length=2048)


class PublishingRequest(PublishingSchedule):
    scheduled_at: AwareDatetime | None = None
    caption: StrictStr = Field(max_length=2200)
    media_asset_id: UUID | None = None
    media_type: Literal["image", "video", "reel", "text"]
    content_intent: Literal["feed", "story"] = "feed"
    facebook_page_id: StrictStr | None = Field(default=None, max_length=255)
    instagram_account_id: StrictStr | None = Field(default=None, max_length=64, pattern=r"^[0-9]+$")

    @model_validator(mode="after")
    def validate_targets(self):
        _validate_facebook_page_id(self.facebook_page_id)
        if self.media_type == "text":
            if self.facebook_page_id is None or self.instagram_account_id is not None or self.content_intent != "feed":
                raise ValueError("Facebook text-only publishing is Facebook feed-only.")
            if self.media_asset_id is not None or not self.caption.strip():
                raise ValueError("Facebook text-only posts require a non-empty caption and no media asset.")
            return self
        if self.facebook_page_id is None and self.instagram_account_id is None:
            raise ValueError("Select a Facebook Page, an Instagram account, or both.")
        if self.content_intent == "story" and self.media_type not in {"image", "video"}:
            raise ValueError("Stories support image or video assets only.")
        return self

    def children(self):
        common = dict(caption=self.caption, media_asset_id=self.media_asset_id,
                      media_type=self.media_type, content_intent=self.content_intent)
        if self.facebook_page_id is not None:
            yield _PublishingChild(platform="facebook", facebook_page_id=self.facebook_page_id, **common)
        if self.instagram_account_id is not None:
            yield PostCreate(platform="instagram", instagram_account_id=self.instagram_account_id, **common)


class FacebookPageTargetUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    facebook_page_id: StrictStr = Field(min_length=1, max_length=255)

    @field_validator("facebook_page_id")
    @classmethod
    def validate_facebook_page_id(cls, value: str) -> str:
        validated = _validate_facebook_page_id(value)
        if validated is None:
            raise ValueError("Provide a valid Facebook Page ID.")
        return validated


class InstagramConnectionStartResponse(BaseModel):
    continuation_url: Literal["/integrations/instagram/continue"]


class InstagramAccountConnectionResponse(BaseModel):
    account_id: str
    username: str | None
    account_type: str | None
    granted_permissions: list[str]
    token_expires_at: datetime | None
    business_connection_id: str | None = None
    token_expiry_kind: Literal["finite", "never"] | None = None


class InstagramConnectionsResponse(BaseModel):
    connections: list[InstagramAccountConnectionResponse]


class AutoSyncPreferences(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    sync_photos: bool = True
    sync_videos: bool = True
    sync_reels: bool = True
    include_caption: bool = True

    @model_validator(mode="after")
    def validate_types(self):
        if not (self.sync_photos or self.sync_videos or self.sync_reels):
            raise ValueError("Select at least one media type or disable sync.")
        return self


class AutoSyncSettingsRequest(AutoSyncPreferences):
    instagram_account_id: str = Field(pattern=r"^[0-9]+$", max_length=64)
    facebook_page_id: str = Field(min_length=1, max_length=255)

    @field_validator("facebook_page_id")
    @classmethod
    def validate_page(cls, value):
        return _validate_facebook_page_id(value)


class AutoSyncEnableRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    native_sharing_disabled: bool = Field(description="Confirm Instagram's native Facebook sharing is off.")


class AutoSyncSettingsResponse(AutoSyncPreferences):
    native_sharing_disabled_confirmed: bool = False
    instagram_account_id: str | None = None
    facebook_page_id: str | None = None
    globally_enabled: bool
    enabled: bool = False
    activated_at: AwareDatetime | None = None
    last_polled_at: AwareDatetime | None = None
    next_poll_at: AwareDatetime | None = None


class AutoSyncHistoryItem(BaseModel):
    id: UUID
    media_asset_id: UUID | None
    reason: str | None
    publishing_status: str | None
    publishing_attempts: int
    instagram_account_id: str
    instagram_media_id: str
    facebook_page_id: str
    media_type: Literal["image", "video", "reel"]
    published_at: AwareDatetime
    status: str
    attempt_count: int
    next_retry_at: AwareDatetime | None
    publishing_group_id: UUID | None
    created_at: AwareDatetime


class AutoSyncHistory(BaseModel):
    items: list[AutoSyncHistoryItem]
    page: int
    page_size: int
    total: int
