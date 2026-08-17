from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from decimal import Decimal
from typing import Protocol

from pydantic import ValidationError

from intent_platform.domain.base import ContractModel
from intent_platform.storage.errors import (
    DuplicateUserEmail,
    DuplicateUserId,
    IdentityRepositoryError,
    InvalidLookupKey,
)
from intent_platform.storage.identity import (
    CountryCode,
    NonNegativeAmount,
    NormalizedEmail,
    RoleCode,
    UserRecord,
    UserRecordPage,
)


class NewTestUser(ContractModel):
    """Provider-neutral user attributes accepted from the local admin boundary."""

    email: NormalizedEmail
    country: CountryCode
    roles: tuple[RoleCode, ...] = ()
    turnover: NonNegativeAmount = Decimal("0")
    total_deposit: NonNegativeAmount = Decimal("0")
    is_active: bool = True


class AdminUserRepository(Protocol):
    @property
    def tenant_id(self) -> str: ...

    def create(self, user: UserRecord) -> UserRecord: ...

    def list_page(
        self,
        *,
        after_user_id: str | None,
        limit: int,
    ) -> UserRecordPage: ...


AdminUserRepositoryFactory = Callable[[str], AdminUserRepository]
UserIdFactory = Callable[[], str]


class AdminUsersService(Protocol):
    def create_user(
        self,
        *,
        tenant_id: str,
        draft: NewTestUser,
        now: datetime,
    ) -> UserRecord: ...

    def list_users(
        self,
        *,
        tenant_id: str,
        after_user_id: str | None,
        limit: int,
    ) -> UserRecordPage: ...


class AdminUsersServiceError(RuntimeError):
    """Base error exposed by the local test-user administration use case."""


class AdminUsersRejected(AdminUsersServiceError):
    """The caller supplied an invalid page boundary or application contract."""


class AdminUserEmailConflict(AdminUsersServiceError):
    """A normalized email already belongs to another user in this tenant."""


class AdminUserIdConflict(AdminUsersServiceError):
    """The server-generated immutable user id collided in this tenant."""


class AdminUsersUnavailable(AdminUsersServiceError):
    """The tenant-scoped repository cannot safely serve this request."""


class AdminUsersApplicationService:
    """Create and browse test users without accepting client-owned tenant scope."""

    def __init__(
        self,
        *,
        repository_factory: AdminUserRepositoryFactory,
        user_id_factory: UserIdFactory,
    ) -> None:
        self._repository_factory = repository_factory
        self._user_id_factory = user_id_factory

    def create_user(
        self,
        *,
        tenant_id: str,
        draft: NewTestUser,
        now: datetime,
    ) -> UserRecord:
        if not isinstance(draft, NewTestUser):
            raise AdminUsersRejected("create requires a strict NewTestUser")
        if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
            raise AdminUsersServiceError("server clock returned an invalid timestamp")

        try:
            repository = self._scoped_repository(tenant_id)
            user_id = self._user_id_factory()
            record = UserRecord(
                tenant_id=tenant_id,
                user_id=user_id,
                email=draft.email,
                country=draft.country,
                roles=draft.roles,
                turnover=draft.turnover,
                total_deposit=draft.total_deposit,
                is_active=draft.is_active,
                revision=1,
                created_at=now,
                updated_at=now,
            )
            persisted = repository.create(record)
            if not isinstance(persisted, UserRecord) or persisted != record:
                raise AdminUsersUnavailable(
                    "user repository returned a contradictory create result"
                )
            return persisted
        except DuplicateUserEmail as exc:
            raise AdminUserEmailConflict("user email already exists") from exc
        except DuplicateUserId as exc:
            raise AdminUserIdConflict("generated user id already exists") from exc
        except AdminUsersServiceError:
            raise
        except ValidationError as exc:
            raise AdminUsersServiceError("server-owned user fields are invalid") from exc
        except InvalidLookupKey as exc:
            raise AdminUsersRejected("user input was rejected") from exc
        except IdentityRepositoryError as exc:
            raise AdminUsersUnavailable("user repository is unavailable") from exc
        except Exception as exc:
            if _is_provider_failure(exc):
                raise AdminUsersUnavailable("user repository is unavailable") from exc
            raise

    def list_users(
        self,
        *,
        tenant_id: str,
        after_user_id: str | None,
        limit: int,
    ) -> UserRecordPage:
        try:
            repository = self._scoped_repository(tenant_id)
            page = repository.list_page(
                after_user_id=after_user_id,
                limit=limit,
            )
            if not isinstance(page, UserRecordPage) or page.tenant_id != tenant_id:
                raise AdminUsersUnavailable(
                    "user repository returned a contradictory page scope"
                )
            return page
        except AdminUsersServiceError:
            raise
        except InvalidLookupKey as exc:
            raise AdminUsersRejected("pagination input was rejected") from exc
        except IdentityRepositoryError as exc:
            raise AdminUsersUnavailable("user repository is unavailable") from exc
        except Exception as exc:
            if _is_provider_failure(exc):
                raise AdminUsersUnavailable("user repository is unavailable") from exc
            raise

    def _scoped_repository(self, tenant_id: str) -> AdminUserRepository:
        repository = self._repository_factory(tenant_id)
        if repository.tenant_id != tenant_id:
            raise AdminUsersUnavailable("user repository tenant scope does not match")
        return repository


def _is_provider_failure(exc: Exception) -> bool:
    if isinstance(exc, (ConnectionError, TimeoutError, OSError)):
        return True
    try:
        from pymongo.errors import PyMongoError
    except (ImportError, ModuleNotFoundError):
        return False
    return isinstance(exc, PyMongoError)
