from __future__ import annotations


class IdentityRepositoryError(RuntimeError):
    """Base failure for trusted user identity persistence and resolution."""


class TenantScopeRequired(IdentityRepositoryError):
    def __init__(self) -> None:
        super().__init__("tenant scope is required")


class TenantScopeMismatch(IdentityRepositoryError):
    def __init__(self, expected_tenant_id: str, actual_tenant_id: str) -> None:
        self.expected_tenant_id = expected_tenant_id
        self.actual_tenant_id = actual_tenant_id
        super().__init__(
            "tenant scope mismatch: "
            f"expected {expected_tenant_id!r}, got {actual_tenant_id!r}"
        )


class TrustedLookupEmailMissing(IdentityRepositoryError):
    def __init__(self, tenant_id: str, source_event_id: str) -> None:
        self.tenant_id = tenant_id
        self.source_event_id = source_event_id
        super().__init__(
            "trusted lookup email is missing for "
            f"tenant {tenant_id!r}, event {source_event_id!r}"
        )


class InvalidLookupKey(IdentityRepositoryError):
    def __init__(self, field_name: str) -> None:
        self.field_name = field_name
        super().__init__(f"{field_name} must be a non-empty scalar string")


class UserNotFound(IdentityRepositoryError):
    def __init__(self, tenant_id: str, lookup: str, value: str) -> None:
        self.tenant_id = tenant_id
        self.lookup = lookup
        self.value = value
        super().__init__(
            f"user not found in tenant {tenant_id!r} by {lookup}={value!r}"
        )


class DuplicateUserEmail(IdentityRepositoryError):
    def __init__(self, tenant_id: str, normalized_email: str) -> None:
        self.tenant_id = tenant_id
        self.normalized_email = normalized_email
        super().__init__(
            "multiple users share trusted email "
            f"{normalized_email!r} in tenant {tenant_id!r}"
        )


class DuplicateUserId(IdentityRepositoryError):
    def __init__(self, tenant_id: str, user_id: str) -> None:
        self.tenant_id = tenant_id
        self.user_id = user_id
        super().__init__(f"duplicate user id {user_id!r} in tenant {tenant_id!r}")


class InactiveUser(IdentityRepositoryError):
    def __init__(self, tenant_id: str, user_id: str) -> None:
        self.tenant_id = tenant_id
        self.user_id = user_id
        super().__init__(f"user {user_id!r} in tenant {tenant_id!r} is inactive")


class DuplicatePromotionId(IdentityRepositoryError):
    def __init__(self, tenant_id: str, promotion_id: str) -> None:
        self.tenant_id = tenant_id
        self.promotion_id = promotion_id
        super().__init__(
            f"duplicate promotion id {promotion_id!r} in tenant {tenant_id!r}"
        )


class PromotionNotFound(IdentityRepositoryError):
    def __init__(self, tenant_id: str, promotion_id: str) -> None:
        self.tenant_id = tenant_id
        self.promotion_id = promotion_id
        super().__init__(
            f"promotion {promotion_id!r} not found in tenant {tenant_id!r}"
        )


class DuplicateBonusId(IdentityRepositoryError):
    def __init__(self, tenant_id: str, bonus_id: str) -> None:
        self.tenant_id = tenant_id
        self.bonus_id = bonus_id
        super().__init__(f"duplicate bonus id {bonus_id!r} in tenant {tenant_id!r}")


class BonusNotFound(IdentityRepositoryError):
    def __init__(self, tenant_id: str, bonus_id: str) -> None:
        self.tenant_id = tenant_id
        self.bonus_id = bonus_id
        super().__init__(f"bonus {bonus_id!r} not found in tenant {tenant_id!r}")


class AdminConfigIdempotencyConflict(IdentityRepositoryError):
    """A tenant-scoped admin mutation key was reused for another execution."""


class AdminConfigMutationConflict(IdentityRepositoryError):
    """A concurrent admin configuration transaction could not be serialized."""


class RepositoryContractError(IdentityRepositoryError):
    """Persisted data does not satisfy the strict application contract."""


class MongoDriverUnavailable(IdentityRepositoryError):
    def __init__(self) -> None:
        super().__init__(
            "PyMongo is required for MongoUserIdentityRepository.from_uri(); "
            "install the project with the 'mongo' extra"
        )
