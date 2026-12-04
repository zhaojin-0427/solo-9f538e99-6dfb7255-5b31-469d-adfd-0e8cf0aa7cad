"""HTTP routes for the costume handover (戏服交接) feature.

Mounted under ``/rounds/{round_id}`` so every custodian id is scoped to the
session's own wardrobe roster (本场服装员编号).

Primary paths follow the existing app's style; a few short aliases
(``/costumes``, ``/scan``, ``/sign``) are provided for discoverability.
"""
from __future__ import annotations

from fastapi import APIRouter

from . import costume_service, database
from .schemas import (
    BatchReceiveIn,
    BatchReceiveOut,
    CancelHandoverOut,
    CostumeTagBatchIn,
    CostumeTagListOut,
    CostumeTagOut,
    CustodyHistoryOut,
    HandoverCancelIn,
    HandoverCreateIn,
    HandoverOrderListOut,
    HandoverOrderOut,
)

router = APIRouter(prefix="/rounds/{round_id}", tags=["costume-handover"])


# ---------------------------------------------------------------------------
# Tags (衣标)
# ---------------------------------------------------------------------------


@router.post(
    "/costume-tags",
    status_code=201,
    response_model=CostumeTagListOut,
    summary="登记衣标和初始保管人（可批量）",
)
def register_costume_tags(round_id: str, payload: CostumeTagBatchIn) -> dict:
    """Register one or more clothing tags for the session.

    Every ``initial_keeper_id`` must be a wardrobe staff id already registered
    on the round (``POST /rounds`` crew). A tag id is unique within a session.
    """
    conn = database.connect()
    try:
        return costume_service.register_tags(conn, round_id, payload)
    finally:
        conn.close()


@router.post(
    "/costumes",
    status_code=201,
    response_model=CostumeTagListOut,
    include_in_schema=False,
)
def register_costumes_alias(round_id: str, payload: CostumeTagBatchIn) -> dict:
    return register_costume_tags(round_id, payload)


@router.get(
    "/costume-tags",
    response_model=CostumeTagListOut,
    summary="列出本场全部衣标（含当前保管人与可签收单）",
)
def list_costume_tags(round_id: str, keeper_id: str | None = None) -> dict:
    conn = database.connect()
    try:
        return costume_service.list_tags(conn, round_id, keeper_id)
    finally:
        conn.close()


@router.get(
    "/costume-tags/{tag_id}",
    response_model=CostumeTagOut,
    summary="按衣标查当前保管人及仍可签收的单",
)
def get_costume_tag(round_id: str, tag_id: str) -> dict:
    conn = database.connect()
    try:
        return costume_service.get_tag(conn, round_id, tag_id)
    finally:
        conn.close()


@router.get(
    "/costumes/{tag_id}",
    response_model=CostumeTagOut,
    include_in_schema=False,
)
def get_costume_alias(round_id: str, tag_id: str) -> dict:
    return get_costume_tag(round_id, tag_id)


@router.get(
    "/costume-tags/{tag_id}/custody-history",
    response_model=CustodyHistoryOut,
    summary="衣标保管责任转移流水（审计）",
)
def costume_tag_history(round_id: str, tag_id: str) -> dict:
    conn = database.connect()
    try:
        return costume_service.tag_history(conn, round_id, tag_id)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Handover orders (交接单)
# ---------------------------------------------------------------------------


@router.post(
    "/handovers",
    status_code=201,
    response_model=HandoverOrderOut,
    summary="保管人多件开单（可选独占留衣或允许并存）",
)
def create_handover(round_id: str, payload: HandoverCreateIn) -> dict:
    """Open a handover order listing one or more tags.

    The sender must currently hold every listed tag. With ``reserve=false``
    (default) several orders may list the same tag and the first successful
    batch wins it. With ``reserve=true`` the tags are hard-reserved for this
    order's receiver and competing creation is rejected with ``TAG_RESERVED``.
    """
    conn = database.connect()
    try:
        return costume_service.create_handover(conn, round_id, payload)
    finally:
        conn.close()


@router.get(
    "/handovers",
    response_model=HandoverOrderListOut,
    summary="列出本场交接单（可按人/衣标/状态过滤）",
)
def list_handovers(
    round_id: str,
    sender_id: str | None = None,
    receiver_id: str | None = None,
    tag_id: str | None = None,
    status: str | None = None,
) -> dict:
    conn = database.connect()
    try:
        return costume_service.list_handovers(
            conn, round_id, sender_id, receiver_id, tag_id, status
        )
    finally:
        conn.close()


@router.get(
    "/handovers/{order_id}",
    response_model=HandoverOrderOut,
    summary="交接单详情（逐件签收状态与可签性）",
)
def get_handover(round_id: str, order_id: str) -> dict:
    conn = database.connect()
    try:
        return costume_service.get_handover(conn, round_id, order_id)
    finally:
        conn.close()


@router.post(
    "/handovers/{order_id}/receive",
    status_code=201,
    response_model=BatchReceiveOut,
    summary="接衣人按单分批扫衣标签签收（整批原子）",
)
def receive_handover_batch(
    round_id: str, order_id: str, payload: BatchReceiveIn
) -> dict:
    """Scan one batch of tags against the order.

    The whole batch succeeds only when every tag is on the order, still
    unsigned and its custody snapshot still matches the order. On any
    conflict the batch is rejected with HTTP 409 ``BATCH_CONFLICT`` and a
    structured ``conflicts`` list; no custody changes. A successful batch
    transfers custody of exactly the scanned tags.
    """
    conn = database.connect()
    try:
        return costume_service.receive_batch(conn, round_id, order_id, payload)
    finally:
        conn.close()


@router.post(
    "/handovers/{order_id}/scan",
    status_code=201,
    response_model=BatchReceiveOut,
    include_in_schema=False,
)
def scan_handover_batch_alias(
    round_id: str, order_id: str, payload: BatchReceiveIn
) -> dict:
    return receive_handover_batch(round_id, order_id, payload)


@router.post(
    "/handovers/{order_id}/sign",
    status_code=201,
    response_model=BatchReceiveOut,
    include_in_schema=False,
)
def sign_handover_batch_alias(
    round_id: str, order_id: str, payload: BatchReceiveIn
) -> dict:
    return receive_handover_batch(round_id, order_id, payload)


@router.post(
    "/handovers/{order_id}/cancel",
    response_model=CancelHandoverOut,
    summary="撤单：只撤销仍未签的衣标，已签件不受影响",
)
def cancel_handover(
    round_id: str, order_id: str, payload: HandoverCancelIn | None = None
) -> dict:
    """Cancel the order's still-pending items.

    Already-signed items keep their new custodian, who may open further
    orders for them. The order becomes closed and its cancelled items can
    never be signed.
    """
    conn = database.connect()
    try:
        return costume_service.cancel_handover(conn, round_id, order_id, payload)
    finally:
        conn.close()
