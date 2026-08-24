"""Migrate the legacy clarification scalar to the versioned episode document.

Only an absent or zero legacy counter can be converted automatically. A nonzero
counter does not prove which sealed revision produced it, whether a clarification
reply was committed, or whether the third attempt already handed the conversation
off. Those records are reported for explicit remediation instead of inventing an
authoritative history.

Run this migration with the API and workers stopped. It is idempotent: current
documents are left untouched and a successfully migrated legacy document no longer
contains the scalar authority.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from intent_platform.domain.assembly import ClarificationEpisodeState

DEFAULT_URI = "mongodb://localhost:27018/?replicaSet=rs0&directConnection=true"
DEFAULT_DATABASE = "intent_platform"

_CONVERSATIONS = "conversations"


@dataclass(frozen=True, slots=True)
class ClarificationEpisodeMigration:
    migrated: int
    already_current: int
    remediation_required: int


def migrate(database: Any) -> ClarificationEpisodeMigration:
    """Convert safe legacy documents and count records that need human review."""

    migrated = 0
    already_current = 0
    remediation_required = 0
    idle_episode = ClarificationEpisodeState().model_dump(mode="json")
    collection = database[_CONVERSATIONS]

    for raw_document in collection.find({}):
        if not isinstance(raw_document, Mapping):
            raise TypeError("a stored conversation must be a document")
        document = dict(raw_document)
        has_nested = "clarification_episode" in document
        has_legacy = "clarification_attempts" in document
        legacy = document.get("clarification_attempts")

        if has_nested and not has_legacy:
            already_current += 1
            continue
        if has_nested or (
            has_legacy
            and (
                not isinstance(legacy, int)
                or isinstance(legacy, bool)
                or legacy != 0
            )
        ):
            remediation_required += 1
            continue

        identity = document.get("_id")
        if identity is None:
            raise ValueError("a legacy conversation has no Mongo identity")
        result = collection.update_one(
            {
                "_id": identity,
                "clarification_episode": {"$exists": False},
                **(
                    {"clarification_attempts": 0}
                    if has_legacy
                    else {"clarification_attempts": {"$exists": False}}
                ),
            },
            {
                "$set": {"clarification_episode": idle_episode},
                "$unset": {"clarification_attempts": ""},
            },
        )
        if getattr(result, "matched_count", None) != 1:
            raise RuntimeError("conversation changed while clarification migration ran")
        migrated += 1

    return ClarificationEpisodeMigration(
        migrated=migrated,
        already_current=already_current,
        remediation_required=remediation_required,
    )


def _argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Migrate safe clarification counters to versioned episodes.",
    )
    parser.add_argument("--uri", default=DEFAULT_URI)
    parser.add_argument("--database", default=DEFAULT_DATABASE)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    arguments = _argument_parser().parse_args(argv)
    from pymongo import MongoClient

    client: Any = MongoClient(arguments.uri, tz_aware=True, serverSelectionTimeoutMS=5_000)
    try:
        result = migrate(client[arguments.database])
    finally:
        client.close()

    print(f"clarification episodes migrated: {result.migrated}")
    print(f"clarification episodes already current: {result.already_current}")
    print(f"clarification episodes requiring remediation: {result.remediation_required}")
    return 0 if result.remediation_required == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
