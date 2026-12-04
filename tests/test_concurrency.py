"""Concurrency tests: parallel claims and interleaved clock/completion posts."""
from __future__ import annotations

import threading

from tests.conftest import make_round_payload, order


def test_parallel_claims_same_order_only_one_wins(client):
    payload = make_round_payload(
        orders=[order("o1", "a1", 0, 60, 10, ["w1", "w2", "w3"])]
    )
    assert client.post("/rounds", json=payload).status_code == 201

    results: list = []
    barrier = threading.Barrier(5)

    def claim(crew_id: str):
        barrier.wait()
        r = client.post("/rounds/r1/claims", json={"order_id": "o1", "crew_id": crew_id})
        body = r.json() if r.status_code != 201 else {}
        results.append((crew_id, r.status_code, body.get("code")))

    threads = [threading.Thread(target=claim, args=(f"w{i}",)) for i in (1, 2, 3)]
    # Extra contenders retrying the same order after it is taken.
    threads += [threading.Thread(target=claim, args=("w1",)), threading.Thread(target=claim, args=("w2",))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    successes = [r for r in results if r[1] == 201]
    conflicts = [r for r in results if r[1] == 409]
    assert len(successes) == 1
    assert len(conflicts) == 4
    # Depending on interleaving, a loser either finds the order already taken
    # or hits a staffing/feasibility conflict; all are 409 business rejections.
    valid_codes = {
        "ORDER_TAKEN",
        "STAFF_BUSY",
        "CLAIMED_ORDER_BLOCKED",
        "NO_FEASIBLE_SCHEDULE",
        "CLAIMED_ORDER_WINDOW_MISSED",
    }
    assert all(code in valid_codes for _, _, code in conflicts)

    # Exactly one dispatch row exists: each order dispatched at most once.
    state = client.get("/rounds/r1").json()
    assert len(state["dispatches"]) == 1
    assert state["orders"][0]["status"] == "dispatched"


def test_parallel_claims_distinct_orders_on_one_crew_one_wins(client):
    # Both orders are released at second 0 and share one crew member: whoever
    # commits first occupies [0,10); the other cannot start at the same instant,
    # so exactly one claim succeeds and the other is rejected with state intact.
    payload = make_round_payload(
        crew=[{"id": "w1", "name": "Solo"}],
        orders=[
            order("o1", "a1", 0, 60, 10, ["w1"]),
            order("o2", "a2", 0, 60, 10, ["w1"]),
        ],
    )
    client.post("/rounds", json=payload)

    outcomes: list = []
    barrier = threading.Barrier(2)

    def claim(oid):
        barrier.wait()
        r = client.post("/rounds/r1/claims", json={"order_id": oid, "crew_id": "w1"})
        outcomes.append((oid, r.status_code, r.json().get("code")))

    t1 = threading.Thread(target=claim, args=("o1",))
    t2 = threading.Thread(target=claim, args=("o2",))
    t1.start(); t2.start(); t1.join(); t2.join()

    statuses = sorted(code for _, code, _ in outcomes)
    assert statuses == [201, 409]
    loser = next(o for o in outcomes if o[1] == 409)
    assert loser[2] in {"STAFF_BUSY", "NO_FEASIBLE_SCHEDULE"}
    dispatches = client.get("/rounds/r1").json()["dispatches"]
    assert len(dispatches) == 1

    # After the clock advances past the first job's end, the loser can claim.
    client.post("/rounds/r1/clock", json={"clock_sec": 10})
    retry = client.post(
        "/rounds/r1/claims",
        json={"order_id": loser[0], "crew_id": "w1"},
    )
    assert retry.status_code == 201
    assert retry.json()["claimed"]["start_sec"] == 10


def test_clock_posted_during_claim_is_observed(client):
    # The claim and the clock jump race. Both interleavings are legal and must
    # produce a self-consistent result:
    #   * clock commits first  -> claim rejected (window missed), no dispatch;
    #   * claim commits first  -> dispatch exists, and the later clock jump
    #     cannot invalidate the already-committed work.
    payload = make_round_payload(orders=[order("o1", "a1", 0, 10, 5, ["w1"])])
    client.post("/rounds", json=payload)

    outcome = {}

    def claim():
        r = client.post("/rounds/r1/claims", json={"order_id": "o1", "crew_id": "w1"})
        outcome["status"] = r.status_code
        outcome["body"] = r.json()

    t = threading.Thread(target=claim)
    t.start()
    clock_r = client.post("/rounds/r1/clock", json={"clock_sec": 9})
    assert clock_r.status_code == 200
    t.join()

    state = client.get("/rounds/r1").json()
    if outcome["status"] == 409:
        # Clock won the race: the 5s job ending at 14 misses the 10s deadline.
        assert outcome["body"]["code"] == "CLAIMED_ORDER_WINDOW_MISSED"
        assert state["dispatches"] == []
    else:
        # Claim won the race at clock 0: [0,5) is valid for the [0,10] window.
        assert outcome["status"] == 201, outcome
        assert len(state["dispatches"]) == 1
        d = state["dispatches"][0]
        assert (d["start_sec"], d["end_sec"]) == (0, 5)
    assert state["clock_sec"] == 9


def test_completion_posted_during_claim_makes_claim_possible(client):
    payload = make_round_payload(
        orders=[
            order("o1", "a1", 0, 40, 10, ["w1"]),
            order("o2", "a2", 0, 20, 6, ["w1"]),
        ]
    )
    client.post("/rounds", json=payload)
    # o1 occupies w1 [0,10); o2 needs 6s before 20 -> only fits if o1 ends early.
    assert client.post("/rounds/r1/claims", json={"order_id": "o1", "crew_id": "w1"}).status_code == 201

    outcome = {}

    def claim_o2():
        r = client.post("/rounds/r1/claims", json={"order_id": "o2", "crew_id": "w1"})
        outcome["status"] = r.status_code
        outcome["body"] = r.json()

    t = threading.Thread(target=claim_o2)
    t.start()
    # Early completion frees w1 at second 4; o2 then fits [4,10).
    assert client.post("/rounds/r1/clock", json={"clock_sec": 4}).status_code == 200
    r = client.post("/rounds/r1/orders/o1/complete", json={"completed_sec": 4})
    assert r.status_code == 200
    t.join()

    # Depending on interleaving the claim may win before or after the
    # completion is committed; both outcomes are valid and must be consistent.
    if outcome["status"] == 201:
        assert outcome["body"]["claimed"]["start_sec"] >= 4
        assert outcome["body"]["claimed"]["end_sec"] <= 20
    else:
        assert outcome["body"]["code"] in {"STAFF_BUSY", "NO_FEASIBLE_SCHEDULE"}
        # Retrying after the completion is durable must now succeed.
        retry = client.post("/rounds/r1/claims", json={"order_id": "o2", "crew_id": "w1"})
        assert retry.status_code == 201
        assert retry.json()["claimed"]["end_sec"] <= 20


def test_many_parallel_claims_never_double_book_crew(client):
    # 12 orders, 3 crew, all released at second 0. Parallel claims at the same
    # instant: at most 3 can win (one per staff member), every rejected claim
    # leaves the database untouched, and the accepted dispatches never overlap
    # on a staff member.
    orders = [order(f"o{i:02d}", f"a{i}", 0, 200, 8, ["w1", "w2", "w3"]) for i in range(12)]
    client.post("/rounds", json=make_round_payload(orders=orders))

    results: list[int] = []
    barrier = threading.Barrier(12)
    lock = threading.Lock()

    def claim(i):
        crew = f"w{(i % 3) + 1}"
        barrier.wait()
        r = client.post("/rounds/r1/claims", json={"order_id": f"o{i:02d}", "crew_id": crew})
        with lock:
            results.append(r.status_code)

    threads = [threading.Thread(target=claim, args=(i,)) for i in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    successes = [code for code in results if code == 201]
    rejected = [code for code in results if code == 409]
    assert len(successes) + len(rejected) == 12
    assert len(successes) <= 3  # one active order per staff member

    state = client.get("/rounds/r1").json()
    assert len(state["dispatches"]) == len(successes)
    per_crew: dict[str, list] = {"w1": [], "w2": [], "w3": []}
    for d in state["dispatches"]:
        per_crew[d["crew_id"]].append((d["start_sec"], d["end_sec"]))
    for ivs in per_crew.values():
        ivs.sort()
        for (s1, e1), (s2, e2) in zip(ivs, ivs[1:]):
            assert e1 <= s2
    # Every successful claim still guarantees a feasible slot for all
    # remaining pending orders.
    feas = client.get("/rounds/r1/feasibility").json()
    assert feas["feasible"] is True


def test_sequential_claims_drain_all_twelve_orders(client):
    # With the clock advancing between rounds, all 12 orders can be claimed
    # one after another while every claim keeps the rest feasible.
    orders = [
        order(f"o{i:02d}", f"a{i}", i * 10, 400, 8, ["w1", "w2", "w3"])
        for i in range(12)
    ]
    client.post("/rounds", json=make_round_payload(orders=orders))
    for i in range(12):
        oid = f"o{i:02d}"
        client.post("/rounds/r1/clock", json={"clock_sec": i * 10})
        crew = f"w{(i % 3) + 1}"
        r = client.post("/rounds/r1/claims", json={"order_id": oid, "crew_id": crew})
        assert r.status_code == 201, (oid, r.text)
        proposed = [p for p in r.json()["plan"] if not p["fixed"]]
        assert len(proposed) == 12 - i - 1
    state = client.get("/rounds/r1").json()
    assert len(state["dispatches"]) == 12
    assert all(o["status"] == "dispatched" for o in state["orders"])
