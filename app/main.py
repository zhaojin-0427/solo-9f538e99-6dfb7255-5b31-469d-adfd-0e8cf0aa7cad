"""FastAPI application: wardrobe quick-change dispatch service."""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from . import database, services
from .schemas import (
    ClaimIn,
    ClaimResponse,
    ClockIn,
    CompleteIn,
    FeasibilityResponse,
    PlanItemOut,
    RoundIn,
    RoundOut,
)
from .scheduler import Infeasible


@asynccontextmanager
async def lifespan(_: FastAPI):
    conn = database.connect()
    try:
        database.init_db(conn)
    finally:
        conn.close()
    yield


app = FastAPI(
    title="Wardrobe Quick-Change Dispatch",
    version="1.0.0",
    description=(
        "Backstage quick-change dispatch. A wardrobe staff member claims an "
        "order; the order is dispatched only when both it and every remaining "
        "order can still be completed on time with the currently available staff."
    ),
    lifespan=lifespan,
)


@app.exception_handler(services.APIError)
async def _api_error_handler(_: Request, exc: services.APIError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail, "code": exc.code, "reasons": exc.reasons},
    )


@app.exception_handler(Infeasible)
async def _infeasible_handler(_: Request, exc: Infeasible) -> JSONResponse:
    # A rejected claim changes nothing: existing dispatches stay as they are.
    return JSONResponse(
        status_code=409,
        content={"detail": exc.message, "code": exc.code, "reasons": exc.reasons},
    )


@app.get("/health", tags=["meta"])
def health() -> dict:
    return {"status": "ok"}


@app.post("/rounds", response_model=RoundOut, status_code=201, tags=["rounds"])
def create_round(payload: RoundIn) -> dict:
    conn = database.connect()
    try:
        services.create_round(conn, payload)
        return services.get_round_state(conn, payload.id)
    finally:
        conn.close()


@app.get("/rounds/{round_id}", response_model=RoundOut, tags=["rounds"])
def get_round(round_id: str) -> dict:
    conn = database.connect()
    try:
        return services.get_round_state(conn, round_id)
    finally:
        conn.close()


@app.post("/rounds/{round_id}/clock", tags=["clock"])
def advance_clock(round_id: str, payload: ClockIn) -> dict:
    """Advance the performance clock. Never moves backwards.

    Can be posted at any time, including while a claim is being evaluated; it
    takes its own short write transaction and is visible to the final
    validation pass of any claim in flight.
    """

    conn = database.connect()
    try:
        return services.advance_clock(conn, round_id, payload)
    finally:
        conn.close()


@app.post(
    "/rounds/{round_id}/claims",
    response_model=ClaimResponse,
    status_code=201,
    tags=["dispatch"],
)
def claim_order(round_id: str, payload: ClaimIn) -> dict:
    """Claim an order and start working on it immediately.

    Succeeds only when the claimed order *and* every remaining pending order
    can all finish before their actors' next entrances. The response carries
    one feasible arrangement (already dispatched work plus a proposed slot for
    each remaining order). On failure HTTP 409 explains the reason and the
    existing dispatches are untouched.
    """

    conn = database.connect()
    try:
        return services.claim_order(conn, round_id, payload)
    finally:
        conn.close()


@app.post("/rounds/{round_id}/orders/{order_id}/complete", tags=["dispatch"])
def complete_order(round_id: str, order_id: str, payload: CompleteIn) -> dict:
    """Report completion. Early completion frees the staff member sooner;
    without a report, the original duration keeps occupying the staff member.
    """

    conn = database.connect()
    try:
        return services.complete_order(conn, round_id, order_id, payload)
    finally:
        conn.close()


@app.get(
    "/rounds/{round_id}/feasibility",
    response_model=FeasibilityResponse,
    tags=["dispatch"],
)
def feasibility(round_id: str) -> dict:
    """Dry-run: can every pending order still be completed on time right now?"""

    conn = database.connect()
    try:
        return services.check_feasibility(conn, round_id)
    finally:
        conn.close()


@app.get(
    "/rounds/{round_id}/plan",
    response_model=list[PlanItemOut],
    tags=["dispatch"],
)
def latest_plan(round_id: str) -> list[dict]:
    """Last feasible arrangement stored by the most recent successful claim."""

    conn = database.connect()
    try:
        return services.latest_plan(conn, round_id)
    finally:
        conn.close()
