from __future__ import annotations


class DeterministicIdGenerator:
    """Generate readable, repeatable IDs without UUIDs, randomness, or wall time."""

    def __init__(self, prefix: str = "test", *, start: int = 1, width: int = 6) -> None:
        normalized_prefix = prefix.strip()
        if not normalized_prefix:
            raise ValueError("ID prefix cannot be empty")
        if start < 0:
            raise ValueError("ID sequence cannot start below zero")
        if width < 1:
            raise ValueError("ID width must be positive")
        self._prefix = normalized_prefix
        self._next_value = start
        self._width = width

    def next_id(self) -> str:
        value = f"{self._prefix}-{self._next_value:0{self._width}d}"
        self._next_value += 1
        return value

    @property
    def next_value(self) -> int:
        return self._next_value
