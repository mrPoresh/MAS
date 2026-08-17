from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from typing import Annotated, TypeAlias

from pydantic import AfterValidator, BaseModel, ConfigDict, StringConstraints

OpaqueId = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=160),
]
ReasonCode = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=120),
]
Fingerprint = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
SchemaVersion = Annotated[str, StringConstraints(pattern=r"^[0-9]+\.[0-9]+$")]
JsonScalar: TypeAlias = str | int | float | bool | None


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("datetime must be timezone-aware")
    return value.astimezone(timezone.utc)


UtcDateTime = Annotated[datetime, AfterValidator(_as_utc)]


class ContractModel(BaseModel):
    """Base for immutable domain data crossing a trust boundary."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    def canonical_fingerprint(self) -> Fingerprint:
        payload = json.dumps(
            self.model_dump(mode="json"),
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()


class TenantScope(ContractModel):
    tenant_id: OpaqueId


class VersionedRef(ContractModel):
    kind: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_.-]{1,63}$")]
    definition_id: OpaqueId
    version: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    fingerprint: Fingerprint


class ArtifactMeta(ContractModel):
    artifact_id: OpaqueId
    schema_version: SchemaVersion = "1.0"
    tenant_id: OpaqueId
    run_id: OpaqueId
    created_at: UtcDateTime


class ArtifactRef(ContractModel):
    artifact_id: OpaqueId
    artifact_kind: Annotated[
        str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{1,79}$")
    ]
    tenant_id: OpaqueId
    run_id: OpaqueId
    fingerprint: Fingerprint


def fingerprint_artifact_refs(refs: tuple[ArtifactRef, ...]) -> Fingerprint:
    """Fingerprint a set of artifact references in a stable, order-independent way."""

    payload = json.dumps(
        sorted(
            (ref.model_dump(mode="json") for ref in refs),
            key=lambda item: (
                item["tenant_id"],
                item["run_id"],
                item["artifact_kind"],
                item["artifact_id"],
                item["fingerprint"],
            ),
        ),
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


class ArtifactModel(ContractModel):
    meta: ArtifactMeta

    def to_ref(self) -> ArtifactRef:
        return ArtifactRef(
            artifact_id=self.meta.artifact_id,
            artifact_kind=_artifact_kind(type(self).__name__),
            tenant_id=self.meta.tenant_id,
            run_id=self.meta.run_id,
            fingerprint=self.canonical_fingerprint(),
        )


def fingerprint_text(value: str) -> Fingerprint:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _artifact_kind(class_name: str) -> str:
    first_pass = re.sub(r"(.)([A-Z][a-z]+)", r"\1_\2", class_name)
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", first_pass).lower()
