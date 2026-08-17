from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .errors import InvalidLookupKey, TenantScopeMismatch, TenantScopeRequired


def require_tenant_id(tenant_id: str | None) -> str:
    """Validate tenant scope before constructing any persistence key or query."""

    if tenant_id is None or not isinstance(tenant_id, str) or not tenant_id.strip():
        raise TenantScopeRequired()
    normalized = tenant_id.strip()
    if len(normalized) > 160:
        raise TenantScopeRequired()
    return normalized


def require_opaque_lookup_id(value: object, *, field_name: str) -> str:
    """Accept an exact scalar identifier, never a Mongo operator document."""

    if type(value) is not str:
        raise InvalidLookupKey(field_name)
    normalized = value.strip()
    if not 1 <= len(normalized) <= 160:
        raise InvalidLookupKey(field_name)
    return normalized


def assert_tenant_scope(expected_tenant_id: str, actual_tenant_id: str) -> None:
    expected = require_tenant_id(expected_tenant_id)
    actual = require_tenant_id(actual_tenant_id)
    if expected != actual:
        raise TenantScopeMismatch(expected, actual)


def tenant_filter(
    tenant_id: str,
    criteria: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a query that cannot silently replace or omit its tenant scope."""

    scoped_tenant_id = require_tenant_id(tenant_id)
    result: dict[str, Any] = {"tenant_id": scoped_tenant_id}
    if criteria is None:
        return result

    requested_tenant_id = criteria.get("tenant_id")
    if requested_tenant_id is not None:
        if not isinstance(requested_tenant_id, str):
            raise TenantScopeMismatch(scoped_tenant_id, repr(requested_tenant_id))
        assert_tenant_scope(scoped_tenant_id, requested_tenant_id)
    result.update({key: value for key, value in criteria.items() if key != "tenant_id"})
    return result
