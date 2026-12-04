"""Runtime configuration.

All limits mentioned in the business rules are centralized here so they can be
tuned (or turned into settings) in one place.
"""
from __future__ import annotations

import os
from pathlib import Path

# One round accepts at most this many quick-change orders.
MAX_ORDERS_PER_ROUND = 12
# One round has at most this many wardrobe staff.
MAX_CREW_PER_ROUND = 3
# A staff member works on at most one order at any given second.
# SQLite database file location (created on first start).
DB_PATH = Path(os.environ.get("WARDROBE_DB", "/data/wardrobe.db"))
# Seconds a write transaction waits on a locked database before failing.
BUSY_TIMEOUT_SECONDS = 10
