from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any, Protocol

from intent_platform.application.action_commit import ActionCommitError, ActivationState
from intent_platform.application.run_launch_worker import RunConversation
from intent_platform.application.turn_run_launcher import RunSubject
from intent_platform.domain.base import VersionedRef
from intent_platform.domain.context import RunContext
from intent_platform.domain.scenarios import (
    ScenarioDefinition,
    ScenarioLifecycleStatus,
    ScenarioPublicationStatus,
)
from intent_platform.storage.errors import RepositoryContractError
from intent_platform.storage.tenant import (
    require_opaque_lookup_id,
    require_tenant_id,
    tenant_filter,
)

_LANGUAGE = re.compile(r"^[a-z]{2,3}(?:-[A-Z]{2})?$")
_CONVERSATIONS = "conversations"
_USERS = "users"

Clock = Callable[[], datetime]


class RunContextUnavailable(RuntimeError):
    """Live run state could not be read, so no fence decision may be made."""


class _Collection(Protocol):
    def find_one(self, query: Mapping[str, Any]) -> dict[str, Any] | None: ...


class _Database(Protocol):
    def __getitem__(self, name: str) -> _Collection: ...


class _ScenarioSource(Protocol):
    def get_pinned(
        self,
        *,
        tenant_id: str,
        scenario_ref: VersionedRef,
    ) -> ScenarioDefinition | None: ...


class MongoConversationRevisions:
    """Read the live conversation revision that fences an in-flight run."""

    def __init__(self, database: _Database, *, tenant_id: str) -> None:
        self._database = database
        self._tenant_id = require_tenant_id(tenant_id)

    def current_conversation_revision(
        self,
        *,
        tenant_id: str,
        conversation_id: str,
    ) -> int:
        if require_tenant_id(tenant_id) != self._tenant_id:
            raise RepositoryContractError("revision lookup crossed the repository tenant")
        document = self._conversation(conversation_id)
        return _revision_of(document, field="revision")

    def _conversation(self, conversation_id: str) -> dict[str, Any]:
        safe_conversation_id = require_opaque_lookup_id(
            conversation_id,
            field_name="conversation_id",
        )
        document = self._database[_CONVERSATIONS].find_one(
            tenant_filter(self._tenant_id, {"conversation_id": safe_conversation_id})
        )
        if document is None:
            raise RunContextUnavailable("conversation does not exist")
        return document


class MongoRunConversations:
    """Resolve the subject and the chosen language of a sealed turn's conversation."""

    def __init__(self, database: _Database, *, tenant_id: str) -> None:
        self._database = database
        self._tenant_id = require_tenant_id(tenant_id)

    def conversation_for(
        self,
        *,
        tenant_id: str,
        conversation_id: str,
    ) -> RunConversation:
        if require_tenant_id(tenant_id) != self._tenant_id:
            raise RepositoryContractError("subject lookup crossed the repository tenant")
        safe_conversation_id = require_opaque_lookup_id(
            conversation_id,
            field_name="conversation_id",
        )
        conversation = self._database[_CONVERSATIONS].find_one(
            tenant_filter(self._tenant_id, {"conversation_id": safe_conversation_id})
        )
        if conversation is None:
            raise RunContextUnavailable("conversation does not exist")
        user_id = _string_of(conversation, field="user_id")
        user = self._database[_USERS].find_one(
            tenant_filter(self._tenant_id, {"user_id": user_id})
        )
        if user is None:
            raise RunContextUnavailable("conversation subject does not exist")
        language = conversation.get("preferred_language")
        if not isinstance(language, str) or _LANGUAGE.fullmatch(language) is None:
            # Ingress writes this on every message, in the same transaction as the
            # message itself. Its absence means the record is corrupt, and guessing
            # a language would answer someone in a language they never chose.
            raise RunContextUnavailable("conversation records no usable language")
        return RunConversation(
            subject=RunSubject(
                tenant_id=self._tenant_id,
                subject_id=user_id,
                revision=_revision_of(user, field="revision"),
            ),
            language=language,
        )


class MongoActivation:
    """Read every live value the commit boundary re-checks before it mints a fence.

    The emergency deny epoch has no live source yet, so it is pinned to the same
    constant the policy engine authorizes with. Both sides must agree, and a
    mismatch would refuse the commit rather than pass it - so a future switch can
    only ever make the gate stricter, never accidentally looser.
    """

    def __init__(
        self,
        database: _Database,
        *,
        tenant_id: str,
        scenarios: _ScenarioSource,
        emergency_deny_epoch: int = 0,
        clock: Clock | None = None,
    ) -> None:
        self._database = database
        self._tenant_id = require_tenant_id(tenant_id)
        self._scenarios = scenarios
        if not isinstance(emergency_deny_epoch, int) or isinstance(
            emergency_deny_epoch, bool
        ):
            raise ValueError("emergency deny epoch must be an integer")
        if emergency_deny_epoch < 0:
            raise ValueError("emergency deny epoch cannot be negative")
        self._emergency_deny_epoch = emergency_deny_epoch
        self._clock = clock or (lambda: datetime.now(UTC))

    def read_activation(self, context: RunContext) -> ActivationState:
        if context.tenant_id != self._tenant_id:
            raise ActionCommitError("activation lookup crossed the repository tenant")
        conversation = self._database[_CONVERSATIONS].find_one(
            tenant_filter(self._tenant_id, {"conversation_id": context.conversation_id})
        )
        if conversation is None:
            raise RunContextUnavailable("conversation does not exist")
        user = self._database[_USERS].find_one(
            tenant_filter(self._tenant_id, {"user_id": context.subject_id})
        )
        if user is None:
            raise RunContextUnavailable("run subject does not exist")

        observed_at = self._clock()
        if observed_at.tzinfo is None or observed_at.utcoffset() is None:
            raise ActionCommitError("activation clock must be timezone-aware")
        return ActivationState(
            tenant_id=self._tenant_id,
            conversation_id=context.conversation_id,
            subject_id=context.subject_id,
            conversation_revision=_revision_of(conversation, field="revision"),
            subject_revision=_revision_of(user, field="revision"),
            emergency_deny_epoch=self._emergency_deny_epoch,
            scenario_active=self._scenario_active(context),
            subject_active=bool(user.get("is_active")),
            observed_at=observed_at.astimezone(UTC),
        )

    def _scenario_active(self, context: RunContext) -> bool:
        scenario = self._scenarios.get_pinned(
            tenant_id=self._tenant_id,
            scenario_ref=context.scenario_ref,
        )
        if scenario is None:
            return False
        return (
            scenario.lifecycle_status == ScenarioLifecycleStatus.ACTIVE
            and scenario.publication_status == ScenarioPublicationStatus.PUBLISHED
        )


def _revision_of(document: Mapping[str, Any], *, field: str) -> int:
    revision = document.get(field)
    if not isinstance(revision, int) or isinstance(revision, bool) or revision < 0:
        raise RunContextUnavailable(f"stored record has no usable {field}")
    return revision


def _string_of(document: Mapping[str, Any], *, field: str) -> str:
    value = document.get(field)
    if not isinstance(value, str) or not value:
        raise RunContextUnavailable(f"stored record has no usable {field}")
    return value
