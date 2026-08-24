from __future__ import annotations

import argparse
import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol, cast

from intent_platform.application.default_action_policies import default_action_scenario
from intent_platform.application.default_read_only_scenario import (
    DEFAULT_MAX_OUTPUT_TOKENS,
    DEFAULT_MODEL_NAME,
    default_scenario,
)
from intent_platform.application.scenario_lifecycle import (
    ScenarioLifecycleApplicationService,
)
from intent_platform.application.scenario_versions import (
    ACTION_RUNTIME_ASSIGNMENT,
    READ_RUNTIME_ASSIGNMENT,
    immutable_scenario_definition,
)
from intent_platform.domain.base import VersionedRef, fingerprint_text
from intent_platform.domain.enums import ReceiptStatus
from intent_platform.domain.scenario_lifecycle import (
    ScenarioAdminPrincipal,
    ScenarioAdminRole,
    ScenarioLifecycleReceipt,
)
from intent_platform.domain.scenarios import (
    ScenarioDefinition,
    ScenarioLifecycleStatus,
    ScenarioPublicationStatus,
)
from intent_platform.storage.mongo_scenarios import MongoScenarioVersionRepository
from intent_platform.storage.mongo_seed import (
    DEFAULT_MONGO_DATABASE,
    DEFAULT_MONGO_URI,
    MongoSeedDriverUnavailable,
)
from intent_platform.storage.tenant import require_tenant_id


class _Database(Protocol):
    def __getitem__(self, name: str) -> object: ...


class _Client(Protocol):
    def __getitem__(self, name: str) -> _Database: ...

    def start_session(self) -> object: ...

    def close(self) -> None: ...


_ClientFactory = Callable[..., _Client]
Clock = Callable[[], datetime]


def _system_utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True, slots=True)
class ScenarioSeedSummary:
    tenants: int
    versions: int
    receipts: int


def render_scenario_seed_summary(summary: ScenarioSeedSummary) -> str:
    return (
        "Scenario seed complete: "
        f"tenants={summary.tenants} versions={summary.versions} "
        f"receipts={summary.receipts}"
    )


def seed_default_scenarios(
    database: _Database,
    client: _Client,
    *,
    tenant_ids: tuple[str, ...],
    model_name: str = DEFAULT_MODEL_NAME,
    max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS,
    clock: Clock = _system_utc_now,
) -> ScenarioSeedSummary:
    """Install both code-owned runtime lanes through authorized receipt chains."""

    tenants = tuple(require_tenant_id(tenant_id) for tenant_id in tenant_ids)
    if not tenants or len(tenants) != len(set(tenants)):
        raise ValueError("scenario seed tenants must be non-empty and unique")
    deployment_at = _deployment_clock_value(clock())
    receipts: list[ScenarioLifecycleReceipt] = []
    for tenant_id in tenants:
        definitions = (
            (
                READ_RUNTIME_ASSIGNMENT,
                immutable_scenario_definition(
                    default_scenario(
                        tenant_id,
                        model_name=model_name,
                        max_output_tokens=max_output_tokens,
                    )
                ),
            ),
            (
                ACTION_RUNTIME_ASSIGNMENT,
                immutable_scenario_definition(
                    default_action_scenario(
                        tenant_id,
                        model_name=model_name,
                        max_output_tokens=max_output_tokens,
                    )
                ),
            ),
        )
        for assignment_key, definition in definitions:
            receipts.extend(
                _seed_lane(
                    database,
                    client,
                    tenant_id=tenant_id,
                    assignment_key=assignment_key,
                    definition=definition,
                    deployment_at=deployment_at,
                )
            )
    return ScenarioSeedSummary(
        tenants=len(tenants),
        versions=len(tenants) * 2,
        receipts=len(receipts),
    )


def _seed_lane(
    database: _Database,
    client: _Client,
    *,
    tenant_id: str,
    assignment_key: str,
    definition: ScenarioDefinition,
    deployment_at: datetime,
) -> tuple[ScenarioLifecycleReceipt, ...]:
    repository = MongoScenarioVersionRepository(
        cast(Any, database),
        cast(Any, client),
        tenant_id=tenant_id,
        assignment_key=assignment_key,
    )

    def store_factory(requested_tenant_id: str) -> MongoScenarioVersionRepository:
        if requested_tenant_id != tenant_id:
            raise ValueError("scenario seed store crossed tenant scope")
        return repository

    service = ScenarioLifecycleApplicationService(store_factory=store_factory)
    execution_at = _lane_execution_instant(
        repository,
        target_ref=definition.scenario_ref,
        deployment_at=deployment_at,
    )
    principal = ScenarioAdminPrincipal(
        tenant_id=tenant_id,
        actor_id="system-scenario-seed",
        role=ScenarioAdminRole.OWNER,
        authenticator_ref=VersionedRef(
            kind="authenticator",
            definition_id="system-scenario-seed",
            version="1.0.0",
            fingerprint=fingerprint_text("authenticator:system-scenario-seed:1.0.0"),
        ),
        authenticated_at=execution_at,
    )
    key_prefix = (
        f"scenario-seed-{assignment_key}-"
        f"{definition.scenario_ref.canonical_fingerprint()[:24]}"
    )
    created = service.create_draft(
        principal=principal,
        definition=definition,
        idempotency_key=f"{key_prefix}-create",
        now=execution_at,
    )
    published = service.publish(
        principal=principal,
        scenario_ref=definition.scenario_ref,
        expected_revision=1,
        idempotency_key=f"{key_prefix}-publish",
        now=execution_at,
    )
    activated = service.activate(
        principal=principal,
        scenario_ref=definition.scenario_ref,
        expected_revision=2,
        idempotency_key=f"{key_prefix}-activate",
        now=execution_at,
    )
    receipts = (created, published, activated)
    if any(receipt.status != ReceiptStatus.COMPLETED for receipt in receipts):
        raise RuntimeError("scenario seed did not complete its lifecycle chain")
    return receipts


def seed_scenario_mongo(
    *,
    uri: str,
    database_name: str,
    tenant_ids: tuple[str, ...],
    model_name: str,
    max_output_tokens: int,
    client_factory: _ClientFactory | None = None,
    clock: Clock = _system_utc_now,
) -> ScenarioSeedSummary:
    factory = client_factory or _load_client_factory()
    client = factory(uri, tz_aware=True)
    try:
        return seed_default_scenarios(
            client[database_name],
            client,
            tenant_ids=tenant_ids,
            model_name=model_name,
            max_output_tokens=max_output_tokens,
            clock=clock,
        )
    finally:
        client.close()


def _lane_execution_instant(
    repository: MongoScenarioVersionRepository,
    *,
    target_ref: VersionedRef,
    deployment_at: datetime,
) -> datetime:
    observed = _ceil_millisecond(deployment_at)
    assignment = repository.get_active_assignment()
    if assignment is None or assignment.scenario_ref == target_ref:
        return observed
    if assignment.scenario_ref is None or assignment.scenario_state_revision is None:
        raise RuntimeError("scenario seed found an incomplete active assignment")
    active = repository.get_version(assignment.scenario_ref)
    if (
        active is None
        or active.state_revision != assignment.scenario_state_revision
        or active.lifecycle_status != ScenarioLifecycleStatus.ACTIVE
        or active.publication_status != ScenarioPublicationStatus.PUBLISHED
    ):
        raise RuntimeError("scenario seed found an inconsistent active assignment")
    return max(observed, active.created_at + timedelta(milliseconds=1))


def _deployment_clock_value(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("scenario seed clock must return a timezone-aware datetime")
    return value.astimezone(UTC)


def _ceil_millisecond(value: datetime) -> datetime:
    remainder = value.microsecond % 1_000
    if remainder == 0:
        return value
    return value + timedelta(microseconds=1_000 - remainder)


def _load_client_factory() -> _ClientFactory:
    try:
        from pymongo import MongoClient
    except (ImportError, ModuleNotFoundError) as exc:
        raise MongoSeedDriverUnavailable() from exc
    return cast(_ClientFactory, MongoClient)


def _argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Seed durable code-owned scenario runtime assignments."
    )
    parser.add_argument("--uri", default=os.environ.get("MAS_MONGO_URI", DEFAULT_MONGO_URI))
    parser.add_argument(
        "--database",
        default=os.environ.get("MAS_MONGO_DATABASE", DEFAULT_MONGO_DATABASE),
    )
    parser.add_argument(
        "--tenants",
        default=os.environ.get("MAS_TENANTS", "tenant-a,tenant-b"),
    )
    parser.add_argument(
        "--model",
        default=os.environ.get("MAS_OPENAI_MODEL", DEFAULT_MODEL_NAME),
    )
    parser.add_argument(
        "--max-output-tokens",
        type=int,
        default=int(
            os.environ.get("MAS_OPENAI_MAX_OUTPUT_TOKENS", DEFAULT_MAX_OUTPUT_TOKENS)
        ),
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    arguments = _argument_parser().parse_args(argv)
    tenants = tuple(
        tenant.strip() for tenant in arguments.tenants.split(",") if tenant.strip()
    )
    summary = seed_scenario_mongo(
        uri=arguments.uri,
        database_name=arguments.database,
        tenant_ids=tenants,
        model_name=arguments.model,
        max_output_tokens=arguments.max_output_tokens,
    )
    print(render_scenario_seed_summary(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
