"""End-to-end tests for the costume handover (戏服交接) API.

Covers every rule in the task brief:

* tag registration with initial custodian scoped to the round's crew;
* multi-tag order creation by the current custodian;
* batch scan receive with all-or-nothing atomicity and the three conflict
  classes (tag outside the order / already signed / custodian changed after
  order creation);
* stale order stays dead even after the garment returns to its original keeper
  (custody version snapshot);
* cancellation removes only unsigned items; signed items keep moving;
* reserve mode (hold for one person) vs coexist orders (first signer wins);
* concurrent first-signer-wins serialization;
* persistence across database reopen (restart);
* /docs and OpenAPI exposure plus route aliases.
"""
from __future__ import annotations

import threading

from app import costume_service as cs
from app import database, services
from app.schemas import (
    BatchReceiveIn,
    CostumeTagBatchIn,
    CostumeTagIn,
    CrewIn,
    HandoverCreateIn,
    OrderIn,
    RoundIn,
)
from tests.conftest import make_round_payload, order

ROUND = "show-robe"
CREW = [
    {"id": "w1", "name": "林姐"},
    {"id": "w2", "name": "小周"},
    {"id": "w3", "name": "小陈"},
]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def setup_round(client, round_id: str = ROUND, crew=None) -> None:
    payload = make_round_payload(
        round_id=round_id,
        crew=crew or CREW,
        # The dispatch API still requires >=1 quick-change order; one trivial
        # feasible order keeps the session valid.
        orders=[order("q1", "actor-a", 0, 1000, 2, ["w1"])],
    )
    r = client.post("/rounds", json=payload)
    assert r.status_code == 201, r.text


def register_tag(client, tag_id: str, keeper: str = "w1", name: str = "披肩",
                 round_id: str = ROUND) -> dict:
    r = client.post(
        f"/rounds/{round_id}/costume-tags",
        json={"tags": [{"tag_id": tag_id, "name": name, "initial_keeper_id": keeper}]},
    )
    assert r.status_code == 201, r.text
    return r.json()["tags"][0]


def create_order(client, oid: str, sender: str, receiver: str, tags: list[str],
                 reserve: bool = False, round_id: str = ROUND, **extra) -> object:
    body = {"id": oid, "sender_id": sender, "receiver_id": receiver,
            "tag_ids": tags, "reserve": reserve}
    body.update(extra)
    return client.post(f"/rounds/{round_id}/handovers", json=body)


def receive(client, oid: str, receiver: str, tags: list[str],
            round_id: str = ROUND) -> object:
    return client.post(
        f"/rounds/{round_id}/handovers/{oid}/receive",
        json={"receiver_id": receiver, "tags": tags},
    )


def get_tag(client, tag_id: str, round_id: str = ROUND) -> dict:
    r = client.get(f"/rounds/{round_id}/costume-tags/{tag_id}")
    assert r.status_code == 200, r.text
    return r.json()


def conflict_codes(body: dict) -> dict[str, str]:
    return {c["tag_id"]: c["code"] for c in body.get("conflicts", [])}


# ---------------------------------------------------------------------------
# Registration & tag query
# ---------------------------------------------------------------------------


def test_docs_and_openapi_expose_costume_api(client):
    docs = client.get("/docs")
    assert docs.status_code == 200
    assert "text/html" in docs.headers["content-type"]
    spec = client.get("/openapi.json").json()
    for path in (
        "/rounds/{round_id}/costume-tags",
        "/rounds/{round_id}/costume-tags/{tag_id}",
        "/rounds/{round_id}/handovers",
        "/rounds/{round_id}/handovers/{order_id}/receive",
        "/rounds/{round_id}/handovers/{order_id}/cancel",
    ):
        assert path in spec["paths"], path


def test_register_tag_and_query_initial_keeper(client):
    setup_round(client)
    tag = register_tag(client, "SHAWL-01", keeper="w1", name="两侧台轮共用披肩")
    assert tag["tag_id"] == "SHAWL-01"
    assert tag["current_keeper_id"] == "w1"
    assert tag["current_keeper_name"] == "林姐"
    assert tag["initial_keeper_id"] == "w1"
    assert tag["custody_version"] == 0
    assert tag["signable_orders"] == []
    assert tag["orders"] == []

    listed = client.get(f"/rounds/{ROUND}/costume-tags").json()
    assert [t["tag_id"] for t in listed["tags"]] == ["SHAWL-01"]
    by_keeper = client.get(f"/rounds/{ROUND}/costume-tags", params={"keeper_id": "w1"})
    assert by_keeper.status_code == 200 and len(by_keeper.json()["tags"]) == 1
    none_for_w2 = client.get(
        f"/rounds/{ROUND}/costume-tags", params={"keeper_id": "w2"}
    ).json()
    assert none_for_w2["tags"] == []


def test_register_batch_and_unknown_keeper_rejected(client):
    setup_round(client)
    r = client.post(
        f"/rounds/{ROUND}/costume-tags",
        json={"tags": [
            {"tag_id": "T1", "initial_keeper_id": "w1"},
            {"tag_id": "T2", "initial_keeper_id": "w2"},
        ]},
    )
    assert r.status_code == 201
    assert {t["tag_id"] for t in r.json()["tags"]} == {"T1", "T2"}

    bad = client.post(
        f"/rounds/{ROUND}/costume-tags",
        json={"tags": [{"tag_id": "T3", "initial_keeper_id": "w9"}]},
    )
    assert bad.status_code == 422
    assert bad.json()["code"] == "CREW_NOT_FOUND"


def test_duplicate_tag_registration_conflicts(client):
    setup_round(client)
    register_tag(client, "SHAWL-01")
    r = client.post(
        f"/rounds/{ROUND}/costume-tags",
        json={"tags": [{"tag_id": "SHAWL-01", "initial_keeper_id": "w2"}]},
    )
    assert r.status_code == 409
    body = r.json()
    assert body["code"] == "TAG_EXISTS"
    assert body["conflicts"][0]["current_keeper_id"] == "w1"


def test_duplicate_tag_id_inside_batch_is_422(client):
    setup_round(client)
    r = client.post(
        f"/rounds/{ROUND}/costume-tags",
        json={"tags": [
            {"tag_id": "DUP", "initial_keeper_id": "w1"},
            {"tag_id": "DUP", "initial_keeper_id": "w2"},
        ]},
    )
    assert r.status_code == 422


def test_tag_not_found_is_404(client):
    setup_round(client)
    r = client.get(f"/rounds/{ROUND}/costume-tags/GHOST")
    assert r.status_code == 404
    assert r.json()["code"] == "TAG_NOT_FOUND"


# ---------------------------------------------------------------------------
# Order creation rules
# ---------------------------------------------------------------------------


def test_create_multi_item_order_and_detail(client):
    setup_round(client)
    register_tag(client, "S1")
    register_tag(client, "S2", keeper="w1", name="披风")
    r = create_order(client, "HO-1", "w1", "w2", ["S1", "S2"], note="前场交接")
    assert r.status_code == 201, r.text
    o = r.json()
    assert o["status"] == "open"
    assert o["reserve"] is False
    assert o["sender_name"] == "林姐" and o["receiver_name"] == "小周"
    assert o["pending_count"] == 2 and o["signed_count"] == 0
    assert [i["tag_id"] for i in o["items"]] == ["S1", "S2"]
    assert all(i["signable"] for i in o["items"])

    # The tag query now reports the order as still signable.
    tag = get_tag(client, "S1")
    assert [o["order_id"] for o in tag["signable_orders"]] == ["HO-1"]


def test_create_order_by_non_keeper_rejected(client):
    setup_round(client)
    register_tag(client, "S1", keeper="w1")
    r = create_order(client, "HO-1", "w2", "w3", ["S1"])
    assert r.status_code == 409
    body = r.json()
    assert body["code"] == "NOT_CURRENT_KEEPER"
    assert body["conflicts"][0]["current_keeper_id"] == "w1"
    # No order was persisted.
    assert client.get(f"/rounds/{ROUND}/handovers/HO-1").status_code == 404


def test_self_handover_rejected(client):
    setup_round(client)
    register_tag(client, "S1")
    r = create_order(client, "HO-1", "w1", "w1", ["S1"])
    assert r.status_code == 422
    assert r.json()["code"] == "SELF_HANDOVER"


def test_create_order_unknown_tag_and_unknown_crew(client):
    setup_round(client)
    r = create_order(client, "HO-1", "w1", "w2", ["GHOST"])
    assert r.status_code == 422
    assert r.json()["code"] == "TAG_NOT_REGISTERED"

    register_tag(client, "S1")
    r2 = create_order(client, "HO-2", "w1", "w9", ["S1"])
    assert r2.status_code == 422
    assert r2.json()["code"] == "CREW_NOT_FOUND"


def test_duplicate_order_id_rejected(client):
    setup_round(client)
    register_tag(client, "S1")
    assert create_order(client, "HO-1", "w1", "w2", ["S1"]).status_code == 201
    r = create_order(client, "HO-1", "w1", "w3", ["S1"])
    assert r.status_code == 409
    assert r.json()["code"] == "HANDOVER_EXISTS"


# ---------------------------------------------------------------------------
# The headline scenario from the brief: two coexist orders, first signs,
# the second meets its conflict at SIGNING (not at creation).
# ---------------------------------------------------------------------------


def test_two_coexist_orders_same_tag_second_conflicts_at_signing(client):
    setup_round(client)
    register_tag(client, "SHAWL", keeper="w1", name="两侧台轮同一件披肩")

    # Step 1: open two orders containing the same tag. Both must be accepted:
    # coexistence is the default ("让两张单并存").
    a = create_order(client, "HO-A", "w1", "w2", ["SHAWL"])
    b = create_order(client, "HO-B", "w1", "w3", ["SHAWL"])
    assert a.status_code == 201, a.text
    assert b.status_code == 201, b.text

    tag = get_tag(client, "SHAWL")
    assert tag["current_keeper_id"] == "w1"
    assert tag["custody_version"] == 0
    assert {o["order_id"] for o in tag["signable_orders"]} == {"HO-A", "HO-B"}

    # Step 2: the first receiver signs first -> custody moves w1 -> w2.
    ok = receive(client, "HO-A", "w2", ["SHAWL"])
    assert ok.status_code == 201, ok.text
    body = ok.json()
    assert body["transfers"] == [{
        "tag_id": "SHAWL", "from_keeper_id": "w1",
        "to_keeper_id": "w2", "custody_version": 1,
    }]
    assert body["order_status"] == "closed"

    # Tag lookup now shows w2 and NO still-signable orders.
    tag2 = get_tag(client, "SHAWL")
    assert tag2["current_keeper_id"] == "w2"
    assert tag2["current_keeper_name"] == "小周"
    assert tag2["custody_version"] == 1
    assert tag2["signable_orders"] == []
    refs = {r["order_id"]: r for r in tag2["orders"]}
    assert refs["HO-A"]["item_status"] == "signed"
    assert refs["HO-B"]["signable"] is False
    assert refs["HO-B"]["conflict_code"] == "CUSTODIAN_CHANGED_AFTER_ORDER"

    # Step 3: the second receiver signs -> conflict is raised at SIGNING.
    bad = receive(client, "HO-B", "w3", ["SHAWL"])
    assert bad.status_code == 409
    err = bad.json()
    assert err["code"] == "BATCH_CONFLICT"
    codes = conflict_codes(err)
    assert codes == {"SHAWL": "CUSTODIAN_CHANGED_AFTER_ORDER"}
    c = err["conflicts"][0]
    assert c["current_keeper_id"] == "w2"
    assert c["order_sender_id"] == "w1"
    assert c["base_custody_version"] == 0
    assert c["current_custody_version"] == 1
    assert err["reasons"]

    # The failed batch changed nothing: HO-B still pending, tag still w2/v1.
    ho_b = client.get(f"/rounds/{ROUND}/handovers/HO-B").json()
    assert ho_b["status"] == "open"
    assert ho_b["items"][0]["status"] == "pending"
    assert ho_b["items"][0]["signable"] is False
    tag3 = get_tag(client, "SHAWL")
    assert (tag3["current_keeper_id"], tag3["custody_version"]) == ("w2", 1)


def test_return_to_original_keeper_old_order_still_cannot_sign(client):
    """A->B->A round trip must not revive the old order: version snapshot."""
    setup_round(client)
    register_tag(client, "SHAWL", keeper="w1")
    assert create_order(client, "HO-1", "w1", "w2", ["SHAWL"]).status_code == 201
    assert create_order(client, "HO-2", "w1", "w3", ["SHAWL"]).status_code == 201

    # w2 receives via HO-1 ...
    assert receive(client, "HO-1", "w2", ["SHAWL"]).status_code == 201
    # ... and hands it back to the original custodian w1 via a new order.
    ret = create_order(client, "HO-RET", "w2", "w1", ["SHAWL"])
    assert ret.status_code == 201, ret.text
    assert receive(client, "HO-RET", "w1", ["SHAWL"]).status_code == 201

    tag = get_tag(client, "SHAWL")
    assert tag["current_keeper_id"] == "w1"  # back to the original keeper
    assert tag["custody_version"] == 2        # but the version moved twice
    assert tag["signable_orders"] == []

    # The old HO-2 (snapshot version 0) is still dead even though the keeper
    # id is again w1 — exactly "衣服转回原保管人手里，旧单也不能再签".
    bad = receive(client, "HO-2", "w3", ["SHAWL"])
    assert bad.status_code == 409
    c = bad.json()["conflicts"][0]
    assert c["code"] == "CUSTODIAN_CHANGED_AFTER_ORDER"
    assert c["current_keeper_id"] == "w1"
    assert c["base_custody_version"] == 0
    assert c["current_custody_version"] == 2

    hist = client.get(f"/rounds/{ROUND}/costume-tags/SHAWL/custody-history").json()
    assert [e["custody_version"] for e in hist["events"]] == [1, 2]
    assert [(e["from_keeper_id"], e["to_keeper_id"]) for e in hist["events"]] == [
        ("w1", "w2"), ("w2", "w1"),
    ]


# ---------------------------------------------------------------------------
# Batch semantics: partial batches, atomic mixed conflicts, conflict classes
# ---------------------------------------------------------------------------


def test_partial_batches_transfer_only_scanned_tags(client):
    setup_round(client)
    for t in ("A", "B", "C"):
        register_tag(client, t)
    assert create_order(client, "HO", "w1", "w2", ["A", "B", "C"]).status_code == 201

    r1 = receive(client, "HO", "w2", ["A", "B"])
    assert r1.status_code == 201, r1.text
    b1 = r1.json()
    assert b1["signed_count"] == 2
    assert [t["tag_id"] for t in b1["transfers"]] == ["A", "B"]
    assert b1["order_status"] == "open"
    assert get_tag(client, "A")["current_keeper_id"] == "w2"
    assert get_tag(client, "B")["current_keeper_id"] == "w2"
    c_tag = get_tag(client, "C")
    assert c_tag["current_keeper_id"] == "w1"
    assert [o["order_id"] for o in c_tag["signable_orders"]] == ["HO"]

    r2 = receive(client, "HO", "w2", ["C"])
    assert r2.status_code == 201
    assert r2.json()["order_status"] == "closed"
    ho = client.get(f"/rounds/{ROUND}/handovers/HO").json()
    assert ho["signed_count"] == 3 and ho["pending_count"] == 0


def test_mixed_batch_with_conflicting_items_is_fully_rejected(client):
    """The requested delivery check: a good tag mixed with conflict tags."""
    setup_round(client)
    register_tag(client, "GOOD")
    register_tag(client, "OLD")
    register_tag(client, "OUTSIDE")  # registered in the session but not on HO-MIX

    assert create_order(client, "HO-MIX", "w1", "w2", ["GOOD", "OLD"]).status_code == 201
    # OLD is already signed in an earlier batch of the same order.
    assert receive(client, "HO-MIX", "w2", ["OLD"]).status_code == 201

    # Mixed batch: GOOD is valid; OLD is already signed; OUTSIDE is not on order.
    r = receive(client, "HO-MIX", "w2", ["GOOD", "OLD", "OUTSIDE"])
    assert r.status_code == 409
    err = r.json()
    assert err["code"] == "BATCH_CONFLICT"
    codes = conflict_codes(err)
    assert codes == {
        "OLD": "TAG_ALREADY_SIGNED",
        "OUTSIDE": "TAG_NOT_IN_ORDER",
    }
    # Every conflict is pointed out with a human-readable reason.
    assert all("message" in c and c["message"] for c in err["conflicts"])

    # Atomicity: the valid GOOD tag was NOT transferred and its item stays pending.
    good = get_tag(client, "GOOD")
    assert (good["current_keeper_id"], good["custody_version"]) == ("w1", 0)
    ho = client.get(f"/rounds/{ROUND}/handovers/HO-MIX").json()
    good_item = next(i for i in ho["items"] if i["tag_id"] == "GOOD")
    assert good_item["status"] == "pending" and good_item["signable"] is True
    old_item = next(i for i in ho["items"] if i["tag_id"] == "OLD")
    assert old_item["status"] == "signed"

    # A clean batch containing only the good tag now succeeds.
    ok = receive(client, "HO-MIX", "w2", ["GOOD"])
    assert ok.status_code == 201, ok.text
    assert get_tag(client, "GOOD")["current_keeper_id"] == "w2"


def test_scan_unregistered_tag_reports_tag_not_registered(client):
    setup_round(client)
    register_tag(client, "S1")
    create_order(client, "HO", "w1", "w2", ["S1"])
    r = receive(client, "HO", "w2", ["NO-SUCH-TAG"])
    assert r.status_code == 409
    assert conflict_codes(r.json()) == {"NO-SUCH-TAG": "TAG_NOT_REGISTERED"}


def test_rescan_already_signed_tag_in_own_batch_rejected(client):
    setup_round(client)
    register_tag(client, "S1")
    create_order(client, "HO", "w1", "w2", ["S1"])
    assert receive(client, "HO", "w2", ["S1"]).status_code == 201
    r = receive(client, "HO", "w2", ["S1"])
    assert r.status_code == 409
    assert r.json()["conflicts"][0]["code"] == "TAG_ALREADY_SIGNED"


def test_receiver_mismatch_rejected_without_writes(client):
    setup_round(client)
    register_tag(client, "S1")
    create_order(client, "HO", "w1", "w2", ["S1"])
    r = receive(client, "HO", "w3", ["S1"])
    assert r.status_code == 422
    assert r.json()["code"] == "RECEIVER_MISMATCH"
    assert get_tag(client, "S1")["current_keeper_id"] == "w1"


def test_unknown_order_receive_404(client):
    setup_round(client)
    r = receive(client, "NOPE", "w1", ["S1"])
    assert r.status_code == 404
    assert r.json()["code"] == "HANDOVER_NOT_FOUND"


# ---------------------------------------------------------------------------
# Cancellation
# ---------------------------------------------------------------------------


def test_cancel_sweeps_only_unsigned_and_signed_keeps_moving(client):
    setup_round(client)
    register_tag(client, "X")
    register_tag(client, "Y")
    assert create_order(client, "HO", "w1", "w2", ["X", "Y"]).status_code == 201
    # Sign X only; Y remains unsigned.
    assert receive(client, "HO", "w2", ["X"]).status_code == 201

    r = client.post(f"/rounds/{ROUND}/handovers/HO/cancel", json={"reason": "场次调整"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "closed"
    assert body["cancelled_tags"] == ["Y"]
    assert body["signed_tags"] == ["X"]

    ho = client.get(f"/rounds/{ROUND}/handovers/HO").json()
    by_tag = {i["tag_id"]: i for i in ho["items"]}
    assert by_tag["X"]["status"] == "signed"
    assert by_tag["Y"]["status"] == "cancelled"

    # Cancelled item cannot be signed; signed item cannot be re-signed on HO.
    assert receive(client, "HO", "w2", ["Y"]).json()["conflicts"][0]["code"] == "ITEM_CANCELLED"
    again = receive(client, "HO", "w2", ["X"])
    assert again.json()["conflicts"][0]["code"] == "TAG_ALREADY_SIGNED"

    # The signed X is now held by w2, who can open a fresh order and hand it on.
    relay = create_order(client, "HO-RELAY", "w2", "w3", ["X"])
    assert relay.status_code == 201, relay.text
    assert receive(client, "HO-RELAY", "w3", ["X"]).status_code == 201
    assert get_tag(client, "X")["current_keeper_id"] == "w3"

    # Cancelling an already-closed order has no unsigned items left.
    r2 = client.post(f"/rounds/{ROUND}/handovers/HO/cancel", json={})
    assert r2.status_code == 409
    assert r2.json()["code"] == "ORDER_NOT_OPEN"

    # Cancellation does not lock the tag itself: Y is still held by w1 and a
    # brand-new order for Y can be opened.
    assert get_tag(client, "Y")["current_keeper_id"] == "w1"
    assert create_order(client, "HO-Y", "w1", "w3", ["Y"]).status_code == 201


def test_cancel_fully_pending_order_blocks_future_signing(client):
    setup_round(client)
    register_tag(client, "Z")
    create_order(client, "HO", "w1", "w2", ["Z"])
    r = client.post(f"/rounds/{ROUND}/handovers/HO/cancel", json={})
    assert r.status_code == 200
    assert r.json()["cancelled_tags"] == ["Z"]
    bad = receive(client, "HO", "w2", ["Z"])
    assert bad.status_code == 409
    assert conflict_codes(bad.json()) == {"Z": "ITEM_CANCELLED"}


def test_cancel_without_body_works(client):
    setup_round(client)
    register_tag(client, "Z")
    create_order(client, "HO", "w1", "w2", ["Z"])
    # A scanner/device may POST cancel with no JSON body at all.
    r = client.post(f"/rounds/{ROUND}/handovers/HO/cancel")
    assert r.status_code == 200, r.text
    assert r.json()["cancelled_tags"] == ["Z"]


def test_cancel_operator_mismatch_rejected(client):
    setup_round(client)
    register_tag(client, "Z")
    create_order(client, "HO", "w1", "w2", ["Z"])
    r = client.post(
        f"/rounds/{ROUND}/handovers/HO/cancel", json={"operator_id": "w3"}
    )
    assert r.status_code == 422
    assert r.json()["code"] == "CANCEL_OPERATOR_MISMATCH"


# ---------------------------------------------------------------------------
# Reserve mode ("开单就给一人留衣")
# ---------------------------------------------------------------------------


def test_reserve_order_blocks_competing_creation_until_signed(client):
    setup_round(client)
    register_tag(client, "R1")
    r1 = create_order(client, "HO-RES", "w1", "w2", ["R1"], reserve=True)
    assert r1.status_code == 201, r1.text
    assert r1.json()["reserve"] is True

    # A normal coexist order cannot be created while the reservation is active.
    r2 = create_order(client, "HO-TRY", "w1", "w3", ["R1"])
    assert r2.status_code == 409
    assert r2.json()["code"] == "TAG_RESERVED"
    assert r2.json()["conflicts"][0]["order_id"] == "HO-RES"

    # Another reserve order is blocked too: the tag is already hard-reserved.
    r3 = create_order(client, "HO-RES2", "w1", "w3", ["R1"], reserve=True)
    assert r3.status_code == 409
    assert r3.json()["code"] == "TAG_RESERVED"

    # Signing the reserved order transfers the tag and releases the hold.
    assert receive(client, "HO-RES", "w2", ["R1"]).status_code == 201
    assert get_tag(client, "R1")["current_keeper_id"] == "w2"
    retry = create_order(client, "HO-NEW", "w2", "w3", ["R1"])
    assert retry.status_code == 201, retry.text


def test_reserve_over_existing_coexist_order_needs_cancel(client):
    setup_round(client)
    register_tag(client, "R2")
    assert create_order(client, "HO-CO", "w1", "w2", ["R2"]).status_code == 201
    # Reserving over a live coexist listing is refused until it is cancelled.
    r = create_order(client, "HO-RES", "w1", "w3", ["R2"], reserve=True)
    assert r.status_code == 409
    assert r.json()["code"] == "TAG_OPEN_ORDER_EXISTS"
    assert client.post(f"/rounds/{ROUND}/handovers/HO-CO/cancel", json={}).status_code == 200
    r2 = create_order(client, "HO-RES", "w1", "w3", ["R2"], reserve=True)
    assert r2.status_code == 201, r2.text


# ---------------------------------------------------------------------------
# Concurrency: first signer wins under parallel scans
# ---------------------------------------------------------------------------


def test_parallel_coexist_orders_only_first_signer_wins(client):
    setup_round(client)
    register_tag(client, "RACE")
    assert create_order(client, "HA", "w1", "w2", ["RACE"]).status_code == 201
    assert create_order(client, "HB", "w1", "w3", ["RACE"]).status_code == 201

    outcomes: list[tuple[int, str | None]] = []
    barrier = threading.Barrier(2)

    def scan(oid: str, receiver: str):
        barrier.wait()
        r = receive(client, oid, receiver, ["RACE"])
        code = r.json().get("code") if r.status_code != 201 else None
        outcomes.append((r.status_code, code))

    t1 = threading.Thread(target=scan, args=("HA", "w2"))
    t2 = threading.Thread(target=scan, args=("HB", "w3"))
    t1.start(); t2.start(); t1.join(); t2.join()

    statuses = sorted(s for s, _ in outcomes)
    assert statuses == [201, 409], outcomes
    loser = next(code for s, code in outcomes if s == 409)
    assert loser == "BATCH_CONFLICT"

    tag = get_tag(client, "RACE")
    assert tag["custody_version"] == 1
    assert tag["current_keeper_id"] in {"w2", "w3"}
    hist = client.get(f"/rounds/{ROUND}/costume-tags/RACE/custody-history").json()
    assert len(hist["events"]) == 1  # exactly one custody transfer


def test_parallel_identical_batch_same_order_one_wins(client):
    setup_round(client)
    register_tag(client, "DUP-RACE")
    create_order(client, "HO", "w1", "w2", ["DUP-RACE"])

    outcomes: list[int] = []
    barrier = threading.Barrier(2)

    def scan():
        barrier.wait()
        outcomes.append(receive(client, "HO", "w2", ["DUP-RACE"]).status_code)

    threads = [threading.Thread(target=scan) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(outcomes) == [201, 409]
    tag = get_tag(client, "DUP-RACE")
    assert (tag["current_keeper_id"], tag["custody_version"]) == ("w2", 1)


# ---------------------------------------------------------------------------
# Listing / aliases / restart persistence
# ---------------------------------------------------------------------------


def test_list_handovers_filters_and_scan_alias(client):
    setup_round(client)
    register_tag(client, "S1")
    register_tag(client, "S2")
    create_order(client, "HO-1", "w1", "w2", ["S1"])
    create_order(client, "HO-2", "w1", "w3", ["S2"])

    r = client.get(f"/rounds/{ROUND}/handovers", params={"receiver_id": "w3"})
    assert r.status_code == 200
    assert [o["id"] for o in r.json()["orders"]] == ["HO-2"]

    r2 = client.get(f"/rounds/{ROUND}/handovers", params={"tag_id": "S1"})
    assert [o["id"] for o in r2.json()["orders"]] == ["HO-1"]

    r3 = client.get(f"/rounds/{ROUND}/handovers", params={"status": "open"})
    assert len(r3.json()["orders"]) == 2
    r4 = client.get(f"/rounds/{ROUND}/handovers", params={"status": "closed"})
    assert r4.json()["orders"] == []
    bad = client.get(f"/rounds/{ROUND}/handovers", params={"status": "nope"})
    assert bad.status_code == 422

    # Alias routes work: /costumes registration and /scan signing.
    reg = client.post(
        f"/rounds/{ROUND}/costumes",
        json={"tags": [{"tag_id": "ALIAS", "initial_keeper_id": "w1"}]},
    )
    assert reg.status_code == 201
    create_order(client, "HO-A", "w1", "w2", ["ALIAS"])
    scan = client.post(
        f"/rounds/{ROUND}/handovers/HO-A/scan",
        json={"receiver_id": "w2", "tags": ["ALIAS"]},
    )
    assert scan.status_code == 201, scan.text


def test_state_persists_across_database_reopen(tmp_path):
    """Simulate a container restart: close the DB and open a fresh connection."""
    db_path = tmp_path / "wardrobe-restart.db"
    conn = database.connect(db_path)
    database.init_db(conn)
    services.create_round(
        conn,
        RoundIn(
            id="r",
            crew=[CrewIn(id="w1", name="Lin"), CrewIn(id="w2", name="Zhou")],
            orders=[OrderIn(id="q1", actor_id="a", exit_sec=0, next_entry_sec=100,
                            duration_sec=2, eligible_crew=["w1"])],
        ),
    )
    cs.register_tags(
        conn, "r",
        CostumeTagBatchIn(tags=[CostumeTagIn(tag_id="SHAWL", name="披肩",
                                             initial_keeper_id="w1")]),
    )
    cs.create_handover(
        conn, "r",
        HandoverCreateIn(id="H1", sender_id="w1", receiver_id="w2",
                         tag_ids=["SHAWL"]),
    )
    cs.receive_batch(conn, "r", "H1", BatchReceiveIn(receiver_id="w2", tags=["SHAWL"]))
    conn.close()

    # New process / restart equivalent: brand-new connection, schema init is
    # idempotent and the named data file still holds every row.
    conn2 = database.connect(db_path)
    database.init_db(conn2)
    tag = cs.get_tag(conn2, "r", "SHAWL")
    assert tag["current_keeper_id"] == "w2"
    assert tag["custody_version"] == 1
    assert tag["signable_orders"] == []
    hist = cs.tag_history(conn2, "r", "SHAWL")
    assert len(hist["events"]) == 1
    # The new custodian can open a return order after restart.
    h2 = cs.create_handover(
        conn2, "r",
        HandoverCreateIn(id="H2", sender_id="w2", receiver_id="w1",
                         tag_ids=["SHAWL"]),
    )
    assert h2["pending_count"] == 1
    assert cs.receive_batch(
        conn2, "r", "H2", BatchReceiveIn(receiver_id="w1", tags=["SHAWL"])
    )["transfers"][0]["to_keeper_id"] == "w1"
    conn2.close()
