from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from intent_platform.application.worker_operations import (
    WorkerHeartbeatState,
    WorkerRuntimeHeartbeat,
)


def heartbeat_to_document(heartbeat: WorkerRuntimeHeartbeat) -> dict[str, object]:
    if not isinstance(heartbeat, WorkerRuntimeHeartbeat):
        raise TypeError("heartbeat must satisfy the strict worker runtime contract")
    payload = heartbeat.model_dump(mode="python")
    payload["state"] = heartbeat.state.value
    return payload


def heartbeat_from_document(document: Mapping[str, Any]) -> WorkerRuntimeHeartbeat:
    payload = {str(key): value for key, value in document.items() if key != "_id"}
    state = payload.get("state")
    if not isinstance(state, WorkerHeartbeatState):
        if not isinstance(state, str):
            raise TypeError("stored worker heartbeat state must be a string")
        payload["state"] = WorkerHeartbeatState(state)
    return WorkerRuntimeHeartbeat.model_validate(payload, strict=True)
