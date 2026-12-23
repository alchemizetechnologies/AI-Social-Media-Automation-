"""Phase 1 campaign validation schemas; no API routes are defined here."""

from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator


class CampaignCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=255)
    description: str | None = None
    start_date: AwareDatetime
    end_date: AwareDatetime

    @field_validator("name")
    @classmethod
    def non_empty_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Campaign name must not be empty.")
        return value

    @model_validator(mode="after")
    def valid_range(self):
        if self.end_date < self.start_date:
            raise ValueError("Campaign end_date must be greater than or equal to start_date.")
        return self


class CampaignUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = None
    start_date: AwareDatetime | None = None
    end_date: AwareDatetime | None = None

    @field_validator("name")
    @classmethod
    def non_empty_update_name(cls, value: str | None) -> str | None:
        if value is None:
            return value
        value = value.strip()
        if not value:
            raise ValueError("Campaign name must not be empty.")
        return value


class CampaignPostCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    post_id: int = Field(gt=0)
    publishing_group_id: UUID | None = None


class CampaignPostScheduleUpdate(BaseModel):
    """Placeholder for future API use; scheduling remains on PublishingGroup."""

    model_config = ConfigDict(extra="forbid")

    scheduled_at: AwareDatetime


class CampaignPostUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scheduled_at: AwareDatetime | None = None
    caption: str | None = Field(default=None, max_length=2200)
