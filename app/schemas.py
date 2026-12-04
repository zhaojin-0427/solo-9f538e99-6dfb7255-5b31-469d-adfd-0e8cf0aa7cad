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
