from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field, SecretStr, StringConstraints, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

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
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
        frozen=True,
        strict=True,
    )

    worker_tenants: Annotated[tuple[TenantId, ...], NoDecode]
    worker_id: WorkerId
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
    mongo_uri: SecretStr = SecretStr(
        "mongodb://localhost:27018/?replicaSet=rs0&directConnection=true"
    )
    mongo_database: Annotated[
        str,
        StringConstraints(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,62}$"),
    ] = "intent_platform"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"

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
        return self
