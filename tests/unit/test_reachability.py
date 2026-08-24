"""Prove that what the contracts describe is reachable from a running system.

Every other test in this suite asks whether a unit behaves correctly. None of
them asks whether the unit is *connected*, and that gap has a history here: the
clarification counter, lease renewal and the reply executor were each written,
covered by their own passing tests, and never called by anything. A green suite
said the contract was right; nothing said the contract was wired.

These tests close that. They do not check behaviour - they check that each piece
is either reachable from the API, worker or application layers, or is listed
below with a reason. Listing something is a deliberate act, so an unwired part
becomes a line in an inventory rather than an absence nobody can see.

The inventories are checked in both directions: wiring something up without
deleting its entry fails too, so the lists cannot quietly rot into fiction.
"""

from __future__ import annotations

import ast
import json
import unittest
from pathlib import Path

from intent_platform.application.action_proposer import _INTENT_ACTIONS
from intent_platform.domain.enums import ActionName
from intent_platform.worker.action_path import EMERGENCY_DENY_EPOCH

_REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
_PACKAGE_ROOT = _REPOSITORY_ROOT / "apps" / "backend" / "src" / "intent_platform"
_INDEX_MANIFEST = _REPOSITORY_ROOT / "infra" / "mongo" / "index-manifest.json"

# Actions with a registered executor that no intent can currently propose.
_UNPROPOSABLE_ACTIONS: dict[ActionName, str] = {
    ActionName.STORE_REPLY: (
        "The executor is built and bound in build_outbox_worker, but no intent "
        "maps to it and no composer proposes it, so a reply is composed and "
        "never stored. The spec has an open question behind this: whether "
        "storing a reply counts as the single state-changing action a run is "
        "allowed. Tracked as M-05."
    ),
}

# Collections the bootstrap creates that no application code touches.
_RESERVED_COLLECTIONS: dict[str, str] = {
    "bonuses": (
        "Indexes exist ahead of the catalog itself; no model, reader or "
        "endpoint uses it yet. Tracked as M-01."
    ),
    "idempotency_records": (
        "Written and read only by infra/mongo/smoke.js to prove a transaction "
        "commits. Real command idempotency lives in action_commands and "
        "execution_receipts, which carry their own unique keys."
    ),
}

# Public methods on public Mongo classes that nothing else in the package calls.
_UNREACHED_STORAGE_METHODS: dict[str, str] = {
    "MongoUserIdentityRepository.ensure_indexes": (
        "Called by the bootstrap scripts outside this package, not by a request."
    ),
    "MongoSeedSummary.render": (
        "Called by the seed script outside this package to print its summary."
    ),
    "MongoRunBudget.reserved_calls": (
        "Read-only accessor over the ledger, used by tests and by operators "
        "reading the collection directly."
    ),
    "MongoIngressRepository.renew_event_lease": (
        "Lease renewal for a long assembly tick. A tick is far shorter than the "
        "lease today, so nothing renews it; leaving this unwired is a choice, "
        "not an oversight."
    ),
    "MongoIngressRepository.renew_candidate_lease": (
        "Same as renew_event_lease, for the turn candidate lease."
    ),
    "MongoIngressRepository.load_inbound_messages": (
        "Reads a turn's messages directly. The worker gets them through "
        "apply_leased_event instead, which also advances the candidate."
    ),
}

# Constants standing in for a source that does not exist yet. The value is not
# asserted - the point is that the inventory names every such stand-in.
_KNOWN_STUBS: dict[str, str] = {
    "worker.action_path.EMERGENCY_DENY_EPOCH": (
        "No live emergency deny source exists. The policy engine and the commit "
        "boundary must agree on an epoch, so both read this one constant. "
        "Invariant 11 of the manifest is structurally ready and operationally "
        "inert until a real source replaces it."
    ),
}

_VALIDATOR_DECORATORS = frozenset(
    {"model_validator", "field_validator", "property", "classmethod", "staticmethod"}
)


def _package_sources() -> dict[Path, str]:
    return {
        path: path.read_text(encoding="utf-8")
        for path in sorted(_PACKAGE_ROOT.rglob("*.py"))
    }


def _decorator_names(node: ast.FunctionDef) -> set[str]:
    names: set[str] = set()
    for decorator in node.decorator_list:
        target = decorator.func if isinstance(decorator, ast.Call) else decorator
        if isinstance(target, ast.Name):
            names.add(target.id)
        elif isinstance(target, ast.Attribute):
            names.add(target.attr)
    return names


def _public_mongo_methods() -> dict[str, Path]:
    """Every public method on a public class in the Mongo storage adapters."""

    found: dict[str, Path] = {}
    for path in sorted((_PACKAGE_ROOT / "storage").glob("mongo_*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef) or node.name.startswith("_"):
                continue
            for item in node.body:
                if not isinstance(item, ast.FunctionDef) or item.name.startswith("_"):
                    continue
                if _decorator_names(item) & _VALIDATOR_DECORATORS:
                    continue
                found[f"{node.name}.{item.name}"] = path
    return found


class ActionReachabilityTests(unittest.TestCase):
    def test_every_action_is_proposable_or_declared_unproposable(self) -> None:
        proposable = set(_INTENT_ACTIONS.values())
        declared = set(_UNPROPOSABLE_ACTIONS)

        self.assertEqual(
            set(ActionName),
            proposable | declared,
            "an action is neither reachable from an intent nor declared unproposable",
        )

    def test_no_action_is_both_proposable_and_declared_unproposable(self) -> None:
        stale = set(_INTENT_ACTIONS.values()) & set(_UNPROPOSABLE_ACTIONS)

        self.assertEqual(
            set(),
            stale,
            "an action became proposable; delete its entry from _UNPROPOSABLE_ACTIONS",
        )

    def test_every_declared_reason_is_substantive(self) -> None:
        inventories: tuple[dict[ActionName, str] | dict[str, str], ...] = (
            _UNPROPOSABLE_ACTIONS,
            _RESERVED_COLLECTIONS,
            _UNREACHED_STORAGE_METHODS,
            _KNOWN_STUBS,
        )
        for inventory in inventories:
            for key, reason in inventory.items():
                with self.subTest(entry=str(key)):
                    self.assertGreater(len(reason), 40, "state why, not that")


class CollectionReachabilityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.manifest = json.loads(_INDEX_MANIFEST.read_text(encoding="utf-8"))
        self.sources = _package_sources()

    def _is_referenced(self, collection: str) -> bool:
        quoted = f'"{collection}"'
        return any(quoted in text for text in self.sources.values())

    def test_every_bootstrapped_collection_is_used_or_declared_reserved(self) -> None:
        for collection in sorted(self.manifest):
            with self.subTest(collection=collection):
                if collection in _RESERVED_COLLECTIONS:
                    continue
                self.assertTrue(
                    self._is_referenced(collection),
                    f"{collection} is bootstrapped but no code names it",
                )

    def test_no_reserved_collection_is_actually_in_use(self) -> None:
        for collection in sorted(_RESERVED_COLLECTIONS):
            with self.subTest(collection=collection):
                self.assertIn(collection, self.manifest, "reserved but not bootstrapped")
                self.assertFalse(
                    self._is_referenced(collection),
                    f"{collection} is now used; delete its entry",
                )


class StorageReachabilityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.sources = _package_sources()
        self.methods = _public_mongo_methods()

    def _called_outside(self, qualified_name: str, definition: Path) -> bool:
        method = qualified_name.split(".", 1)[1]
        return any(
            f".{method}(" in text
            for path, text in self.sources.items()
            if path != definition
        )

    def test_every_storage_method_is_called_or_declared_unreached(self) -> None:
        for qualified_name, definition in sorted(self.methods.items()):
            with self.subTest(method=qualified_name):
                if qualified_name in _UNREACHED_STORAGE_METHODS:
                    continue
                self.assertTrue(
                    self._called_outside(qualified_name, definition),
                    f"{qualified_name} is written but nothing calls it",
                )

    def test_no_declared_unreached_method_is_actually_called(self) -> None:
        for qualified_name in sorted(_UNREACHED_STORAGE_METHODS):
            with self.subTest(method=qualified_name):
                definition = self.methods.get(qualified_name)
                self.assertIsNotNone(
                    definition,
                    f"{qualified_name} no longer exists; delete its entry",
                )
                assert definition is not None
                self.assertFalse(
                    self._called_outside(qualified_name, definition),
                    f"{qualified_name} is now called; delete its entry",
                )


class StubInventoryTests(unittest.TestCase):
    def test_every_known_stub_still_exists(self) -> None:
        self.assertEqual(
            {"worker.action_path.EMERGENCY_DENY_EPOCH"},
            set(_KNOWN_STUBS),
            "the stub inventory drifted from the constants this test imports",
        )
        self.assertIsInstance(EMERGENCY_DENY_EPOCH, int)


if __name__ == "__main__":
    unittest.main()
