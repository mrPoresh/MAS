from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Literal

from pydantic import Field, SecretStr, StringConstraints, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class RuntimeEnvironment(StrEnum):
    LOCAL = "local"
    TEST = "test"
    DEVELOPMENT = "development"
    PRODUCTION = "production"


class AppSettings(BaseSettings):
    """MAS_* runtime configuration loaded without exporting secret values."""

    model_config = SettingsConfigDict(
        env_prefix="MAS_",
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
        frozen=True,
    )

    env: RuntimeEnvironment = RuntimeEnvironment.LOCAL
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    mongo_uri: SecretStr = SecretStr(
        "mongodb://localhost:27018/?replicaSet=rs0&directConnection=true"
    )
    mongo_database: Annotated[
        str,
        StringConstraints(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,62}$"),
    ] = "intent_platform"
    mongo_timeout_ms: Annotated[int, Field(ge=100, le=30_000)] = 5_000
    openai_api_key: SecretStr | None = Field(default=None, repr=False)
    openai_model: Annotated[
        str,
        StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,119}$"),
    ] = "gpt-5.6-luna"
    openai_timeout_seconds: Annotated[float, Field(ge=0.1, le=120.0)] = 30.0
    openai_max_output_tokens: Annotated[int, Field(ge=128, le=8_192)] = 2_048
    local_ingress_token: SecretStr | None = Field(default=None, repr=False)
    ingress_source: Annotated[
        str,
        StringConstraints(pattern=r"^[a-z][a-z0-9_.-]{1,63}$"),
    ] = "local-api"
    # A 12,000-code-point message may legally use two JSON surrogate escapes
    # per non-BMP character (12 bytes each), plus the request envelope. Keep
    # the byte ceiling above that worst case so it never contradicts the
    # public character limit.
    ingress_max_request_bytes: Annotated[
        int,
        Field(ge=196_608, le=1_048_576),
    ] = 196_608
    # History and current turn are each capped at 12k characters. A client may
    # legally encode non-BMP characters as 12-byte JSON surrogate pairs.
    simulator_max_request_bytes: Annotated[
        int,
        Field(ge=393_216, le=1_048_576),
    ] = 393_216

    @field_validator("openai_api_key", "local_ingress_token", mode="before")
    @classmethod
    def empty_secret_is_unset(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @model_validator(mode="after")
    def require_safe_local_ingress_token(self) -> AppSettings:
        if self.env == RuntimeEnvironment.TEST:
            return self
        token = (
            self.local_ingress_token.get_secret_value().strip()
            if self.local_ingress_token is not None
            else ""
        )
        normalized = token.casefold().replace("_", "-")
        placeholder = normalized in {
            "changeme",
            "change-me",
            "replace-me",
            "placeholder",
        } or normalized.startswith(("replace-with-", "your-token"))
        if len(token) < 32 or placeholder:
            raise ValueError(
                "MAS_LOCAL_INGRESS_TOKEN must be a non-placeholder value "
                "of at least 32 characters outside tests"
            )
        return self
