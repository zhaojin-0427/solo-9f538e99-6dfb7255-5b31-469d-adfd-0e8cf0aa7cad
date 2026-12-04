"""Costume handover (戏服交接) business logic.

A 场次 (round) already owns the roster of wardrobe staff (``crew``); every
custodian / receiver id in this module is a crew id of that round.

Core invariants
---------------
* A tag (衣标) has exactly one current custodian and a monotonic
  ``custody_version`` bumped on every successful transfer.
* A handover order lists tags selected by its sender (the custodian at creation).
  Each order item remembers the tag's ``custody_version`` at creation
  (``base_custody_version``).
* A scan batch is validated as a whole inside one ``BEGIN IMMEDIATE``
  transaction: any conflict rejects the entire batch and transfers nothing.
  A pending item is signable only when the tag's version and current keeper
  still match the order's base snapshot — this is what makes an order stale
  after the garment moved (even if it later returned to the same keeper).
* ``reserve=True`` orders hold their tags exclusively: competing order
  creation for a reserved pending tag is rejected at creation.
* Cancelling an order only flips its still-pending items to ``cancelled``;
  signed items keep their transferred custody and may be handed on again.
"""
from __future__ import annotations

import sqlite3
import time
import uuid
from typing import Any

from .database import fetch_round, write_tx
from .services import APIError
from .schemas import (
    BatchReceiveIn,
    CostumeTagBatchIn,
    HandoverCancelIn,
    HandoverCreateIn,
)

# Conflict codes returned per scanned tag / per creation tag.
TAG_NOT_REGISTERED = "TAG_NOT_REGISTERED"
TAG_NOT_IN_ORDER = "TAG_NOT_IN_ORDER"
TAG_ALREADY_SIGNED = "TAG_ALREADY_SIGNED"
ITEM_CANCELLED = "ITEM_CANCELLED"
CUSTODIAN_CHANGED = "CUSTODIAN_CHANGED_AFTER_ORDER"
NOT_CURRENT_KEEPER = "NOT_CURRENT_KEEPER"
TAG_RESERVED = "TAG_RESERVED"
TAG_OPEN_ORDER_EXISTS = "TAG_OPEN_ORDER_EXISTS"
RECEIVER_MISMATCH = "RECEIVER_MISMATCH"
ORDER_NOT_FOUND = "HANDOVER_NOT_FOUND"
ORDER_NOT_OPEN = "ORDER_NOT_OPEN"
CREW_NOT_FOUND = "CREW_NOT_FOUND"
ROUND_NOT_FOUND = "ROUND_NOT_FOUND"
TAG_EXISTS = "TAG_EXISTS"
HANDOVER_EXISTS = "HANDOVER_EXISTS"
SELF_HANDOVER = "SELF_HANDOVER"
BATCH_CONFLICT = "BATCH_CONFLICT"


# ---------------------------------------------------------------------------
# Small loaders
# ---------------------------------------------------------------------------


def _require_round(conn: sqlite3.Connection, round_id: str) -> sqlite3.Row:
    row = fetch_round(conn, round_id)
    if row is None:
        raise APIError(404, ROUND_NOT_FOUND, f"round {round_id} not found")
    return row


def _crew_map(conn: sqlite3.Connection, round_id: str) -> dict[str, str]:
    rows = conn.execute(
        "SELECT id, name FROM crew WHERE round_id = ?", (round_id,)
    ).fetchall()
    return {r["id"]: r["name"] for r in rows}


def _require_crew(
    conn: sqlite3.Connection, round_id: str, crew_id: str, role: str
) -> sqlite3.Row:
    row = conn.execute(
        "SELECT id, name FROM crew WHERE round_id = ? AND id = ?",
        (round_id, crew_id),
    ).fetchone()
    if row is None:
        raise APIError(
            422,
            CREW_NOT_FOUND,
            f"{role} {crew_id} is not a registered wardrobe staff member of round {round_id}",
        )
    return row


def _fetch_tag(
    conn: sqlite3.Connection, round_id: str, tag_id: str
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM costume_tags WHERE round_id = ? AND tag_id = ?",
        (round_id, tag_id),
    ).fetchone()


def _fetch_order(
    conn: sqlite3.Connection, round_id: str, order_id: str
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM handover_orders WHERE round_id = ? AND id = ?",
        (round_id, order_id),
    ).fetchone()


def _conflict(
    tag_id: str,
    code: str,
    message: str,
    *,
    current_keeper_id: str | None = None,
    order_sender_id: str | None = None,
    base_version: int | None = None,
    current_version: int | None = None,
    order_id: str | None = None,
) -> dict[str, Any]:
    return {
        "tag_id": tag_id,
        "code": code,
        "message": message,
        "current_keeper_id": current_keeper_id,
        "order_sender_id": order_sender_id,
        "base_custody_version": base_version,
        "current_custody_version": current_version,
        "order_id": order_id,
    }


# ---------------------------------------------------------------------------
# Serialization / derived state
# ---------------------------------------------------------------------------


def _item_view(
    item: sqlite3.Row, tag: sqlite3.Row | None, order: sqlite3.Row
) -> dict[str, Any]:
    """Enrich one order item with its live signability / conflict reason."""
    current_version = tag["custody_version"] if tag is not None else None
    current_keeper = tag["current_keeper_id"] if tag is not None else None
    signable = (
        order["status"] == "open"
        and item["status"] == "pending"
        and tag is not None
        and current_version == item["base_custody_version"]
        and current_keeper == order["sender_id"]
    )
    conflict_code: str | None = None
    if item["status"] == "signed":
        conflict_code = TAG_ALREADY_SIGNED
    elif item["status"] == "cancelled":
        conflict_code = ITEM_CANCELLED
    elif item["status"] == "pending" and not signable:
        conflict_code = CUSTODIAN_CHANGED
    return {
        "tag_id": item["tag_id"],
        "tag_name": tag["name"] if tag is not None else "",
        "status": item["status"],
        "base_custody_version": item["base_custody_version"],
        "current_custody_version": current_version,
        "signable": signable,
        "conflict_code": conflict_code,
        "signed_at": item["signed_at"],
        "batch_id": item["batch_id"],
    }


def _order_dict(
    conn: sqlite3.Connection, order: sqlite3.Row, crew_names: dict[str, str] | None = None
) -> dict[str, Any]:
    crew_names = crew_names if crew_names is not None else _crew_map(conn, order["round_id"])
    item_rows = conn.execute(
        """
        SELECT hi.*, ct.name AS tag_name, ct.custody_version AS live_version,
               ct.current_keeper_id AS live_keeper
          FROM handover_items hi
          LEFT JOIN costume_tags ct
            ON ct.round_id = hi.round_id AND ct.tag_id = hi.tag_id
         WHERE hi.round_id = ? AND hi.order_id = ?
         ORDER BY hi.tag_id
        """,
        (order["round_id"], order["id"]),
    ).fetchall()
    items: list[dict[str, Any]] = []
    counts = {"pending": 0, "signed": 0, "cancelled": 0}
    for row in item_rows:
        tag_like = {
            "name": row["tag_name"],
            "custody_version": row["live_version"],
            "current_keeper_id": row["live_keeper"],
        } if row["live_version"] is not None else None
        # sqlite Row access by key works for the joined aliases; build a tiny
        # shim so _item_view can read tag fields uniformly.
        items.append(_item_view(row, _RowShim(tag_like) if tag_like else None, order))
        counts[row["status"]] += 1
    return {
        "round_id": order["round_id"],
        "id": order["id"],
        "sender_id": order["sender_id"],
        "sender_name": crew_names.get(order["sender_id"]),
        "receiver_id": order["receiver_id"],
        "receiver_name": crew_names.get(order["receiver_id"]),
        "reserve": bool(order["reserve"]),
        "status": order["status"],
        "note": order["note"],
        "created_at": order["created_at"],
        "closed_at": order["closed_at"],
        "items": items,
        "signed_count": counts["signed"],
        "pending_count": counts["pending"],
        "cancelled_count": counts["cancelled"],
    }


class _RowShim:
    """Minimal mapping stand-in for a tag row used by ``_item_view``."""

    def __init__(self, data: dict[str, Any]):
        self._data = data

    def __getitem__(self, key: str) -> Any:
        return self._data[key]


def _tag_order_refs(
    conn: sqlite3.Connection, round_id: str, tag_id: str
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (signable_order_refs, all_order_refs) for one tag."""
    rows = conn.execute(
        """
        SELECT ho.id AS order_id, ho.sender_id, ho.receiver_id, ho.reserve,
               ho.status AS order_status, ho.created_at,
               hi.status AS item_status, hi.base_custody_version,
               ct.custody_version AS current_version, ct.current_keeper_id
          FROM handover_items hi
          JOIN handover_orders ho
            ON ho.round_id = hi.round_id AND ho.id = hi.order_id
          JOIN costume_tags ct
            ON ct.round_id = hi.round_id AND ct.tag_id = hi.tag_id
         WHERE hi.round_id = ? AND hi.tag_id = ?
         ORDER BY ho.created_at, ho.id
        """,
        (round_id, tag_id),
    ).fetchall()
    names = _crew_map(conn, round_id)
    signable: list[dict[str, Any]] = []
    all_refs: list[dict[str, Any]] = []
    for r in rows:
        is_signable = (
            r["order_status"] == "open"
            and r["item_status"] == "pending"
            and r["current_version"] == r["base_custody_version"]
            and r["current_keeper_id"] == r["sender_id"]
        )
        conflict_code: str | None = None
        if r["item_status"] == "cancelled":
            conflict_code = ITEM_CANCELLED
        elif r["item_status"] == "pending" and not is_signable:
            conflict_code = CUSTODIAN_CHANGED
        ref = {
            "order_id": r["order_id"],
            "sender_id": r["sender_id"],
            "sender_name": names.get(r["sender_id"]),
            "receiver_id": r["receiver_id"],
            "receiver_name": names.get(r["receiver_id"]),
            "reserve": bool(r["reserve"]),
            "item_status": r["item_status"],
            "signable": is_signable,
            "conflict_code": conflict_code,
        }
        all_refs.append(ref)
        if is_signable:
            signable.append({k: ref[k] for k in (
                "order_id", "sender_id", "sender_name", "receiver_id",
                "receiver_name", "reserve", "item_status",
            )})
    return signable, all_refs


def _tag_dict(conn: sqlite3.Connection, tag: sqlite3.Row) -> dict[str, Any]:
    names = _crew_map(conn, tag["round_id"])
    signable, refs = _tag_order_refs(conn, tag["round_id"], tag["tag_id"])
    return {
        "round_id": tag["round_id"],
        "tag_id": tag["tag_id"],
        "name": tag["name"],
        "initial_keeper_id": tag["initial_keeper_id"],
        "initial_keeper_name": names.get(tag["initial_keeper_id"]),
        "current_keeper_id": tag["current_keeper_id"],
        "current_keeper_name": names.get(tag["current_keeper_id"]),
        "custody_version": tag["custody_version"],
        "registered_at": tag["registered_at"],
        "signable_orders": signable,
        "orders": refs,
    }


# ---------------------------------------------------------------------------
# Tag registration / queries
# ---------------------------------------------------------------------------


def register_tags(
    conn: sqlite3.Connection, round_id: str, payload: CostumeTagBatchIn
) -> dict[str, Any]:
    with write_tx(conn):
        _require_round(conn, round_id)
        now = time.time()
        registered: list[dict[str, Any]] = []
        for item in payload.tags:
            _require_crew(conn, round_id, item.initial_keeper_id, "initial keeper")
            existing = _fetch_tag(conn, round_id, item.tag_id)
            if existing is not None:
                raise APIError(
                    409,
                    TAG_EXISTS,
                    f"tag {item.tag_id} is already registered in round {round_id} "
                    f"(current keeper {existing['current_keeper_id']})",
                    reasons=[f"tag {item.tag_id} already registered"],
                    conflicts=[
                        _conflict(
                            item.tag_id,
                            TAG_EXISTS,
                            "衣标已登记",
                            current_keeper_id=existing["current_keeper_id"],
                        )
                    ],
                )
            conn.execute(
                """
                INSERT INTO costume_tags
                    (round_id, tag_id, name, initial_keeper_id, current_keeper_id,
                     custody_version, registered_at)
                VALUES (?, ?, ?, ?, ?, 0, ?)
                """,
                (
                    round_id,
                    item.tag_id,
                    item.name,
                    item.initial_keeper_id,
                    item.initial_keeper_id,
                    now,
                ),
            )
        # Return the full state of every tag in the batch (fresh rows).
        for item in payload.tags:
            row = _fetch_tag(conn, round_id, item.tag_id)
            registered.append(_tag_dict(conn, row))  # type: ignore[arg-type]
    return {"round_id": round_id, "registered": registered, "tags": registered}


def list_tags(
    conn: sqlite3.Connection, round_id: str, keeper_id: str | None = None
) -> dict[str, Any]:
    _require_round(conn, round_id)
    if keeper_id is not None:
        _require_crew(conn, round_id, keeper_id, "keeper filter")
        rows = conn.execute(
            "SELECT * FROM costume_tags WHERE round_id = ? AND current_keeper_id = ? ORDER BY tag_id",
            (round_id, keeper_id),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM costume_tags WHERE round_id = ? ORDER BY tag_id",
            (round_id,),
        ).fetchall()
    return {"round_id": round_id, "tags": [_tag_dict(conn, t) for t in rows]}


def get_tag(conn: sqlite3.Connection, round_id: str, tag_id: str) -> dict[str, Any]:
    _require_round(conn, round_id)
    tag = _fetch_tag(conn, round_id, tag_id)
    if tag is None:
        raise APIError(
            404,
            "TAG_NOT_FOUND",
            f"tag {tag_id} is not registered in round {round_id}",
        )
    return _tag_dict(conn, tag)


def tag_history(conn: sqlite3.Connection, round_id: str, tag_id: str) -> dict[str, Any]:
    _require_round(conn, round_id)
    tag = _fetch_tag(conn, round_id, tag_id)
    if tag is None:
        raise APIError(
            404,
            "TAG_NOT_FOUND",
            f"tag {tag_id} is not registered in round {round_id}",
        )
    events = conn.execute(
        """
        SELECT id, round_id, tag_id, order_id, batch_id, from_keeper_id,
               to_keeper_id, custody_version, created_at
          FROM custody_events
         WHERE round_id = ? AND tag_id = ?
         ORDER BY id
        """,
        (round_id, tag_id),
    ).fetchall()
    return {
        "round_id": round_id,
        "tag_id": tag_id,
        "current_keeper_id": tag["current_keeper_id"],
        "custody_version": tag["custody_version"],
        "events": [dict(e) for e in events],
    }


# ---------------------------------------------------------------------------
# Order creation
# ---------------------------------------------------------------------------


def create_handover(
    conn: sqlite3.Connection, round_id: str, payload: HandoverCreateIn
) -> dict[str, Any]:
    with write_tx(conn):
        _require_round(conn, round_id)
        sender = _require_crew(conn, round_id, payload.sender_id, "sender")
        receiver = _require_crew(conn, round_id, payload.receiver_id, "receiver")
        if payload.sender_id == payload.receiver_id:
            raise APIError(
                422,
                SELF_HANDOVER,
                "sender and receiver must be different wardrobe staff",
                reasons=["sender_id == receiver_id"],
            )
        if _fetch_order(conn, round_id, payload.id) is not None:
            raise APIError(
                409,
                HANDOVER_EXISTS,
                f"handover order {payload.id} already exists in round {round_id}",
            )

        tag_rows: dict[str, sqlite3.Row] = {}
        for tag_id in payload.tag_ids:
            tag = _fetch_tag(conn, round_id, tag_id)
            if tag is None:
                raise APIError(
                    422,
                    TAG_NOT_REGISTERED,
                    f"tag {tag_id} is not registered in round {round_id}",
                    reasons=[f"tag {tag_id} must be registered before opening an order"],
                    conflicts=[
                        _conflict(tag_id, TAG_NOT_REGISTERED, "衣标未登记")
                    ],
                )
            tag_rows[tag_id] = tag
            if tag["current_keeper_id"] != payload.sender_id:
                raise APIError(
                    409,
                    NOT_CURRENT_KEEPER,
                    f"sender {payload.sender_id} does not currently hold tag {tag_id}: "
                    f"current custodian is {tag['current_keeper_id']}",
                    reasons=[
                        f"tag {tag_id}: current keeper {tag['current_keeper_id']} "
                        f"!= sender {payload.sender_id}"
                    ],
                    conflicts=[
                        _conflict(
                            tag_id,
                            NOT_CURRENT_KEEPER,
                            "开单人不是该衣标当前保管人",
                            current_keeper_id=tag["current_keeper_id"],
                            order_sender_id=payload.sender_id,
                            base_version=tag["custody_version"],
                            current_version=tag["custody_version"],
                        )
                    ],
                )

        conflicts: list[dict[str, Any]] = []
        if payload.reserve:
            # A reserved order must not race with any already-open pending
            # listing of the same tags (coexist or reserve).
            placeholders = ",".join("?" for _ in payload.tag_ids)
            rows = conn.execute(
                f"""
                SELECT hi.tag_id, ho.id AS order_id, ho.reserve AS order_reserve
                  FROM handover_items hi
                  JOIN handover_orders ho
                    ON ho.round_id = hi.round_id AND ho.id = hi.order_id
                 WHERE hi.round_id = ?
                   AND hi.tag_id IN ({placeholders})
                   AND hi.status = 'pending'
                   AND ho.status = 'open'
                """,
                (round_id, *payload.tag_ids),
            ).fetchall()
            for r in rows:
                if r["order_reserve"]:
                    conflicts.append(
                        _conflict(
                            r["tag_id"],
                            TAG_RESERVED,
                            f"tag {r['tag_id']} is already hard-reserved by order {r['order_id']}",
                            order_id=r["order_id"],
                        )
                    )
                else:
                    conflicts.append(
                        _conflict(
                            r["tag_id"],
                            TAG_OPEN_ORDER_EXISTS,
                            f"tag {r['tag_id']} is already on open order {r['order_id']}; "
                            "cancel/finish it first or create a coexist order",
                            order_id=r["order_id"],
                        )
                    )
        else:
            # Coexist orders are allowed, but an active hard reservation wins:
            # the tag has already been reserved for another receiver.
            placeholders = ",".join("?" for _ in payload.tag_ids)
            rows = conn.execute(
                f"""
                SELECT hi.tag_id, ho.id AS order_id
                  FROM handover_items hi
                  JOIN handover_orders ho
                    ON ho.round_id = hi.round_id AND ho.id = hi.order_id
                 WHERE hi.round_id = ?
                   AND hi.tag_id IN ({placeholders})
                   AND hi.status = 'pending'
                   AND ho.status = 'open'
                   AND ho.reserve = 1
                """,
                (round_id, *payload.tag_ids),
            ).fetchall()
            for r in rows:
                conflicts.append(
                    _conflict(
                        r["tag_id"],
                        TAG_RESERVED,
                        f"tag {r['tag_id']} is reserved by order {r['order_id']}",
                        order_id=r["order_id"],
                    )
                )
        if conflicts:
            codes = {c["code"] for c in conflicts}
            code = TAG_RESERVED if TAG_RESERVED in codes else TAG_OPEN_ORDER_EXISTS
            raise APIError(
                409,
                code,
                f"cannot create order {payload.id}: {len(conflicts)} tag conflict(s)",
                reasons=[f"[{c['tag_id']}] {c['code']}: {c['message']}" for c in conflicts],
                conflicts=conflicts,
            )

        now = time.time()
        conn.execute(
            """
            INSERT INTO handover_orders
                (round_id, id, sender_id, receiver_id, reserve, status, note,
                 created_at, closed_at)
            VALUES (?, ?, ?, ?, ?, 'open', ?, ?, NULL)
            """,
            (
                round_id,
                payload.id,
                payload.sender_id,
                payload.receiver_id,
                1 if payload.reserve else 0,
                payload.note,
                now,
            ),
        )
        conn.executemany(
            """
            INSERT INTO handover_items
                (round_id, order_id, tag_id, base_custody_version, status,
                 signed_at, batch_id)
            VALUES (?, ?, ?, ?, 'pending', NULL, NULL)
            """,
            [
                (round_id, payload.id, tag_id, tag_rows[tag_id]["custody_version"])
                for tag_id in payload.tag_ids
            ],
        )
        order = _fetch_order(conn, round_id, payload.id)
        return _order_dict(conn, order)  # type: ignore[arg-type]


def list_handovers(
    conn: sqlite3.Connection,
    round_id: str,
    sender_id: str | None = None,
    receiver_id: str | None = None,
    tag_id: str | None = None,
    status: str | None = None,
) -> dict[str, Any]:
    _require_round(conn, round_id)
    clauses = ["ho.round_id = ?"]
    params: list[Any] = [round_id]
    if sender_id is not None:
        clauses.append("ho.sender_id = ?")
        params.append(sender_id)
    if receiver_id is not None:
        clauses.append("ho.receiver_id = ?")
        params.append(receiver_id)
    if status is not None:
        if status not in ("open", "closed"):
            raise APIError(422, "INVALID_STATUS", "status filter must be 'open' or 'closed'")
        clauses.append("ho.status = ?")
        params.append(status)
    if tag_id is not None:
        clauses.append(
            "EXISTS (SELECT 1 FROM handover_items hi WHERE hi.round_id = ho.round_id "
            "AND hi.order_id = ho.id AND hi.tag_id = ?)"
        )
        params.append(tag_id)
    rows = conn.execute(
        f"""
        SELECT ho.* FROM handover_orders ho
         WHERE {' AND '.join(clauses)}
         ORDER BY ho.created_at, ho.id
        """,
        params,
    ).fetchall()
    return {"round_id": round_id, "orders": [_order_dict(conn, o) for o in rows]}


def get_handover(conn: sqlite3.Connection, round_id: str, order_id: str) -> dict[str, Any]:
    _require_round(conn, round_id)
    order = _fetch_order(conn, round_id, order_id)
    if order is None:
        raise APIError(404, ORDER_NOT_FOUND, f"handover order {order_id} not found in round {round_id}")
    return _order_dict(conn, order)


# ---------------------------------------------------------------------------
# Batch receive (the central transaction)
# ---------------------------------------------------------------------------


def receive_batch(
    conn: sqlite3.Connection,
    round_id: str,
    order_id: str,
    payload: BatchReceiveIn,
) -> dict[str, Any]:
    with write_tx(conn):
        _require_round(conn, round_id)
        order = _fetch_order(conn, round_id, order_id)
        if order is None:
            raise APIError(404, ORDER_NOT_FOUND, f"handover order {order_id} not found in round {round_id}")
        if payload.receiver_id != order["receiver_id"]:
            raise APIError(
                422,
                RECEIVER_MISMATCH,
                f"batch receiver {payload.receiver_id} does not match order {order_id}'s "
                f"receiver {order['receiver_id']}",
                reasons=[
                    f"order {order_id} receiver is {order['receiver_id']}, "
                    f"scan claims {payload.receiver_id}"
                ],
            )

        item_rows = conn.execute(
            "SELECT * FROM handover_items WHERE round_id = ? AND order_id = ?",
            (round_id, order_id),
        ).fetchall()
        items = {r["tag_id"]: r for r in item_rows}
        tag_rows = {
            r["tag_id"]: r
            for r in conn.execute(
                f"SELECT * FROM costume_tags WHERE round_id = ? "
                f"AND tag_id IN ({','.join('?' for _ in payload.tags)})",
                (round_id, *payload.tags),
            ).fetchall()
        }

        # ---- Whole-batch validation: collect every conflict first. ----
        conflicts: list[dict[str, Any]] = []
        for tag_id in payload.tags:
            tag = tag_rows.get(tag_id)
            if tag is None:
                conflicts.append(
                    _conflict(
                        tag_id,
                        TAG_NOT_REGISTERED,
                        "扫到的衣标未在本场登记（属于单外衣标）",
                        order_id=order_id,
                    )
                )
                continue
            item = items.get(tag_id)
            if item is None:
                conflicts.append(
                    _conflict(
                        tag_id,
                        TAG_NOT_IN_ORDER,
                        f"衣标 {tag_id} 不在交接单 {order_id} 的清单内（单外衣标）",
                        current_keeper_id=tag["current_keeper_id"],
                        order_sender_id=order["sender_id"],
                        order_id=order_id,
                    )
                )
                continue
            if item["status"] == "signed":
                conflicts.append(
                    _conflict(
                        tag_id,
                        TAG_ALREADY_SIGNED,
                        f"衣标 {tag_id} 在本单已签收（批次 {item['batch_id']}），不能重复收",
                        current_keeper_id=tag["current_keeper_id"],
                        order_sender_id=order["sender_id"],
                        base_version=item["base_custody_version"],
                        current_version=tag["custody_version"],
                        order_id=order_id,
                    )
                )
                continue
            if item["status"] == "cancelled":
                conflicts.append(
                    _conflict(
                        tag_id,
                        ITEM_CANCELLED,
                        f"衣标 {tag_id} 在撤单时已撤销，不能再签收",
                        current_keeper_id=tag["current_keeper_id"],
                        order_sender_id=order["sender_id"],
                        order_id=order_id,
                    )
                )
                continue
            if (
                tag["custody_version"] != item["base_custody_version"]
                or tag["current_keeper_id"] != order["sender_id"]
            ):
                conflicts.append(
                    _conflict(
                        tag_id,
                        CUSTODIAN_CHANGED,
                        "开单后该衣标保管责任已变动（可能已被别的单签收或转回原保管人），本单对它失效",
                        current_keeper_id=tag["current_keeper_id"],
                        order_sender_id=order["sender_id"],
                        base_version=item["base_custody_version"],
                        current_version=tag["custody_version"],
                        order_id=order_id,
                    )
                )

        if conflicts:
            # Nothing has been written; the write transaction rolls back on
            # APIError via write_tx. The whole batch is returned to the caller.
            raise APIError(
                409,
                BATCH_CONFLICT,
                f"扫描批次含 {len(conflicts)} 个冲突衣标，整批退回，未转移任何保管责任",
                reasons=[f"[{c['tag_id']}] {c['code']}: {c['message']}" for c in conflicts],
                conflicts=conflicts,
            )

        # ---- All tags valid: commit the batch and transfer custody. ----
        batch_id = "B-" + uuid.uuid4().hex[:16]
        now = time.time()
        conn.execute(
            """
            INSERT INTO handover_batches
                (batch_id, round_id, order_id, receiver_id, tag_count, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (batch_id, round_id, order_id, payload.receiver_id, len(payload.tags), now),
        )
        transfers: list[dict[str, Any]] = []
        for tag_id in payload.tags:
            tag = tag_rows[tag_id]
            item = items[tag_id]
            from_keeper = tag["current_keeper_id"]
            new_version = tag["custody_version"] + 1
            conn.execute(
                "UPDATE costume_tags SET current_keeper_id = ?, custody_version = ? "
                "WHERE round_id = ? AND tag_id = ?",
                (payload.receiver_id, new_version, round_id, tag_id),
            )
            conn.execute(
                "UPDATE handover_items SET status = 'signed', signed_at = ?, batch_id = ? "
                "WHERE round_id = ? AND order_id = ? AND tag_id = ?",
                (now, batch_id, round_id, order_id, tag_id),
            )
            conn.execute(
                """
                INSERT INTO custody_events
                    (round_id, tag_id, order_id, batch_id, from_keeper_id,
                     to_keeper_id, custody_version, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    round_id,
                    tag_id,
                    order_id,
                    batch_id,
                    from_keeper,
                    payload.receiver_id,
                    new_version,
                    now,
                ),
            )
            transfers.append(
                {
                    "tag_id": tag_id,
                    "from_keeper_id": from_keeper,
                    "to_keeper_id": payload.receiver_id,
                    "custody_version": new_version,
                }
            )

        pending_left = conn.execute(
            "SELECT COUNT(*) AS n FROM handover_items "
            "WHERE round_id = ? AND order_id = ? AND status = 'pending'",
            (round_id, order_id),
        ).fetchone()["n"]
        if pending_left == 0:
            conn.execute(
                "UPDATE handover_orders SET status = 'closed', closed_at = ? "
                "WHERE round_id = ? AND id = ?",
                (now, round_id, order_id),
            )
        fresh_order = _fetch_order(conn, round_id, order_id)
        order_view = _order_dict(conn, fresh_order)  # type: ignore[arg-type]
    return {
        "round_id": round_id,
        "order_id": order_id,
        "batch_id": batch_id,
        "received_tags": list(payload.tags),
        "transfers": transfers,
        "signed_count": len(payload.tags),
        "order_status": order_view["status"],
        "order": order_view,
    }


# ---------------------------------------------------------------------------
# Cancellation (unsigned items only)
# ---------------------------------------------------------------------------


def cancel_handover(
    conn: sqlite3.Connection,
    round_id: str,
    order_id: str,
    payload: HandoverCancelIn | None = None,
) -> dict[str, Any]:
    payload = payload or HandoverCancelIn()
    with write_tx(conn):
        _require_round(conn, round_id)
        order = _fetch_order(conn, round_id, order_id)
        if order is None:
            raise APIError(404, ORDER_NOT_FOUND, f"handover order {order_id} not found in round {round_id}")
        if payload.operator_id is not None and payload.operator_id != order["sender_id"]:
            # The order is opened by its sender; only that staff member cancels.
            raise APIError(
                422,
                "CANCEL_OPERATOR_MISMATCH",
                f"operator {payload.operator_id} is not the order sender {order['sender_id']}",
            )
        pending = conn.execute(
            "SELECT tag_id FROM handover_items WHERE round_id = ? AND order_id = ? "
            "AND status = 'pending' ORDER BY tag_id",
            (round_id, order_id),
        ).fetchall()
        if not pending:
            raise APIError(
                409,
                ORDER_NOT_OPEN,
                f"order {order_id} has no unsigned items left to cancel",
                reasons=["all items are signed or already cancelled"],
            )
        now = time.time()
        cancelled_tags = [r["tag_id"] for r in pending]
        conn.executemany(
            "UPDATE handover_items SET status = 'cancelled' "
            "WHERE round_id = ? AND order_id = ? AND tag_id = ? AND status = 'pending'",
            [(round_id, order_id, t) for t in cancelled_tags],
        )
        # Cancelling sweeps every still-pending item, so the order has no
        # actionable items left and becomes closed. Signed items are untouched.
        conn.execute(
            "UPDATE handover_orders SET status = 'closed', closed_at = ? "
            "WHERE round_id = ? AND id = ?",
            (now, round_id, order_id),
        )
        fresh = _fetch_order(conn, round_id, order_id)
        view = _order_dict(conn, fresh)  # type: ignore[arg-type]
        signed_tags = [i["tag_id"] for i in view["items"] if i["status"] == "signed"]
    return {
        "round_id": round_id,
        "order_id": order_id,
        "status": view["status"],
        "cancelled_tags": cancelled_tags,
        "signed_tags": signed_tags,
        "order": view,
    }
