from __future__ import annotations

from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, SecretStr, StringConstraints, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from intent_platform.application.run_timing import MIN_ACTION_RUN_LEASE

WorkerId = Annotated[
    str,
    StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}$"),
]
TenantId = Annotated[
    str,
    StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}$"),
]


class WorkerSettings(BaseSettings):
    """Strict MAS_* settings for the standalone turn-assembly process."""

    model_config = SettingsConfigDict(
        env_prefix="MAS_",
        case_sensitive=False,
        extra="ignore",
        frozen=True,
        strict=True,
    )

    worker_tenants: Annotated[tuple[TenantId, ...], NoDecode]
    worker_id: WorkerId
    env: Literal["local", "test", "development", "production"] = "local"
    worker_poll_seconds: Annotated[
        float,
        Field(gt=0, le=60, allow_inf_nan=False),
    ] = 0.5
    worker_lease_seconds: Annotated[
        float,
        Field(gt=0, le=600, allow_inf_nan=False),
    ] = 30.0
    worker_retry_seconds: Annotated[
        float,
        Field(gt=0, le=60, allow_inf_nan=False),
    ] = 1.0
    # The platform is read-only by ADR 0005. Turning this on lets the worker
    # change user roles and write conversation replies, so it must be an
    # explicit operator decision rather than a side effect of an upgrade.
    worker_action_path_enabled: bool = False
    openai_api_key: SecretStr | None = None
    openai_model: Annotated[
        str,
        StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}$"),
    ] = "gpt-5.6-luna"
    mongo_uri: SecretStr = SecretStr(
        "mongodb://localhost:27018/?replicaSet=rs0&directConnection=true"
    )
    mongo_database: Annotated[
        str,
        StringConstraints(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,62}$"),
    ] = "intent_platform"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    log_directory: Path = Path("logs")
    log_max_bytes: Annotated[int, Field(ge=1_024, le=104_857_600)] = 10_485_760
    log_backup_count: Annotated[int, Field(ge=1, le=20)] = 5
    log_console: bool = True
    otlp_http_endpoint: str | None = None

    @field_validator("otlp_http_endpoint", mode="before")
    @classmethod
    def empty_endpoint_is_unset(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("worker_tenants", mode="before")
    @classmethod
    def parse_tenant_allowlist(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        parts = value.split(",")
        if not parts or any(not part.strip() for part in parts):
            raise ValueError("MAS_WORKER_TENANTS must be a non-empty CSV allowlist")
        return tuple(part.strip() for part in parts)

    @model_validator(mode="after")
    def validate_runtime_relationships(self) -> WorkerSettings:
        if not self.worker_tenants:
            raise ValueError("MAS_WORKER_TENANTS cannot be empty")
        if len(self.worker_tenants) > 64:
            raise ValueError("MAS_WORKER_TENANTS cannot contain more than 64 tenants")
        if len(self.worker_tenants) != len(set(self.worker_tenants)):
            raise ValueError("MAS_WORKER_TENANTS cannot contain duplicates")
        if self.worker_lease_seconds <= self.worker_poll_seconds:
            raise ValueError("worker lease must be longer than the polling interval")
        if self.worker_action_path_enabled and self.openai_api_key is None:
            raise ValueError(
                "MAS_OPENAI_API_KEY is required when the action path is enabled"
            )
        if (
            self.worker_action_path_enabled
            and self.worker_lease_seconds < MIN_ACTION_RUN_LEASE.total_seconds()
        ):
            raise ValueError(
                "worker lease must be at least "
                f"{MIN_ACTION_RUN_LEASE.total_seconds():g} seconds when the action "
                "path is enabled"
            )
        return self
