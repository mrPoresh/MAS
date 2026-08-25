from __future__ import annotations

from datetime import timedelta
from typing import Final

# The acting worker may spend the full run window on inference and reads, while
# Mongo still needs a live sealed-turn lease to persist the resulting bundle.
ACTION_RUN_DEADLINE: Final = timedelta(seconds=60)
RUN_COMMIT_LEASE_MARGIN: Final = timedelta(seconds=5)
MIN_ACTION_RUN_LEASE: Final = ACTION_RUN_DEADLINE + RUN_COMMIT_LEASE_MARGIN
