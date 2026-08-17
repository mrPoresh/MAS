from __future__ import annotations

import difflib
import hashlib
import json
from collections.abc import Iterable
from pathlib import Path

from pydantic import BaseModel

SchemaModel = type[BaseModel]
FULL_SNAPSHOT_FORMAT = "intent-platform-json-schemas@1"
DIGEST_SNAPSHOT_FORMAT = "intent-platform-json-schema-digests@1"


def _model_key(model: SchemaModel) -> str:
    return f"{model.__module__}.{model.__qualname__}"


def _ordered_models(models: Iterable[SchemaModel]) -> tuple[SchemaModel, ...]:
    ordered = tuple(sorted(models, key=_model_key))
    keys = tuple(_model_key(model) for model in ordered)
    if len(keys) != len(set(keys)):
        raise ValueError("schema snapshot contains a duplicate model")
    return ordered


def _canonical_json(value: object, *, pretty: bool) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        indent=2 if pretty else None,
        separators=None if pretty else (",", ":"),
        sort_keys=True,
    ) + ("\n" if pretty else "")


def canonical_json_schema_snapshot(models: Iterable[SchemaModel]) -> str:
    """Render complete Pydantic JSON Schemas in a canonical, order-stable document."""

    schemas = {
        _model_key(model): model.model_json_schema(
            mode="validation",
            ref_template="#/$defs/{model}",
        )
        for model in _ordered_models(models)
    }
    return _canonical_json(
        {
            "snapshot_format": FULL_SNAPSHOT_FORMAT,
            "schemas": schemas,
        },
        pretty=True,
    )


def render_schema_digest_snapshot(models: Iterable[SchemaModel]) -> str:
    """Render a compact checked-in snapshot of canonical schema fingerprints."""

    digests: dict[str, str] = {}
    for model in _ordered_models(models):
        schema = model.model_json_schema(
            mode="validation",
            ref_template="#/$defs/{model}",
        )
        canonical_schema = _canonical_json(schema, pretty=False).encode("utf-8")
        digests[_model_key(model)] = hashlib.sha256(canonical_schema).hexdigest()
    return _canonical_json(
        {
            "snapshot_format": DIGEST_SNAPSHOT_FORMAT,
            "schemas": digests,
        },
        pretty=True,
    )


def assert_schema_digest_snapshot(
    snapshot_path: Path,
    models: Iterable[SchemaModel],
) -> None:
    """Fail with a unified diff when a public contract schema drifts."""

    expected = snapshot_path.read_text(encoding="utf-8")
    actual = render_schema_digest_snapshot(models)
    if expected == actual:
        return
    diff = "".join(
        difflib.unified_diff(
            expected.splitlines(keepends=True),
            actual.splitlines(keepends=True),
            fromfile=str(snapshot_path),
            tofile="current generated schemas",
        )
    )
    raise AssertionError(
        "public JSON Schema snapshot changed; review the contract change and update "
        f"the snapshot intentionally:\n{diff}"
    )
