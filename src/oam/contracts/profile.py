from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, PositiveInt, field_validator, model_validator

from oam.config import ProfileEvidencePacking
from oam.profiles.schema import normalize_response_schema


class FrozenContract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ProfilePackingDetails(FrozenContract):
    requested: ProfileEvidencePacking
    applied: ProfileEvidencePacking
    grouped_facts: int
    memory_tokens: int
    input_tokens: int | None
    fallback_reason: str | None


class ProfileHistoryItem(FrozenContract):
    packing: ProfilePackingDetails | None = None
    profile_revision: PositiveInt
    updated_at: str | None
    changed_at: str | None
    previous_content: str | None
    instruction: str | None
    references: list[dict[str, Any]]
    omitted: list[dict[str, str]]


class ProfileHistoryPage(FrozenContract):
    items: list[ProfileHistoryItem]
    next_after: PositiveInt | None
    policy_epoch: int


class ProfileOutputRequest(FrozenContract):
    response_schema: dict[str, Any] | None = Field(
        default=None,
        description="Optional object JSON Schema for a custom instruction. "
        "On refresh, omit to inherit the saved schema or send null to clear it.",
    )

    @field_validator("response_schema")
    @classmethod
    def validate_response_schema(cls, value: dict | None) -> dict | None:
        return normalize_response_schema(value) if value is not None else None


class ProfileCreate(ProfileOutputRequest):
    profile_id: str | None = Field(
        default=None, min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$"
    )
    name: str | None = Field(default=None, min_length=1, max_length=128)
    instruction: str | None = Field(default=None, min_length=1)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str | None) -> str | None:
        if value is not None:
            value = value.strip()
            if not value or "\x00" in value:
                raise ValueError(
                    "name must contain visible text and cannot contain a null character"
                )
        return value

    @model_validator(mode="after")
    def validate_identity(self) -> "ProfileCreate":
        if self.response_schema is not None and self.instruction is None:
            raise ValueError("response_schema requires an instruction")
        if (self.profile_id is None) == (self.name is None):
            raise ValueError("provide exactly one of name and profile_id")
        return self

    @field_validator("instruction")
    @classmethod
    def normalize_instruction(cls, value: str | None) -> str | None:
        return ProfileRefreshRequest.normalize_instruction(value)


class ProfilePolicyPatch(FrozenContract):
    evidence_packing: ProfileEvidencePacking | None = Field(
        default=None,
        description="For the built-in Profile with default instructions. "
        "Send null to inherit the parent preference.",
    )
    mode: Literal["full", "incremental"] | None = None
    refresh_cron: str | None = None
    full_refresh_cron: str | None = None
    refresh_after_consolidation: bool | None = None
    min_refresh_interval_seconds: int | None = Field(default=None, ge=0)

    @field_validator("refresh_cron", "full_refresh_cron")
    @classmethod
    def strip_cron(cls, value: str | None) -> str | None:
        # Empty disables the inherited cron; null releases the override.
        return value.strip() if value is not None else None


class SavedProfilePolicyPatch(ProfilePolicyPatch, ProfileOutputRequest):
    instruction: str | None = Field(
        default=None, min_length=1, description="Send null to reset instruction and schema."
    )

    @field_validator("instruction")
    @classmethod
    def normalize_instruction(cls, value: str | None) -> str | None:
        return ProfileRefreshRequest.normalize_instruction(value)


class ProfileRefreshRequest(ProfileOutputRequest):
    evidence_packing: ProfileEvidencePacking | None = Field(
        default=None,
        description="For this refresh of the built-in Profile with default instructions only. "
        "Omit to use the configured default.",
    )
    mode: Literal["full", "incremental"] = "incremental"
    instruction: str | None = Field(default=None, min_length=1)
    reset_instruction: bool = False

    @field_validator("instruction")
    @classmethod
    def normalize_instruction(cls, value: str | None) -> str | None:
        if value is not None:
            value = value.strip()
            if not value:
                raise ValueError("instruction cannot be blank")
            if "\x00" in value:
                raise ValueError("instruction cannot contain a null character")
        return value

    @model_validator(mode="after")
    def validate_instruction(self) -> "ProfileRefreshRequest":
        if self.evidence_packing is not None and (
            self.instruction is not None or self.response_schema is not None
        ):
            raise ValueError("evidence_packing requires default instructions")
        if self.response_schema is not None and self.reset_instruction:
            raise ValueError("response_schema cannot be combined with reset_instruction")
        if self.instruction is not None and self.reset_instruction:
            raise ValueError("instruction and reset_instruction cannot be combined")
        return self


class ProfileGenerateRequest(ProfileOutputRequest):
    instruction: str = Field(min_length=1)

    @field_validator("instruction")
    @classmethod
    def normalize_instruction(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("instruction cannot be blank")
        return value


class ProfileRefreshUnchanged(FrozenContract):
    status: Literal["unchanged"] = "unchanged"
    profile_revision: PositiveInt
    generation_calls: Literal[0] = 0


class ProfileRefreshAccepted(FrozenContract):
    status: Literal["accepted"] = "accepted"
    operation_id: str = Field(min_length=1)


class ProfileDataRequest(FrozenContract):
    profile_data_id: str = Field(min_length=1, max_length=256)
    subtype: Literal["basic-profile/v1", "preferences/v1", "structured/v1"]
    source_revision: str | None = None
    as_of: str | None = None
    content: dict[str, Any]
