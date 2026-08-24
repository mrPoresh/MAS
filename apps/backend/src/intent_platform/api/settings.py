from __future__ import annotations

from enum import StrEnum
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, SecretStr, StringConstraints, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

# Deliberately duplicated from the worker's settings rather than imported: the
# API must not depend on the worker package. Both processes constrain a tenant
# the same way because it is the same identifier, not because they share code.
TenantId = Annotated[
    str,
    StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}$"),
]


class RuntimeEnvironment(StrEnum):
    LOCAL = "local"
    TEST = "test"
    DEVELOPMENT = "development"
    PRODUCTION = "production"


class AppSettings(BaseSettings):
    """MAS_* runtime configuration loaded without exporting secret values."""

    model_config = SettingsConfigDict(
        env_prefix="MAS_",
        case_sensitive=False,
        extra="ignore",
        frozen=True,
    )

    env: RuntimeEnvironment = RuntimeEnvironment.LOCAL
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    log_directory: Path = Path("logs")
    log_max_bytes: Annotated[int, Field(ge=1_024, le=104_857_600)] = 10_485_760
    log_backup_count: Annotated[int, Field(ge=1, le=20)] = 5
    log_console: bool = True
    otlp_http_endpoint: str | None = None
    # Which brands this deployment serves. Required, and deliberately without a
    # default: a tenant is a security boundary, and a boundary that falls back
    # to "whatever the caller typed" when unset is not one. Until this existed a
    # header typo minted a brand - `tenat-a` silently owned three users.
    tenants: Annotated[tuple[TenantId, ...], NoDecode]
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
    # Admin authority is derived from a matched server-owned credential. The
    # optional tester token may be omitted, in which case local ingress is a
    # backwards-compatible TESTER credential only. OWNER never falls back.
    local_admin_tester_token: SecretStr | None = Field(default=None, repr=False)
    local_admin_owner_token: SecretStr | None = Field(default=None, repr=False)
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

    @field_validator("tenants", mode="before")
    @classmethod
    def parse_tenant_allowlist(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        parts = value.split(",")
        if not parts or any(not part.strip() for part in parts):
            raise ValueError("MAS_TENANTS must be a non-empty CSV allowlist")
        return tuple(part.strip() for part in parts)

    @field_validator(
        "openai_api_key",
        "local_ingress_token",
        "local_admin_tester_token",
        "local_admin_owner_token",
        "otlp_http_endpoint",
        mode="before",
    )
    @classmethod
    def empty_secret_is_unset(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @model_validator(mode="after")
    def validate_tenant_allowlist(self) -> AppSettings:
        if not self.tenants:
            raise ValueError("MAS_TENANTS cannot be empty")
        if len(self.tenants) > 64:
            raise ValueError("MAS_TENANTS cannot contain more than 64 tenants")
        if len(self.tenants) != len(set(self.tenants)):
            raise ValueError("MAS_TENANTS cannot contain duplicates")
        return self

    def serves_tenant(self, tenant_id: str) -> bool:
        """Exact membership. A tenant is never matched loosely or case-folded.

        Case folding here would make `Tenant-A` and `tenant-a` the same brand at
        the boundary while staying different strings in every index, cache key
        and idempotency key downstream.
        """

        return tenant_id in self.tenants

    @model_validator(mode="after")
    def require_safe_local_credentials(self) -> AppSettings:
        credentials = {
            "MAS_LOCAL_INGRESS_TOKEN": self.local_ingress_token,
            "MAS_LOCAL_ADMIN_TESTER_TOKEN": self.local_admin_tester_token,
            "MAS_LOCAL_ADMIN_OWNER_TOKEN": self.local_admin_owner_token,
        }
        if self.env != RuntimeEnvironment.TEST:
            for name, secret in credentials.items():
                if name != "MAS_LOCAL_INGRESS_TOKEN" and secret is None:
                    continue
                token = secret.get_secret_value().strip() if secret is not None else ""
                normalized = token.casefold().replace("_", "-")
                placeholder = normalized in {
                    "changeme",
                    "change-me",
                    "replace-me",
                    "placeholder",
                } or normalized.startswith(("replace-with-", "your-token"))
                if len(token) < 32 or placeholder:
                    raise ValueError(
                        f"{name} must be a non-placeholder value of at least "
                        "32 characters outside tests"
                    )

        configured = {
            name: secret.get_secret_value()
            for name, secret in credentials.items()
            if secret is not None
        }
        names = tuple(configured)
        for index, first_name in enumerate(names):
            for second_name in names[index + 1 :]:
                if configured[first_name] == configured[second_name]:
                    raise ValueError(
                        f"{first_name} and {second_name} must be distinct credentials"
                    )
        return self
