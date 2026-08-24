from __future__ import annotations

import unittest
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from intent_platform.domain.assembly import (
    ClarificationEpisodeState,
    commit_clarification_transition,
)
from intent_platform.storage.errors import RepositoryContractError
from intent_platform.storage.mongo_run_context import (
    MongoRunConversations,
    RunContextUnavailable,
)

TENANT = "tenant-a"
CONVERSATION = "conversation-1"
USER = "user-1"
NOW = datetime(2026, 8, 18, 12, 0, tzinfo=UTC)


class _Collection:
    def __init__(self) -> None:
        self.documents: list[dict[str, Any]] = []

    def find_one(self, query: Mapping[str, Any]) -> dict[str, Any] | None:
        return next(
            (item for item in self.documents if _matches(item, query)),
            None,
        )


class _Database:
    def __init__(self) -> None:
        self.collections: dict[str, _Collection] = {}

    def __getitem__(self, name: str) -> _Collection:
        return self.collections.setdefault(name, _Collection())


def _matches(document: Mapping[str, Any], query: Mapping[str, Any]) -> bool:
    return all(document.get(field) == expected for field, expected in query.items())


def _seeded(*, language: object = "pl") -> _Database:
    database = _Database()
    conversation: dict[str, Any] = {
        "tenant_id": TENANT,
        "conversation_id": CONVERSATION,
        "user_id": USER,
        "revision": 4,
        "last_message_sequence": 4,
        "requires_operator": False,
        "operator_required_at": None,
        "created_at": NOW,
        "updated_at": NOW,
        "closed_at": None,
    }
    if language is not None:
        conversation["preferred_language"] = language
    database["conversations"].documents.append(conversation)
    database["users"].documents.append(
        {"tenant_id": TENANT, "user_id": USER, "revision": 7}
    )
    return database


def _lookup(database: _Database, *, tenant_id: str = TENANT) -> MongoRunConversations:
    return MongoRunConversations(database, tenant_id=tenant_id)  # type: ignore[arg-type]


class RunConversationLookupTests(unittest.TestCase):
    """One worker serves every conversation, so each must supply its own language."""

    def test_the_conversation_supplies_its_chosen_language(self) -> None:
        resolved = _lookup(_seeded()).conversation_for(
            tenant_id=TENANT,
            conversation_id=CONVERSATION,
        )

        self.assertEqual("pl", resolved.language)
        self.assertEqual(USER, resolved.subject.subject_id)
        self.assertEqual(7, resolved.subject.revision)
        self.assertEqual(ClarificationEpisodeState(), resolved.clarification_episode)

    def test_the_authoritative_nested_episode_is_returned_with_the_context(self) -> None:
        database = _seeded()
        _, transition = commit_clarification_transition(
            tenant_id=TENANT,
            conversation_id=CONVERSATION,
            turn_id="turn-4",
            counted_revision=4,
            current=ClarificationEpisodeState(),
            started_at=NOW,
        )
        database["conversations"].documents[0]["clarification_episode"] = (
            transition.after.model_dump(mode="python")
        )

        resolved = _lookup(database).conversation_for(
            tenant_id=TENANT,
            conversation_id=CONVERSATION,
        )

        self.assertEqual(transition.after, resolved.clarification_episode)

    def test_a_nonzero_legacy_episode_fails_closed_until_migrated(self) -> None:
        database = _seeded()
        database["conversations"].documents[0]["clarification_attempts"] = 2

        with self.assertRaises(RunContextUnavailable):
            _lookup(database).conversation_for(
                tenant_id=TENANT,
                conversation_id=CONVERSATION,
            )

    def test_two_conversations_answer_in_their_own_languages(self) -> None:
        database = _seeded(language="pl")
        database["conversations"].documents.append(
            {
                "tenant_id": TENANT,
                "conversation_id": "conversation-2",
                "user_id": USER,
                "revision": 1,
                "last_message_sequence": 0,
                "preferred_language": "ru",
                "requires_operator": False,
                "operator_required_at": None,
                "created_at": NOW,
                "updated_at": NOW,
                "closed_at": None,
            }
        )
        lookup = _lookup(database)

        first = lookup.conversation_for(tenant_id=TENANT, conversation_id=CONVERSATION)
        second = lookup.conversation_for(tenant_id=TENANT, conversation_id="conversation-2")

        self.assertEqual(("pl", "ru"), (first.language, second.language))

    def test_a_regional_language_is_accepted_whole(self) -> None:
        resolved = _lookup(_seeded(language="de-DE")).conversation_for(
            tenant_id=TENANT,
            conversation_id=CONVERSATION,
        )

        self.assertEqual("de-DE", resolved.language)

    def test_a_conversation_without_a_usable_language_fails_closed(self) -> None:
        # Ingress writes the language with every message, in the same transaction.
        # Its absence means the record is corrupt, and guessing would answer
        # someone in a language they never chose.
        for language in (None, "", "russian", "RU", 7):
            with self.subTest(language=language), self.assertRaises(RunContextUnavailable):
                _lookup(_seeded(language=language)).conversation_for(
                    tenant_id=TENANT,
                    conversation_id=CONVERSATION,
                )

    def test_an_unknown_conversation_or_subject_fails_closed(self) -> None:
        with self.assertRaises(RunContextUnavailable):
            _lookup(_Database()).conversation_for(
                tenant_id=TENANT,
                conversation_id=CONVERSATION,
            )

        without_user = _seeded()
        without_user["users"].documents.clear()
        with self.assertRaises(RunContextUnavailable):
            _lookup(without_user).conversation_for(
                tenant_id=TENANT,
                conversation_id=CONVERSATION,
            )

    def test_a_lookup_for_another_tenant_is_refused(self) -> None:
        with self.assertRaises(RepositoryContractError):
            _lookup(_seeded()).conversation_for(
                tenant_id="tenant-b",
                conversation_id=CONVERSATION,
            )

    def test_another_tenants_conversation_is_invisible(self) -> None:
        database = _seeded()
        database["conversations"].documents[0]["tenant_id"] = "tenant-b"

        with self.assertRaises(RunContextUnavailable):
            _lookup(database).conversation_for(
                tenant_id=TENANT,
                conversation_id=CONVERSATION,
            )


if __name__ == "__main__":
    unittest.main()
