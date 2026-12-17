from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import (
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
    media_type: Literal["image", "video", "reel"]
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
            raise ValueError("Reel publishing is supported only for Instagram posts.")
        if self.platform == "facebook" and self.facebook_page_id is None:
            raise ValueError("Facebook posts require a facebook_page_id.")
        return self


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
