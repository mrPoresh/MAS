from __future__ import annotations

from datetime import datetime, timedelta, timezone


class FakeClock:
    """A monotonic clock that advances only when a test asks it to."""

    def __init__(self, initial: datetime) -> None:
        if initial.tzinfo is None or initial.utcoffset() is None:
            raise ValueError("fake clock requires a timezone-aware initial value")
        self._current = initial.astimezone(timezone.utc)

    def now(self) -> datetime:
        return self._current

    def advance(self, delta: timedelta) -> datetime:
        if delta < timedelta(0):
            raise ValueError("fake clock cannot move backwards")
        self._current += delta
        return self._current
