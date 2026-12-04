"""End-to-end API tests for the dispatch rules."""
from __future__ import annotations

from tests.conftest import make_round_payload, order


# --------------------------------------------------------------------------
# Round setup / validation
# --------------------------------------------------------------------------


def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


def test_create_round_and_get_state(client):
    payload = make_round_payload(
        orders=[order("o1", "a1", 10, 40, 8, ["w1", "w2"])]
    )
    r = client.post("/rounds", json=payload)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["clock_sec"] == 0
    assert body["orders"][0]["status"] == "pending"
    assert body["orders"][0]["eligible_crew"] == ["w1", "w2"]

    r2 = client.get("/rounds/r1")
    assert r2.status_code == 200
    assert r2.json()["id"] == "r1"


def test_duplicate_round_rejected(client):
    client.post("/rounds", json=make_round_payload(orders=[order("o1", "a1", 0, 10, 2, ["w1"])]))
    r = client.post("/rounds", json=make_round_payload(orders=[order("o1", "a1", 0, 10, 2, ["w1"])]))
    assert r.status_code == 409
    assert r.json()["code"] == "ROUND_EXISTS"


def test_one_order_per_actor_enforced(client):
    payload = make_round_payload(
        orders=[
            order("o1", "a1", 0, 20, 3, ["w1"]),
            order("o2", "a1", 0, 20, 3, ["w1"]),
        ]
    )
    r = client.post("/rounds", json=payload)
    assert r.status_code == 422


def test_unknown_eligible_crew_rejected(client):
    payload = make_round_payload(orders=[order("o1", "a1", 0, 20, 3, ["w9"])])
    r = client.post("/rounds", json=payload)
    assert r.status_code == 422
    assert r.json()["code"] == "UNKNOWN_CREW"


def test_order_cannot_fit_its_window_rejected(client):
    payload = make_round_payload(orders=[order("o1", "a1", 0, 4, 5, ["w1"])])
    r = client.post("/rounds", json=payload)
    assert r.status_code == 422
    assert r.json()["code"] == "ORDER_INFEASIBLE"


def test_limit_12_orders(client):
    orders = [order(f"o{i}", f"a{i}", 0, 100, 2, ["w1"]) for i in range(13)]
    r = client.post("/rounds", json=make_round_payload(orders=orders))
    assert r.status_code == 422


def test_limit_3_crew(client):
    crew = [{"id": f"w{i}", "name": f"n{i}"} for i in range(4)]
    r = client.post("/rounds", json=make_round_payload(crew=crew, orders=[order("o1", "a1", 0, 10, 2, ["w0"])]))
    assert r.status_code == 422


# --------------------------------------------------------------------------
# Claim rules
# --------------------------------------------------------------------------


def _two_order_round(client):
    payload = make_round_payload(
        orders=[
            order("o1", "a1", 10, 40, 8, ["w1", "w2"]),
            order("o2", "a2", 12, 50, 10, ["w1", "w2"]),
        ]
    )
    assert client.post("/rounds", json=payload).status_code == 201


def test_claim_before_exit_rejected(client):
    _two_order_round(client)
    # clock 0 < exit 10: claiming starts work immediately, impossible yet.
    r = client.post("/rounds/r1/claims", json={"order_id": "o1", "crew_id": "w1"})
    assert r.status_code == 422
    body = r.json()
    assert body["code"] == "ACTOR_NOT_EXITED"
    # Nothing changed.
    state = client.get("/rounds/r1").json()
    assert state["orders"][0]["status"] == "pending"
    assert state["dispatches"] == []


def test_successful_claim_returns_plan(client):
    _two_order_round(client)
    assert client.post("/rounds/r1/clock", json={"clock_sec": 10}).status_code == 200
    r = client.post("/rounds/r1/claims", json={"order_id": "o1", "crew_id": "w1"})
    assert r.status_code == 201, r.text
    body = r.json()
    claimed = body["claimed"]
    assert claimed["order_id"] == "o1"
    assert claimed["crew_id"] == "w1"
    assert claimed["start_sec"] == 10
    assert claimed["end_sec"] == 18
    assert claimed["status"] == "active"
    # Plan covers the fixed dispatch plus every remaining pending order.
    plan = body["plan"]
    fixed = [p for p in plan if p["fixed"]]
    proposed = [p for p in plan if not p["fixed"]]
    assert len(fixed) == 1 and fixed[0]["order_id"] == "o1"
    assert len(proposed) == 1 and proposed[0]["order_id"] == "o2"
    assert proposed[0]["start_sec"] >= 12
    assert proposed[0]["end_sec"] <= 50


def test_duplicate_claim_rejected(client):
    _two_order_round(client)
    client.post("/rounds/r1/clock", json={"clock_sec": 10})
    assert client.post("/rounds/r1/claims", json={"order_id": "o1", "crew_id": "w1"}).status_code == 201
    r = client.post("/rounds/r1/claims", json={"order_id": "o1", "crew_id": "w2"})
    assert r.status_code == 409
    assert r.json()["code"] == "ORDER_TAKEN"


def test_ineligible_crew_rejected(client):
    _two_order_round(client)
    client.post("/rounds/r1/clock", json={"clock_sec": 10})
    r = client.post("/rounds/r1/claims", json={"order_id": "o1", "crew_id": "w3"})
    assert r.status_code == 422
    assert r.json()["code"] == "CREW_NOT_ELIGIBLE"


def test_crew_busy_at_claim_time(client):
    # Two w1-only jobs overlapping windows; after o1 starts, o2 can no longer
    # fit on the only staff member before its deadline.
    payload = make_round_payload(
        orders=[
            order("o1", "a1", 0, 30, 10, ["w1"]),
            order("o2", "a2", 5, 12, 5, ["w1"]),
        ]
    )
    client.post("/rounds", json=payload)
    client.post("/rounds/r1/clock", json={"clock_sec": 5})
    r = client.post("/rounds/r1/claims", json={"order_id": "o1", "crew_id": "w1"})
    assert r.status_code == 409
    # The forced claim itself collides with o2's only feasible arrangement
    # during the global search; the exact code is one of the two 409 reasons.
    assert r.json()["code"] in {"STAFF_BUSY", "NO_FEASIBLE_SCHEDULE"}
    assert r.json()["reasons"]
    state = client.get("/rounds/r1").json()
    assert state["dispatches"] == []


def test_staff_explicitly_busy_at_claim_second(client):
    # Direct collision: the claimed staff member already holds active work
    # covering the claim second -> STAFF_BUSY.
    payload = make_round_payload(
        orders=[
            order("o1", "a1", 0, 40, 10, ["w1"]),
            order("o2", "a2", 0, 40, 5, ["w1", "w2"]),
        ]
    )
    client.post("/rounds", json=payload)
    assert client.post("/rounds/r1/claims", json={"order_id": "o1", "crew_id": "w1"}).status_code == 201
    r = client.post("/rounds/r1/claims", json={"order_id": "o2", "crew_id": "w1"})
    assert r.status_code == 409
    assert r.json()["code"] == "STAFF_BUSY"


def test_claim_rejected_when_remaining_orders_become_infeasible(client):
    # o2 has a tight window that only works if w1 is free from second 10.
    payload = make_round_payload(
        orders=[
            order("o1", "a1", 0, 40, 20, ["w1"]),
            order("o2", "a2", 10, 16, 5, ["w1"]),
        ]
    )
    client.post("/rounds", json=payload)
    r = client.post("/rounds/r1/claims", json={"order_id": "o1", "crew_id": "w1"})
    assert r.status_code == 409
    body = r.json()
    assert body["code"] == "NO_FEASIBLE_SCHEDULE"
    assert body["reasons"]
    # Original dispatch state untouched.
    state = client.get("/rounds/r1").json()
    assert all(o["status"] == "pending" for o in state["orders"])


def test_rejected_claim_leaves_no_trace_at_all(client):
    payload = make_round_payload(
        orders=[
            order("o1", "a1", 0, 40, 20, ["w1"]),
            order("o2", "a2", 10, 16, 5, ["w1"]),
        ]
    )
    client.post("/rounds", json=payload)
    r = client.post("/rounds/r1/claims", json={"order_id": "o1", "crew_id": "w1"})
    assert r.status_code == 409
    # No dispatch, no stored plan, every order still pending.
    state = client.get("/rounds/r1").json()
    assert state["dispatches"] == []
    assert all(o["status"] == "pending" for o in state["orders"])
    assert client.get("/rounds/r1/plan").json() == []
    # A different feasible arrangement afterwards still works: advance to o2's
    # exit second, then claim it.
    client.post("/rounds/r1/clock", json={"clock_sec": 10})
    r2 = client.post("/rounds/r1/claims", json={"order_id": "o2", "crew_id": "w1"})
    assert r2.status_code == 201
    assert r2.json()["claimed"]["start_sec"] == 10


def test_clock_advance_strands_order(client):
    payload = make_round_payload(orders=[order("o1", "a1", 0, 10, 6, ["w1"])])
    client.post("/rounds", json=payload)
    # Jump past the point where the order could finish.
    client.post("/rounds/r1/clock", json={"clock_sec": 8})
    r = client.post("/rounds/r1/claims", json={"order_id": "o1", "crew_id": "w1"})
    assert r.status_code == 409
    assert r.json()["code"] == "CLAIMED_ORDER_WINDOW_MISSED"


def test_clock_cannot_go_backwards(client):
    payload = make_round_payload(orders=[order("o1", "a1", 0, 30, 5, ["w1"])])
    client.post("/rounds", json=payload)
    client.post("/rounds/r1/clock", json={"clock_sec": 20})
    r = client.post("/rounds/r1/clock", json={"clock_sec": 15})
    assert r.status_code == 422
    assert r.json()["code"] == "CLOCK_BACKWARDS"


def test_claim_uses_current_clock_as_start_after_exit(client):
    payload = make_round_payload(orders=[order("o1", "a1", 10, 30, 5, ["w1"])])
    client.post("/rounds", json=payload)
    # Before exit: rejected.
    r = client.post("/rounds/r1/claims", json={"order_id": "o1", "crew_id": "w1"})
    assert r.status_code == 422
    assert r.json()["code"] == "ACTOR_NOT_EXITED"
    # After exit: work starts at the current clock, not at the exit second.
    client.post("/rounds/r1/clock", json={"clock_sec": 12})
    r2 = client.post("/rounds/r1/claims", json={"order_id": "o1", "crew_id": "w1"})
    assert r2.status_code == 201
    assert r2.json()["claimed"]["start_sec"] == 12
    assert r2.json()["claimed"]["end_sec"] == 17


# --------------------------------------------------------------------------
# Completion
# --------------------------------------------------------------------------


def test_early_completion_frees_crew(client):
    payload = make_round_payload(
        orders=[
            order("o1", "a1", 0, 40, 10, ["w1"]),
            order("o2", "a2", 5, 30, 8, ["w1"]),
        ]
    )
    client.post("/rounds", json=payload)
    assert client.post("/rounds/r1/claims", json={"order_id": "o1", "crew_id": "w1"}).status_code == 201
    # Advance to o2's exit second. Without a completion report, o1 still
    # occupies w1 [0,10), so o2 (8s work, deadline 30) cannot fit on time.
    client.post("/rounds/r1/clock", json={"clock_sec": 5})
    r = client.post("/rounds/r1/claims", json={"order_id": "o2", "crew_id": "w1"})
    assert r.status_code == 409
    assert r.json()["code"] in {"STAFF_BUSY", "NO_FEASIBLE_SCHEDULE"}
    # Report early completion at second 4; w1 is then free and o2 fits [5,13).
    r2 = client.post("/rounds/r1/orders/o1/complete", json={"completed_sec": 4})
    assert r2.status_code == 200
    assert r2.json()["early"] is True
    r3 = client.post("/rounds/r1/claims", json={"order_id": "o2", "crew_id": "w1"})
    assert r3.status_code == 201, r3.text
    assert r3.json()["claimed"]["start_sec"] == 5


def test_completion_defaults_to_clock(client):
    payload = make_round_payload(orders=[order("o1", "a1", 0, 40, 10, ["w1"])])
    client.post("/rounds", json=payload)
    client.post("/rounds/r1/claims", json={"order_id": "o1", "crew_id": "w1"})
    client.post("/rounds/r1/clock", json={"clock_sec": 7})
    r = client.post("/rounds/r1/orders/o1/complete", json={})
    assert r.status_code == 200
    assert r.json()["completed_sec"] == 7


def test_completion_validation(client):
    payload = make_round_payload(orders=[order("o1", "a1", 5, 40, 10, ["w1"])])
    client.post("/rounds", json=payload)
    client.post("/rounds/r1/clock", json={"clock_sec": 5})
    client.post("/rounds/r1/claims", json={"order_id": "o1", "crew_id": "w1"})
    # Before start.
    r = client.post("/rounds/r1/orders/o1/complete", json={"completed_sec": 3})
    assert r.status_code == 422
    assert r.json()["code"] == "COMPLETION_BEFORE_START"
    # Later than planned end (original duration is the maximum footprint).
    r = client.post("/rounds/r1/orders/o1/complete", json={"completed_sec": 20})
    assert r.status_code == 422
    assert r.json()["code"] == "COMPLETION_AFTER_PLANNED_END"
    # Unknown order.
    r = client.post("/rounds/r1/orders/nope/complete", json={})
    assert r.status_code == 404
    # Double completion.
    client.post("/rounds/r1/clock", json={"clock_sec": 8})
    assert client.post("/rounds/r1/orders/o1/complete", json={}).status_code == 200
    r = client.post("/rounds/r1/orders/o1/complete", json={})
    assert r.status_code == 409
    assert r.json()["code"] == "ALREADY_COMPLETED"


def test_original_duration_occupies_without_completion(client):
    payload = make_round_payload(
        orders=[
            order("o1", "a1", 0, 40, 10, ["w1"]),
            order("o2", "a2", 0, 12, 5, ["w1"]),
        ]
    )
    client.post("/rounds", json=payload)
    client.post("/rounds/r1/claims", json={"order_id": "o1", "crew_id": "w1"})
    # Clock moves to 15 (past planned end 10) but no completion was posted.
    client.post("/rounds/r1/clock", json={"clock_sec": 15})
    # w1's interval [0,10) is entirely in the past, so it is free now; o2's
    # window ended at 12 though, so claiming it must fail on its own window.
    r = client.post("/rounds/r1/claims", json={"order_id": "o2", "crew_id": "w1"})
    assert r.status_code == 409
    assert r.json()["code"] == "CLAIMED_ORDER_WINDOW_MISSED"


# --------------------------------------------------------------------------
# Feasibility / plan endpoints
# --------------------------------------------------------------------------


def test_feasibility_endpoint(client):
    payload = make_round_payload(
        orders=[
            order("o1", "a1", 0, 30, 8, ["w1", "w2"]),
            order("o2", "a2", 0, 30, 8, ["w1", "w2"]),
        ]
    )
    client.post("/rounds", json=payload)
    r = client.get("/rounds/r1/feasibility")
    assert r.status_code == 200
    body = r.json()
    assert body["feasible"] is True
    assert len(body["plan"]) == 2

    # Make it infeasible: three 8s jobs, one crew only eligible.
    payload2 = make_round_payload(
        round_id="r2",
        crew=[{"id": "w1", "name": "Solo"}],
        orders=[order(f"o{i}", f"a{i}", 0, 20, 8, ["w1"]) for i in range(3)],
    )
    client.post("/rounds", json=payload2)
    r = client.get("/rounds/r2/feasibility")
    assert r.status_code == 200
    body = r.json()
    assert body["feasible"] is False
    assert body["reason_code"] == "NO_FEASIBLE_SCHEDULE"
    assert body["reasons"]


def test_plan_endpoint_stores_last_successful_plan(client):
    payload = make_round_payload(orders=[order("o1", "a1", 0, 30, 5, ["w1"])])
    client.post("/rounds", json=payload)
    assert client.get("/rounds/r1/plan").json() == []
    client.post("/rounds/r1/claims", json={"order_id": "o1", "crew_id": "w1"})
    plan = client.get("/rounds/r1/plan").json()
    assert len(plan) == 1
    assert plan[0]["order_id"] == "o1"
    assert plan[0]["fixed"] is True


def test_full_round_lifecycle(client):
    # 3 crew, 4 orders with staggered windows — all eventually completed.
    payload = make_round_payload(
        orders=[
            order("o1", "a1", 0, 60, 10, ["w1", "w2"]),
            order("o2", "a2", 2, 60, 10, ["w1", "w2"]),
            order("o3", "a3", 4, 60, 10, ["w2", "w3"]),
            order("o4", "a4", 6, 60, 10, ["w3"]),
        ]
    )
    client.post("/rounds", json=payload)
    # Stagger claims so no staff member gets two overlapping intervals and
    # every remaining order stays feasible.
    sequence = [("o1", "w1", 0), ("o2", "w2", 10), ("o3", "w3", 20), ("o4", "w3", 30)]
    for oid, crew, clock in sequence:
        client.post("/rounds/r1/clock", json={"clock_sec": clock})
        r = client.post(f"/rounds/r1/claims", json={"order_id": oid, "crew_id": crew})
        assert r.status_code == 201, (oid, r.text)
        plan = r.json()["plan"]
        # Remaining pending orders always have a proposed slot.
        pending = [o for o in client.get("/rounds/r1").json()["orders"] if o["status"] == "pending"]
        proposed = [p for p in plan if not p["fixed"]]
        assert len(proposed) == len(pending)
    # Complete each order at its planned end second (the clock reaches 60).
    client.post("/rounds/r1/clock", json={"clock_sec": 60})
    planned_ends = {d["order_id"]: d["end_sec"] for d in client.get("/rounds/r1").json()["dispatches"]}
    for oid in ["o1", "o2", "o3", "o4"]:
        r = client.post(
            f"/rounds/r1/orders/{oid}/complete",
            json={"completed_sec": planned_ends[oid]},
        )
        assert r.status_code == 200, (oid, r.text)
    state = client.get("/rounds/r1").json()
    assert all(o["status"] == "completed" for o in state["orders"])
    assert all(d["status"] == "completed" for d in state["dispatches"])
