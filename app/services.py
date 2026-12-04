"""Business logic: rounds, clock, completion reporting and order claiming."""
from __future__ import annotations

import sqlite3
import time

from . import config
from .database import (
    fetch_crew,
    fetch_dispatches,
    fetch_eligibility,
    fetch_latest_plan,
    fetch_orders,
    fetch_round,
    write_tx,
)
from .scheduler import Infeasible, Interval, Job, JobPlacement, solve
from .schemas import ClaimIn, ClockIn, CompleteIn, RoundIn


class APIError(Exception):
    """Domain error translated into a JSON error response by the app handler."""

    def __init__(
        self,
        status_code: int,
        code: str,
        detail: str,
        reasons: list[str] | None = None,
        conflicts: list[dict] | None = None,
    ):
        super().__init__(detail)
        self.status_code = status_code
        self.code = code
        self.detail = detail
        self.reasons = reasons or []
        # Structured per-tag conflicts for batch scans / order creation.
        self.conflicts = conflicts or []


# ---------------------------------------------------------------------------
# State loading
# ---------------------------------------------------------------------------


def _fixed_intervals(
    conn: sqlite3.Connection, round_id: str, clock_sec: int
) -> list[Interval]:
    """Busy intervals created by orders already dispatched.

    Active dispatches occupy their staff member from ``start_sec`` for the
    *original* duration (as required: work keeps the original staffing
    footprint until an early completion is reported). A reported completion
    shrinks the interval; work whose interval has already ended is skipped.
    """

    intervals: list[Interval] = []
    for row in fetch_dispatches(conn, round_id):
        if row["status"] == "completed":
            end = row["completed_sec"]
        else:
            end = row["end_sec"]
        if end <= clock_sec:
            # The staff member is already free again at the current clock.
            continue
        start = max(row["start_sec"], clock_sec)
        if start < end:
            intervals.append(Interval(row["crew_id"], start, end))
    return intervals


def _load_jobs(
    conn: sqlite3.Connection, round_id: str
) -> tuple[list[sqlite3.Row], dict[str, list[str]], list[sqlite3.Row]]:
    orders = fetch_orders(conn, round_id)
    eligibility = fetch_eligibility(conn, round_id)
    crew_rows = fetch_crew(conn, round_id)
    for order in orders:
        if order["id"] not in eligibility:
            eligibility[order["id"]] = []
    return orders, eligibility, crew_rows


def _build_jobs(
    orders: list[sqlite3.Row],
    eligibility: dict[str, list[str]],
    forced_order_id: str | None,
    forced_start: int | None = None,
) -> list[Job]:
    jobs: list[Job] = []
    for row in orders:
        if row["status"] != "pending":
            continue
        is_forced = row["id"] == forced_order_id
        jobs.append(
            Job(
                order_id=row["id"],
                exit_sec=row["exit_sec"],
                next_entry_sec=row["next_entry_sec"],
                duration=row["duration_sec"],
                eligible_crew=tuple(eligibility.get(row["id"], [])),
                forced=is_forced,
                forced_start=forced_start if is_forced else None,
            )
        )
    return jobs


def _plan_items(
    conn: sqlite3.Connection,
    round_id: str,
    clock_sec: int,
    placements: list[JobPlacement],
) -> list[dict]:
    """Merge fixed (already dispatched) work and proposed placements."""

    items: list[dict] = []
    for row in fetch_dispatches(conn, round_id):
        if row["status"] == "completed":
            end = row["completed_sec"]
        else:
            end = row["end_sec"]
        if end <= clock_sec:
            continue
        items.append(
            {
                "order_id": row["order_id"],
                "crew_id": row["crew_id"],
                "start_sec": row["start_sec"],
                "end_sec": end,
                "fixed": True,
            }
        )
    for placement in placements:
        items.append(
            {
                "order_id": placement.job.order_id,
                "crew_id": placement.crew_id,
                "start_sec": placement.start,
                "end_sec": placement.end,
                "fixed": False,
            }
        )
    items.sort(key=lambda x: (x["start_sec"], x["order_id"]))
    return items


def _persist_plan(conn: sqlite3.Connection, round_id: str, items: list[dict]) -> None:
    cur = conn.execute(
        "INSERT INTO plans (round_id, created_at) VALUES (?, ?)",
        (round_id, time.time()),
    )
    plan_id = cur.lastrowid
    conn.executemany(
        """
        INSERT INTO plan_items
            (plan_id, round_id, order_id, crew_id, start_sec, end_sec, fixed)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (plan_id, round_id, i["order_id"], i["crew_id"], i["start_sec"], i["end_sec"], int(i["fixed"]))
            for i in items
        ],
    )


# ---------------------------------------------------------------------------
# Round management
# ---------------------------------------------------------------------------


def create_round(conn: sqlite3.Connection, payload: RoundIn) -> None:
    with write_tx(conn):
        if fetch_round(conn, payload.id) is not None:
            raise APIError(409, "ROUND_EXISTS", f"round {payload.id} already exists")
        if len(payload.orders) > config.MAX_ORDERS_PER_ROUND:
            raise APIError(
                422,
                "TOO_MANY_ORDERS",
                f"a round accepts at most {config.MAX_ORDERS_PER_ROUND} orders, got {len(payload.orders)}",
            )
        if len(payload.crew) > config.MAX_CREW_PER_ROUND:
            raise APIError(
                422,
                "TOO_MANY_CREW",
                f"a round has at most {config.MAX_CREW_PER_ROUND} wardrobe staff, got {len(payload.crew)}",
            )
        now = time.time()
        conn.execute(
            "INSERT INTO rounds (id, created_at, clock_sec) VALUES (?, ?, 0)",
            (payload.id, now),
        )
        conn.executemany(
            "INSERT INTO crew (id, round_id, name) VALUES (?, ?, ?)",
            [(c.id, payload.id, c.name) for c in payload.crew],
        )
        crew_ids = {c.id for c in payload.crew}
        actors = {o.actor_id for o in payload.orders}
        if len(actors) != len(payload.orders):
            raise APIError(422, "DUPLICATE_ACTOR", "each actor may have only one order per round")
        for order in payload.orders:
            unknown = [c for c in order.eligible_crew if c not in crew_ids]
            if unknown:
                raise APIError(
                    422,
                    "UNKNOWN_CREW",
                    f"order {order.id}: unknown eligible crew {', '.join(unknown)}",
                )
            if order.exit_sec + order.duration_sec > order.next_entry_sec:
                raise APIError(
                    422,
                    "ORDER_INFEASIBLE",
                    f"order {order.id}: {order.duration_sec}s of work cannot fit between "
                    f"exit {order.exit_sec} and next entry {order.next_entry_sec}",
                )
            conn.execute(
                """
                INSERT INTO orders
                    (id, round_id, actor_id, exit_sec, next_entry_sec, duration_sec, status)
                VALUES (?, ?, ?, ?, ?, ?, 'pending')
                """,
                (
                    order.id,
                    payload.id,
                    order.actor_id,
                    order.exit_sec,
                    order.next_entry_sec,
                    order.duration_sec,
                ),
            )
            conn.executemany(
                "INSERT INTO order_eligibility (round_id, order_id, crew_id) VALUES (?, ?, ?)",
                [(payload.id, order.id, c) for c in order.eligible_crew],
            )


def get_round_state(conn: sqlite3.Connection, round_id: str) -> dict:
    round_row = fetch_round(conn, round_id)
    if round_row is None:
        raise APIError(404, "ROUND_NOT_FOUND", f"round {round_id} not found")
    eligibility = fetch_eligibility(conn, round_id)
    return {
        "id": round_row["id"],
        "clock_sec": round_row["clock_sec"],
        "crew": [dict(c) for c in fetch_crew(conn, round_id)],
        "orders": [
            {
                "id": o["id"],
                "actor_id": o["actor_id"],
                "exit_sec": o["exit_sec"],
                "next_entry_sec": o["next_entry_sec"],
                "duration_sec": o["duration_sec"],
                "status": o["status"],
                "eligible_crew": eligibility.get(o["id"], []),
            }
            for o in fetch_orders(conn, round_id)
        ],
        "dispatches": [dict(d) for d in fetch_dispatches(conn, round_id)],
    }


# ---------------------------------------------------------------------------
# Clock & completion (both may be posted at any time, including while a claim
# is being evaluated — they take independent short write transactions).
# ---------------------------------------------------------------------------


def advance_clock(conn: sqlite3.Connection, round_id: str, payload: ClockIn) -> dict:
    with write_tx(conn):
        round_row = fetch_round(conn, round_id)
        if round_row is None:
            raise APIError(404, "ROUND_NOT_FOUND", f"round {round_id} not found")
        if payload.clock_sec < round_row["clock_sec"]:
            raise APIError(
                422,
                "CLOCK_BACKWARDS",
                f"performance clock cannot move backwards: current {round_row['clock_sec']}, "
                f"requested {payload.clock_sec}",
            )
        conn.execute(
            "UPDATE rounds SET clock_sec = ? WHERE id = ?",
            (payload.clock_sec, round_id),
        )
        conn.execute(
            "INSERT INTO clock_events (round_id, from_sec, to_sec, created_at) VALUES (?, ?, ?, ?)",
            (round_id, round_row["clock_sec"], payload.clock_sec, time.time()),
        )
        return {"round_id": round_id, "clock_sec": payload.clock_sec}


def complete_order(
    conn: sqlite3.Connection, round_id: str, order_id: str, payload: CompleteIn
) -> dict:
    with write_tx(conn):
        round_row = fetch_round(conn, round_id)
        if round_row is None:
            raise APIError(404, "ROUND_NOT_FOUND", f"round {round_id} not found")
        dispatch = conn.execute(
            "SELECT * FROM dispatches WHERE round_id = ? AND order_id = ?",
            (round_id, order_id),
        ).fetchone()
        if dispatch is None:
            raise APIError(
                404, "DISPATCH_NOT_FOUND", f"order {order_id} has not been dispatched"
            )
        if dispatch["status"] == "completed":
            raise APIError(
                409,
                "ALREADY_COMPLETED",
                f"order {order_id} was already completed at second {dispatch['completed_sec']}",
            )
        completed_sec = (
            payload.completed_sec
            if payload.completed_sec is not None
            else round_row["clock_sec"]
        )
        if completed_sec < dispatch["start_sec"]:
            raise APIError(
                422,
                "COMPLETION_BEFORE_START",
                f"cannot complete at {completed_sec}s: work started at {dispatch['start_sec']}s",
            )
        if completed_sec > dispatch["end_sec"]:
            raise APIError(
                422,
                "COMPLETION_AFTER_PLANNED_END",
                f"late completion at {completed_sec}s exceeds planned end {dispatch['end_sec']}s; "
                "the original duration is the maximum footprint",
            )
        if completed_sec > round_row["clock_sec"]:
            raise APIError(
                422,
                "COMPLETION_IN_FUTURE",
                f"cannot complete at {completed_sec}s: performance clock is at {round_row['clock_sec']}s",
            )
        conn.execute(
            """
            UPDATE dispatches
               SET status = 'completed', completed_sec = ?
             WHERE round_id = ? AND order_id = ?
            """,
            (completed_sec, round_id, order_id),
        )
        conn.execute(
            "UPDATE orders SET status = 'completed' WHERE round_id = ? AND id = ?",
            (round_id, order_id),
        )
        return {
            "round_id": round_id,
            "order_id": order_id,
            "crew_id": dispatch["crew_id"],
            "start_sec": dispatch["start_sec"],
            "planned_end_sec": dispatch["end_sec"],
            "completed_sec": completed_sec,
            "early": completed_sec < dispatch["end_sec"],
        }


# ---------------------------------------------------------------------------
# Claim (dispatch) — the central transaction
# ---------------------------------------------------------------------------


def _evaluate_claim(
    conn: sqlite3.Connection, round_id: str, payload: ClaimIn
) -> tuple[list[JobPlacement], list[dict], sqlite3.Row, int, int]:
    """Read-only evaluation of a claim against the current snapshot.

    Pure function of the committed database state: performs no writes. Returns
    the solver placements, plan items, the target order row, forced
    ``start_sec`` and the current clock. Raises :class:`APIError` /
    :class:`Infeasible` when the claim cannot be honored.
    """

    round_row = fetch_round(conn, round_id)
    if round_row is None:
        raise APIError(404, "ROUND_NOT_FOUND", f"round {round_id} not found")
    clock_sec = round_row["clock_sec"]

    order_row = conn.execute(
        "SELECT * FROM orders WHERE round_id = ? AND id = ?",
        (round_id, payload.order_id),
    ).fetchone()
    if order_row is None:
        raise APIError(404, "ORDER_NOT_FOUND", f"order {payload.order_id} not found in round {round_id}")
    crew_row = conn.execute(
        "SELECT * FROM crew WHERE round_id = ? AND id = ?",
        (round_id, payload.crew_id),
    ).fetchone()
    if crew_row is None:
        raise APIError(404, "CREW_NOT_FOUND", f"crew {payload.crew_id} not found in round {round_id}")

    # Each order is dispatched at most once.
    if order_row["status"] != "pending":
        raise APIError(
            409,
            "ORDER_TAKEN",
            f"order {payload.order_id} is already {order_row['status']}",
        )

    eligibility = fetch_eligibility(conn, round_id)
    if payload.crew_id not in eligibility.get(payload.order_id, []):
        raise APIError(
            422,
            "CREW_NOT_ELIGIBLE",
            f"crew {payload.crew_id} is not allowed to handle order {payload.order_id}",
        )

    # Claiming starts work immediately, which is only possible after the actor
    # has left the stage: the current clock must be at or past exit_sec.
    if clock_sec < order_row["exit_sec"]:
        raise APIError(
            422,
            "ACTOR_NOT_EXITED",
            f"actor of order {payload.order_id} exits at {order_row['exit_sec']}s "
            f"but the performance clock is only at {clock_sec}s",
            [
                f"order {payload.order_id}: exit {order_row['exit_sec']}s > clock {clock_sec}s"
            ],
        )
    start_sec = clock_sec
    end_sec = start_sec + order_row["duration_sec"]
    if end_sec > order_row["next_entry_sec"]:
        raise Infeasible(
            "CLAIMED_ORDER_WINDOW_MISSED",
            f"order {payload.order_id} cannot finish on time: starting at {start_sec}s "
            f"ends at {end_sec}s but next entry is {order_row['next_entry_sec']}s",
            [
                f"order {payload.order_id}: clock {clock_sec}s, exit {order_row['exit_sec']}s, "
                f"duration {order_row['duration_sec']}s, deadline {order_row['next_entry_sec']}s"
            ],
        )

    orders, elig, crew_rows = _load_jobs(conn, round_id)
    crew_ids = tuple(c["id"] for c in crew_rows)
    fixed = _fixed_intervals(conn, round_id, clock_sec)

    # The claimed staff member must be free at the forced start.
    if any(
        iv.crew_id == payload.crew_id and iv.overlaps(start_sec, end_sec)
        for iv in fixed
    ):
        raise Infeasible(
            "STAFF_BUSY",
            f"crew {payload.crew_id} is already working at second {start_sec}",
            [
                f"crew {payload.crew_id} has overlapping work covering [{start_sec}, {end_sec})"
            ],
        )

    jobs = _build_jobs(orders, elig, payload.order_id, forced_start=start_sec)
    # Restrict the forced job to the staff member claiming it: the request is
    # "this crew member takes this order", so only that assignment is tested.
    for job in jobs:
        if job.order_id == payload.order_id:
            job.eligible_crew = (payload.crew_id,)

    placements = solve(jobs, fixed, crew_ids)
    # Sanity: the solver must have placed the claimed order at start_sec on
    # the claiming staff member. Defensive guard — under concurrent commits the
    # write-transaction re-evaluation normally catches this earlier.
    claimed_placement = next(
        (p for p in placements if p.job.order_id == payload.order_id), None
    )
    if (
        claimed_placement is None
        or claimed_placement.start != start_sec
        or claimed_placement.crew_id != payload.crew_id
    ):
        raise Infeasible(
            "STAFF_BUSY",
            f"crew {payload.crew_id} cannot start order {payload.order_id} at second {start_sec}",
            [
                f"crew {payload.crew_id} has no free slot covering [{start_sec}, {end_sec})"
            ],
        )
    # Proposed slots for the remaining pending orders (the claimed order's
    # placement becomes a fixed dispatch once the transaction commits).
    proposed_items = [
        {
            "order_id": p.job.order_id,
            "crew_id": p.crew_id,
            "start_sec": p.start,
            "end_sec": p.end,
            "fixed": False,
        }
        for p in placements
        if p.job.order_id != payload.order_id
    ]
    return placements, proposed_items, order_row, start_sec, clock_sec


def claim_order(conn: sqlite3.Connection, round_id: str, payload: ClaimIn) -> dict:
    # 1) Read-only snapshot pass: same verdict, but no write lock is held, so
    #    concurrent completion / clock-advance requests can still be posted.
    _, proposed_items, order_row, start_sec, clock_sec = _evaluate_claim(
        conn, round_id, payload
    )

    # 2) IMMEDIATE write transaction: re-evaluate against the last committed
    #    clock and staffing state. Anything posted in between (completion
    #    reports, clock advances) is already included here; if it invalidated
    #    the claim, this pass raises and nothing is dispatched.
    with write_tx(conn):
        placements, proposed_items, order_row, start_sec, clock_sec = _evaluate_claim(
            conn, round_id, payload
        )
        now = time.time()
        conn.execute(
            """
            INSERT INTO dispatches
                (round_id, order_id, crew_id, start_sec, duration_sec, end_sec,
                 completed_sec, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, NULL, 'active', ?)
            """,
            (
                round_id,
                payload.order_id,
                payload.crew_id,
                start_sec,
                order_row["duration_sec"],
                start_sec + order_row["duration_sec"],
                now,
            ),
        )
        conn.execute(
            "UPDATE orders SET status = 'dispatched' WHERE round_id = ? AND id = ?",
            (round_id, payload.order_id),
        )
        dispatch_row = conn.execute(
            "SELECT * FROM dispatches WHERE round_id = ? AND order_id = ?",
            (round_id, payload.order_id),
        ).fetchone()
        # Rebuild the full plan from the committed state: the new dispatch is
        # now part of the fixed intervals, plus proposed slots for the rest.
        items = _plan_items(conn, round_id, clock_sec, [])
        items.extend(proposed_items)
        items.sort(key=lambda x: (x["start_sec"], x["order_id"]))
        _persist_plan(conn, round_id, items)
    return {
        "round_id": round_id,
        "claimed": dict(dispatch_row),
        "clock_sec": clock_sec,
        "plan": items,
    }


def check_feasibility(conn: sqlite3.Connection, round_id: str) -> dict:
    round_row = fetch_round(conn, round_id)
    if round_row is None:
        raise APIError(404, "ROUND_NOT_FOUND", f"round {round_id} not found")
    clock_sec = round_row["clock_sec"]
    orders, elig, crew_rows = _load_jobs(conn, round_id)
    crew_ids = tuple(c["id"] for c in crew_rows)
    fixed = _fixed_intervals(conn, round_id, clock_sec)
    jobs = _build_jobs(orders, elig, forced_order_id=None)
    try:
        placements = solve(jobs, fixed, crew_ids)
    except Infeasible as exc:
        return {
            "round_id": round_id,
            "feasible": False,
            "clock_sec": clock_sec,
            "plan": [],
            "reason_code": exc.code,
            "reason": exc.message,
            "reasons": exc.reasons,
        }
    items = _plan_items(conn, round_id, clock_sec, placements)
    return {
        "round_id": round_id,
        "feasible": True,
        "clock_sec": clock_sec,
        "plan": items,
    }


def latest_plan(conn: sqlite3.Connection, round_id: str) -> list[dict]:
    round_row = fetch_round(conn, round_id)
    if round_row is None:
        raise APIError(404, "ROUND_NOT_FOUND", f"round {round_id} not found")
    return [dict(row) for row in fetch_latest_plan(conn, round_id)]
