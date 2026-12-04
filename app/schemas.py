"""Pydantic request/response models."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator

# --------------------------------------------------------------------------
# Requests
# --------------------------------------------------------------------------


class OrderIn(BaseModel):
    id: str = Field(..., min_length=1, max_length=64)
    actor_id: str = Field(..., min_length=1, max_length=64)
    exit_sec: int = Field(..., ge=0, description="second the actor leaves the stage")
    next_entry_sec: int = Field(..., ge=0, description="second the actor must be back on stage")
    duration_sec: int = Field(..., gt=0, description="seconds the quick change takes")
    eligible_crew: list[str] = Field(..., min_length=1)

    @field_validator("eligible_crew")
    @classmethod
    def _unique_crew(cls, v: list[str]) -> list[str]:
        if len(set(v)) != len(v):
            raise ValueError("duplicate crew ids in eligible_crew")
        return v

    @field_validator("next_entry_sec")
    @classmethod
    def _window(cls, v: int, info) -> int:
        exit_sec = info.data.get("exit_sec")
        if exit_sec is not None and v < exit_sec:
            raise ValueError("next_entry_sec must be >= exit_sec")
        return v


class CrewIn(BaseModel):
    id: str = Field(..., min_length=1, max_length=64)
    name: str = Field(..., min_length=1, max_length=128)


class RoundIn(BaseModel):
    id: str = Field(..., min_length=1, max_length=64)
    crew: list[CrewIn] = Field(..., min_length=1, max_length=3)
    orders: list[OrderIn] = Field(..., min_length=1, max_length=12)

    @field_validator("crew", "orders")
    @classmethod
    def _unique_ids(cls, v, info) -> list:
        key = "id"
        ids = [getattr(item, key) for item in v]
        if len(set(ids)) != len(ids):
            raise ValueError(f"duplicate {key} values")
        return v


class ClaimIn(BaseModel):
    order_id: str = Field(..., min_length=1, max_length=64)
    crew_id: str = Field(..., min_length=1, max_length=64)


class ClockIn(BaseModel):
    clock_sec: int = Field(..., ge=0, description="new performance-clock second; must not go backwards")


class CompleteIn(BaseModel):
    completed_sec: int | None = Field(
        default=None,
        ge=0,
        description="actual completion second; defaults to the current clock",
    )


# --------------------------------------------------------------------------
# Responses
# --------------------------------------------------------------------------


class OrderOut(BaseModel):
    id: str
    actor_id: str
    exit_sec: int
    next_entry_sec: int
    duration_sec: int
    status: Literal["pending", "dispatched", "completed"]
    eligible_crew: list[str]


class CrewOut(BaseModel):
    id: str
    name: str


class DispatchOut(BaseModel):
    order_id: str
    crew_id: str
    start_sec: int
    duration_sec: int
    end_sec: int
    completed_sec: int | None
    status: Literal["active", "completed"]


class PlanItemOut(BaseModel):
    order_id: str
    crew_id: str
    start_sec: int
    end_sec: int
    fixed: bool = Field(..., description="true = already dispatched, false = proposed for a pending order")


class RoundOut(BaseModel):
    id: str
    clock_sec: int
    crew: list[CrewOut]
    orders: list[OrderOut]
    dispatches: list[DispatchOut]


class ClaimResponse(BaseModel):
    round_id: str
    claimed: DispatchOut
    clock_sec: int
    plan: list[PlanItemOut] = Field(
        ..., description="feasible arrangement: dispatched work plus a slot for every remaining order"
    )


class FeasibilityResponse(BaseModel):
    round_id: str
    feasible: bool
    clock_sec: int
    plan: list[PlanItemOut]
    reason_code: str | None = None
    reason: str | None = None
    reasons: list[str] = Field(default_factory=list)


class ErrorResponse(BaseModel):
    detail: str
    code: str
    reasons: list[str] = Field(default_factory=list)


# --------------------------------------------------------------------------
# Costume handover (戏服交接)
# --------------------------------------------------------------------------


class CostumeTagIn(BaseModel):
    tag_id: str = Field(..., min_length=1, max_length=64, description="服装标签编号（衣标）")
    name: str = Field(default="", max_length=128, description="衣标对应的衣物名称，如“两侧台轮共用披肩”")
    initial_keeper_id: str = Field(
        ..., min_length=1, max_length=64, description="初始保管人编号，必须是本场已登记的服装员"
    )


class CostumeTagBatchIn(BaseModel):
    tags: list[CostumeTagIn] = Field(..., min_length=1, max_length=50)

    @field_validator("tags")
    @classmethod
    def _unique_tag_ids(cls, v: list[CostumeTagIn]) -> list[CostumeTagIn]:
        ids = [t.tag_id for t in v]
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate tag_id in registration batch")
        return v


class HandoverCreateIn(BaseModel):
    id: str = Field(..., min_length=1, max_length=64, description="交接单号")
    sender_id: str = Field(..., min_length=1, max_length=64, description="开单保管人编号（当前持衣的本场服装员）")
    receiver_id: str = Field(..., min_length=1, max_length=64, description="接衣人编号（本场服装员）")
    tag_ids: list[str] = Field(..., min_length=1, max_length=50, description="本单交接的衣标列表，可多件")
    reserve: bool = Field(
        default=False,
        description="true=开单即给接衣人留衣（独占预约，阻止其他单再含这些衣标）；"
        "false=允许与其他单并存，由先签收者接衣",
    )
    note: str = Field(default="", max_length=256)

    @field_validator("tag_ids")
    @classmethod
    def _unique_tag_ids(cls, v: list[str]) -> list[str]:
        if len(set(v)) != len(v):
            raise ValueError("duplicate tag_id in handover order")
        return v


class BatchReceiveIn(BaseModel):
    receiver_id: str = Field(..., min_length=1, max_length=64, description="扫批接衣的服装员编号，须与开单接衣人一致")
    tags: list[str] = Field(..., min_length=1, max_length=50, description="本批扫描到的衣标；整批要么全部签收，要么全部退回")

    @field_validator("tags")
    @classmethod
    def _unique_scans(cls, v: list[str]) -> list[str]:
        if len(set(v)) != len(v):
            raise ValueError("duplicate tag_id within one scan batch")
        return v


class HandoverCancelIn(BaseModel):
    operator_id: str | None = Field(default=None, max_length=64, description="撤单操作人（可选，记录用）")
    reason: str | None = Field(default=None, max_length=256)


# --------------------------------------------------------------------------
# Costume handover responses
# --------------------------------------------------------------------------


class ConflictOut(BaseModel):
    tag_id: str
    code: str
    message: str
    current_keeper_id: str | None = None
    order_sender_id: str | None = None
    base_custody_version: int | None = None
    current_custody_version: int | None = None
    order_id: str | None = None


class SignableOrderRefOut(BaseModel):
    order_id: str
    sender_id: str
    sender_name: str | None = None
    receiver_id: str
    receiver_name: str | None = None
    reserve: bool
    item_status: Literal["pending", "signed", "cancelled"]


class TagOrderRefOut(SignableOrderRefOut):
    signable: bool
    conflict_code: str | None = None


class CostumeTagOut(BaseModel):
    round_id: str
    tag_id: str
    name: str
    initial_keeper_id: str
    initial_keeper_name: str | None = None
    current_keeper_id: str
    current_keeper_name: str | None = None
    custody_version: int
    registered_at: float
    signable_orders: list[SignableOrderRefOut] = Field(default_factory=list)
    orders: list[TagOrderRefOut] = Field(default_factory=list)


class CostumeTagListOut(BaseModel):
    round_id: str
    tags: list[CostumeTagOut]


class HandoverItemOut(BaseModel):
    tag_id: str
    tag_name: str = ""
    status: Literal["pending", "signed", "cancelled"]
    base_custody_version: int
    current_custody_version: int | None = None
    signable: bool
    conflict_code: str | None = None
    signed_at: float | None = None
    batch_id: str | None = None


class HandoverOrderOut(BaseModel):
    round_id: str
    id: str
    sender_id: str
    sender_name: str | None = None
    receiver_id: str
    receiver_name: str | None = None
    reserve: bool
    status: Literal["open", "closed"]
    note: str
    created_at: float
    closed_at: float | None = None
    items: list[HandoverItemOut]
    signed_count: int
    pending_count: int
    cancelled_count: int


class HandoverOrderListOut(BaseModel):
    round_id: str
    orders: list[HandoverOrderOut]


class BatchTransferOut(BaseModel):
    tag_id: str
    from_keeper_id: str
    to_keeper_id: str
    custody_version: int


class BatchReceiveOut(BaseModel):
    round_id: str
    order_id: str
    batch_id: str
    received_tags: list[str]
    transfers: list[BatchTransferOut]
    signed_count: int
    order_status: Literal["open", "closed"]
    order: HandoverOrderOut


class CustodyEventOut(BaseModel):
    id: int
    round_id: str
    tag_id: str
    order_id: str
    batch_id: str | None = None
    from_keeper_id: str
    to_keeper_id: str
    custody_version: int
    created_at: float


class CustodyHistoryOut(BaseModel):
    round_id: str
    tag_id: str
    current_keeper_id: str
    custody_version: int
    events: list[CustodyEventOut]


class CancelHandoverOut(BaseModel):
    round_id: str
    order_id: str
    status: Literal["open", "closed"]
    cancelled_tags: list[str]
    signed_tags: list[str]
    order: HandoverOrderOut
