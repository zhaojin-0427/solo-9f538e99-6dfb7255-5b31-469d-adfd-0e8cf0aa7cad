"""SQLite persistence: schema, connection management and small data helpers."""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from . import config

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS rounds (
    id          TEXT PRIMARY KEY,
    created_at  REAL NOT NULL,
    clock_sec   INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS crew (
    id          TEXT NOT NULL,
    round_id    TEXT NOT NULL,
    name        TEXT NOT NULL,
    PRIMARY KEY (round_id, id),
    FOREIGN KEY (round_id) REFERENCES rounds(id)
);

-- Each actor has exactly one order per round (enforced by UNIQUE).
CREATE TABLE IF NOT EXISTS orders (
    id              TEXT NOT NULL,
    round_id        TEXT NOT NULL,
    actor_id        TEXT NOT NULL,
    exit_sec        INTEGER NOT NULL,
    next_entry_sec  INTEGER NOT NULL,
    duration_sec    INTEGER NOT NULL,
    status          TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'dispatched', 'completed')),
    PRIMARY KEY (round_id, id),
    UNIQUE (round_id, actor_id),
    CHECK (next_entry_sec >= exit_sec),
    CHECK (duration_sec > 0)
);

CREATE TABLE IF NOT EXISTS order_eligibility (
    round_id    TEXT NOT NULL,
    order_id    TEXT NOT NULL,
    crew_id     TEXT NOT NULL,
    PRIMARY KEY (round_id, order_id, crew_id),
    FOREIGN KEY (round_id, order_id) REFERENCES orders(round_id, id),
    FOREIGN KEY (round_id, crew_id) REFERENCES crew(round_id, id)
);

CREATE TABLE IF NOT EXISTS dispatches (
    round_id        TEXT NOT NULL,
    order_id        TEXT NOT NULL,
    crew_id         TEXT NOT NULL,
    start_sec       INTEGER NOT NULL,
    duration_sec    INTEGER NOT NULL,
    end_sec         INTEGER NOT NULL,
    completed_sec   INTEGER,
    status          TEXT NOT NULL DEFAULT 'active'
                    CHECK (status IN ('active', 'completed')),
    created_at      REAL NOT NULL,
    PRIMARY KEY (round_id, order_id),
    FOREIGN KEY (round_id, order_id) REFERENCES orders(round_id, id),
    FOREIGN KEY (round_id, crew_id) REFERENCES crew(round_id, id)
);

CREATE TABLE IF NOT EXISTS clock_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    round_id    TEXT NOT NULL,
    from_sec    INTEGER NOT NULL,
    to_sec      INTEGER NOT NULL,
    created_at  REAL NOT NULL,
    FOREIGN KEY (round_id) REFERENCES rounds(id)
);

-- Last feasible plan returned with each successful dispatch (audit trail).
CREATE TABLE IF NOT EXISTS plans (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    round_id    TEXT NOT NULL,
    created_at  REAL NOT NULL,
    FOREIGN KEY (round_id) REFERENCES rounds(id)
);

CREATE TABLE IF NOT EXISTS plan_items (
    plan_id     INTEGER NOT NULL,
    round_id    TEXT NOT NULL,
    order_id    TEXT NOT NULL,
    crew_id     TEXT NOT NULL,
    start_sec   INTEGER NOT NULL,
    end_sec     INTEGER NOT NULL,
    fixed       INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (plan_id, round_id, order_id),
    FOREIGN KEY (plan_id) REFERENCES plans(id),
    FOREIGN KEY (round_id, order_id) REFERENCES orders(round_id, id)
);
"""


def get_db_path() -> Path:
    return config.DB_PATH


def connect(db_path: Path | str | None = None) -> sqlite3.Connection:
    """Open a connection with the pragmas required for concurrent writers."""

    path = Path(db_path) if db_path is not None else config.DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(
        str(path),
        timeout=config.BUSY_TIMEOUT_SECONDS,
        isolation_level=None,  # autocommit; transactions are managed explicitly
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout={config.BUSY_TIMEOUT_SECONDS * 1000}")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)


@contextmanager
def write_tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Immediate write transaction.

    BEGIN IMMEDIATE takes the RESERVED lock up front so concurrent dispatch /
    completion / clock requests serialize instead of hitting SQLITE_BUSY on
    commit. Readers (the solver snapshot) never block on it.
    """

    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except Exception:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


# ---------------------------------------------------------------------------
# Row -> dict helpers
# ---------------------------------------------------------------------------

def fetch_round(conn: sqlite3.Connection, round_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM rounds WHERE id = ?", (round_id,)
    ).fetchone()


def fetch_crew(conn: sqlite3.Connection, round_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT id, name FROM crew WHERE round_id = ? ORDER BY id", (round_id,)
    ).fetchall()


def fetch_orders(conn: sqlite3.Connection, round_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM orders WHERE round_id = ? ORDER BY id", (round_id,)
    ).fetchall()


def fetch_eligibility(
    conn: sqlite3.Connection, round_id: str
) -> dict[str, list[str]]:
    rows = conn.execute(
        "SELECT order_id, crew_id FROM order_eligibility WHERE round_id = ? ORDER BY crew_id",
        (round_id,),
    ).fetchall()
    out: dict[str, list[str]] = {}
    for row in rows:
        out.setdefault(row["order_id"], []).append(row["crew_id"])
    return out


def fetch_dispatches(conn: sqlite3.Connection, round_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM dispatches WHERE round_id = ? ORDER BY start_sec, order_id",
        (round_id,),
    ).fetchall()


def fetch_latest_plan(conn: sqlite3.Connection, round_id: str) -> list[sqlite3.Row]:
    plan = conn.execute(
        "SELECT id FROM plans WHERE round_id = ? ORDER BY id DESC LIMIT 1",
        (round_id,),
    ).fetchone()
    if plan is None:
        return []
    return conn.execute(
        "SELECT * FROM plan_items WHERE plan_id = ? ORDER BY start_sec, order_id",
        (plan["id"],),
    ).fetchall()
