"""Move model-call ledgers out of ``runs`` and into ``run_budgets``.

Both records describe one run, but at different times: the ledger is opened
before the run starts and appended to while it works, while a run record is
written once at the end. Sharing a collection put the ledger under the unique
``(tenant_id, turn_id)`` index a run record needs, so writing the record raised
a duplicate key that ``record_run`` reads as a redelivery and discards - and the
run vanished while its turn was stamped as launched.

This moves rather than deletes. A ledger records the model calls a run already
spent, and ``run_id`` is derived from the turn, so dropping a ledger would hand
an old turn a fresh budget. It is idempotent: ledgers already carrying their new
home are skipped, and a re-run of a completed migration moves nothing.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from typing import Any

DEFAULT_URI = "mongodb://localhost:27018/?replicaSet=rs0&directConnection=true"
DEFAULT_DATABASE = "intent_platform"

_RUNS = "runs"
_BUDGETS = "run_budgets"
# Only a ledger carries this field; a run record never does.
_LEDGER_MARKER = {"budget_schema_version": {"$exists": True}}


def migrate(database: Any) -> tuple[int, int]:
    """Return how many ledgers were moved and how many were already in place."""

    stray = list(database[_RUNS].find(_LEDGER_MARKER))
    if not stray:
        return (0, database[_BUDGETS].count_documents({}))

    moved = 0
    for document in stray:
        run_id = document.get("run_id")
        tenant_id = document.get("tenant_id")
        if not isinstance(run_id, str) or not isinstance(tenant_id, str):
            raise ValueError("a stray ledger has no tenant and run to move it under")
        payload = {key: value for key, value in document.items() if key != "_id"}
        # Copy before removing, and let an existing copy win: a half-finished
        # earlier run of this migration must not lose or duplicate a ledger.
        existing = database[_BUDGETS].find_one({"tenant_id": tenant_id, "run_id": run_id})
        if existing is None:
            database[_BUDGETS].insert_one(payload)
            moved += 1
        database[_RUNS].delete_one({"_id": document["_id"]})
    return (moved, database[_BUDGETS].count_documents({}))


def _argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Move model-call ledgers from runs into run_budgets.",
    )
    parser.add_argument("--uri", default=DEFAULT_URI)
    parser.add_argument("--database", default=DEFAULT_DATABASE)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    arguments = _argument_parser().parse_args(argv)
    from pymongo import MongoClient

    client: Any = MongoClient(arguments.uri, tz_aware=True, serverSelectionTimeoutMS=5_000)
    try:
        database = client[arguments.database]
        moved, total = migrate(database)
        remaining = database[_RUNS].count_documents(_LEDGER_MARKER)
        records = database[_RUNS].count_documents({})
    finally:
        client.close()

    print(f"ledgers moved into {_BUDGETS}: {moved}")
    print(f"ledgers now in {_BUDGETS}: {total}")
    print(f"ledgers still sitting in {_RUNS}: {remaining}")
    print(f"run records in {_RUNS}: {records}")
    return 0 if remaining == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
