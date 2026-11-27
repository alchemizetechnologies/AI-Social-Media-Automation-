from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class PostCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    caption: str = Field(max_length=2200)
    platform: Literal["instagram", "facebook"]
    media_type: Literal["image", "video", "reel"]
    media_url: str | None = None
    image_url: str | None = None

    @model_validator(mode="after")
    def validate_media_fields(self):
        if not self.media_url and not self.image_url:
            raise ValueError("Provide media_url or the legacy image_url field.")
        if (
            self.media_url
            and self.image_url
            and self.media_url != self.image_url
        ):
            raise ValueError("media_url and image_url must refer to the same URL.")
        if self.platform == "facebook" and self.media_type == "reel":
            raise ValueError("Reel publishing is supported only for Instagram posts.")
        return self