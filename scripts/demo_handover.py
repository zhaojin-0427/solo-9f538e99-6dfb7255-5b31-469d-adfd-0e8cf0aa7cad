#!/usr/bin/env python3
"""戏服交接 API 端到端演示脚本（纯标准库，无需安装依赖）。

用法：
    python3 scripts/demo_handover.py                 # 默认 http://localhost:8000
    BASE_URL=http://localhost:8000 python3 scripts/demo_handover.py

它按任务要求的顺序走查：
  1. 建场次（含本场服装员编号 w1/w2/w3）、登记共用披肩衣标与初始保管人；
  2. 开两张含同一衣标的并存单 HO-D1 / HO-D2 —— 两张都应在开单成功；
  3. 第一个接衣人 w2 先签 HO-D1 —— 保管责任 w1 -> w2；
  4. 第二个接衣人 w3 签 HO-D2 —— 冲突发生在【签收时】（CUSTODIAN_CHANGED）；
  5. 签收批次混入冲突件（单外衣标 + 已签衣标）—— 整批退回、好衣标不转移；
  6. 披肩转回原保管人 w1 后，旧单 HO-D2 仍不能签（版本快照失效）；
  7. 撤单只撤未签件、已签件由新保管人继续转交；
  8. reserve 独占留衣：第二张单在【开单时】即被 TAG_RESERVED 拦下。

脚本对每一步做断言，全部符合预期时退出码 0，否则非 0。
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request

BASE_URL = os.environ.get("BASE_URL", "http://localhost:8000").rstrip("/")
ROUND = "show-robe"

_passed = 0
_failed = 0


def _request(method: str, path: str, body: dict | list | None = None):
    url = f"{BASE_URL}{path}"
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8")
            if not raw:
                return resp.status, {}
            try:
                return resp.status, json.loads(raw)
            except json.JSONDecodeError:
                return resp.status, {"_raw": raw}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            return exc.code, json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            return exc.code, {"raw": raw}


def check(name: str, condition: bool, detail: str = "") -> None:
    global _passed, _failed
    if condition:
        _passed += 1
        print(f"  ✅ {name}")
    else:
        _failed += 1
        print(f"  ❌ {name}  {detail}")


def section(title: str) -> None:
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)


def show(label: str, payload) -> None:
    print(f"\n--- {label} ---")
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def post(path: str, body: dict):
    return _request("POST", path, body)


def get(path: str):
    return _request("GET", path)


def main() -> int:
    print(f"戏服交接演示  BASE_URL={BASE_URL}")

    # 0. 健康检查 / docs
    status, health = get("/health")
    check("GET /health == 200", status == 200 and health.get("status") == "ok", str(health))
    status, _ = get("/docs")
    check("GET /docs == 200（Swagger 可打开）", status == 200)
    status, spec = get("/openapi.json")
    check(
        "OpenAPI 含交接路由",
        status == 200 and "/rounds/{round_id}/handovers/{order_id}/receive" in spec.get("paths", {}),
    )

    # 若演示场次已存在，提示用干净环境重跑（脚本使用固定单号）。
    status, existing = get(f"/rounds/{ROUND}")
    if status == 200:
        print(
            f"\n⚠️  场次 {ROUND} 已存在（演示数据可能跑过）。\n"
            "   如需完整重跑：docker compose down -v 后重新 up，或使用全新 WARDROBE_DB。"
        )
        return 2

    # 1. 建场次：3 名本场服装员；附带一条合法快换单以满足建场接口约束。
    section("步骤 1｜建场次 + 登记共用披肩（初始保管人 w1 林姐）")
    round_body = {
        "id": ROUND,
        "crew": [
            {"id": "w1", "name": "林姐(服装员01)"},
            {"id": "w2", "name": "小周(服装员02)"},
            {"id": "w3", "name": "小陈(服装员03)"},
        ],
        "orders": [
            {"id": "q1", "actor_id": "actor-a", "exit_sec": 0,
             "next_entry_sec": 1000, "duration_sec": 2, "eligible_crew": ["w1"]},
        ],
    }
    status, body = post("/rounds", round_body)
    check("POST /rounds == 201", status == 201, f"{status} {body}")

    reg = {"tags": [
        {"tag_id": "SHAWL-DUAL", "name": "两侧台轮共用披肩", "initial_keeper_id": "w1"},
        {"tag_id": "SHAWL-MIX", "name": "混批测试披肩", "initial_keeper_id": "w1"},
        {"tag_id": "SHAWL-DONE", "name": "已签件样衣", "initial_keeper_id": "w1"},
        {"tag_id": "SCARF-FOREIGN", "name": "单外衣标(别的单)", "initial_keeper_id": "w1"},
        {"tag_id": "VEST-A", "name": "坎肩A", "initial_keeper_id": "w1"},
        {"tag_id": "VEST-B", "name": "坎肩B", "initial_keeper_id": "w1"},
        {"tag_id": "RES-1", "name": "留衣专用披风", "initial_keeper_id": "w1"},
    ]}
    status, body = post(f"/rounds/{ROUND}/costume-tags", reg)
    check("批量登记 7 个衣标 == 201", status == 201, f"{status} {body}")
    if status == 201:
        shawl = next(t for t in body["tags"] if t["tag_id"] == "SHAWL-DUAL")
        check("披肩初始保管人 = w1", shawl["current_keeper_id"] == "w1", str(shawl))

    # 2. 开两张含同一衣标的并存单。
    section("步骤 2｜开两张含同一衣标 SHAWL-DUAL 的并存单（默认 coexist）")
    d1 = {"id": "HO-D1", "sender_id": "w1", "receiver_id": "w2",
          "tag_ids": ["SHAWL-DUAL"], "note": "给左侧台轮小周"}
    d2 = {"id": "HO-D2", "sender_id": "w1", "receiver_id": "w3",
          "tag_ids": ["SHAWL-DUAL"], "note": "给右侧台轮小陈"}
    s1, r1 = post(f"/rounds/{ROUND}/handovers", d1)
    s2, r2 = post(f"/rounds/{ROUND}/handovers", d2)
    show("HO-D1 开单响应", r1)
    show("HO-D2 开单响应", r2)
    check("第一张单 HO-D1 开单成功 201", s1 == 201, f"{s1} {r1}")
    check("第二张单 HO-D2 也开单成功 201（冲突不在开单时）", s2 == 201, f"{s2} {r2}")

    status, tag = get(f"/rounds/{ROUND}/costume-tags/SHAWL-DUAL")
    signable = {o["order_id"] for o in tag.get("signable_orders", [])}
    check("查衣标：当前保管人 w1", tag.get("current_keeper_id") == "w1", str(tag))
    check("查衣标：仍可签收的单 = {HO-D1, HO-D2}", signable == {"HO-D1", "HO-D2"}, str(signable))
    show("GET /costume-tags/SHAWL-DUAL（开单后）", tag)

    # 3. 第一个接衣人先签。
    section("步骤 3｜第一个接衣人 w2 分批签收 HO-D1 [SHAWL-DUAL]")
    status, rec1 = post(f"/rounds/{ROUND}/handovers/HO-D1/receive",
                        {"receiver_id": "w2", "tags": ["SHAWL-DUAL"]})
    show("HO-D1 签收响应", rec1)
    check("HO-D1 批次签收成功 201", status == 201, f"{status} {rec1}")
    check("保管责任转移 w1 -> w2，版本 0 -> 1",
          status == 201 and rec1["transfers"][0]["to_keeper_id"] == "w2"
          and rec1["transfers"][0]["custody_version"] == 1, str(rec1))

    status, tag = get(f"/rounds/{ROUND}/costume-tags/SHAWL-DUAL")
    show("GET 衣标（HO-D1 签收后）", tag)
    check("查衣标：当前保管人已变为 w2（小周）",
          tag.get("current_keeper_id") == "w2" and tag.get("current_keeper_name", "").startswith("小周"),
          str(tag.get("current_keeper")))
    check("查衣标：已无仍可签收的单", tag.get("signable_orders") == [], str(tag.get("signable_orders")))
    stale = {r["order_id"]: r for r in tag.get("orders", [])}.get("HO-D2", {})
    check("HO-D2 在衣标视图中标记为不可签 + CUSTODIAN_CHANGED_AFTER_ORDER",
          stale.get("signable") is False
          and stale.get("conflict_code") == "CUSTODIAN_CHANGED_AFTER_ORDER", str(stale))

    # 4. 第二个接衣人签收 -> 冲突在签收时。
    section("步骤 4｜第二个接衣人 w3 签 HO-D2 —— 预期签收时 409 冲突")
    status, rec2 = post(f"/rounds/{ROUND}/handovers/HO-D2/receive",
                        {"receiver_id": "w3", "tags": ["SHAWL-DUAL"]})
    show("HO-D2 签收失败响应（整批退回 + 冲突明细）", rec2)
    check("HO-D2 签收被拒 409 BATCH_CONFLICT",
          status == 409 and rec2.get("code") == "BATCH_CONFLICT", f"{status} {rec2}")
    conflicts = {c["tag_id"]: c for c in rec2.get("conflicts", [])}
    c = conflicts.get("SHAWL-DUAL", {})
    check("冲突类型 = CUSTODIAN_CHANGED_AFTER_ORDER（开单后换过保管人）",
          c.get("code") == "CUSTODIAN_CHANGED_AFTER_ORDER", str(c))
    check("冲突明细指出当前保管人 w2、开单快照版本 0、当前版本 1",
          c.get("current_keeper_id") == "w2" and c.get("order_sender_id") == "w1"
          and c.get("base_custody_version") == 0 and c.get("current_custody_version") == 1,
          str(c))
    status, ho_d2 = get(f"/rounds/{ROUND}/handovers/HO-D2")
    check("HO-D2 仍是 open、衣标件仍 pending（失败批次无写入）",
          ho_d2.get("status") == "open" and ho_d2["items"][0]["status"] == "pending", str(ho_d2))
    status, tag = get(f"/rounds/{ROUND}/costume-tags/SHAWL-DUAL")
    check("披肩保管人仍是 w2 / 版本仍是 1",
          tag["current_keeper_id"] == "w2" and tag["custody_version"] == 1, str(tag))

    # 5. 签收时混入冲突件：好件 + 已签件 + 单外衣标。
    section("步骤 5｜签收批次混入冲突件（HO-MIX：好件 + 已签件 + 单外衣标）")
    status, _ = post(f"/rounds/{ROUND}/handovers",
                     {"id": "HO-MIX", "sender_id": "w1", "receiver_id": "w2",
                      "tag_ids": ["SHAWL-MIX", "SHAWL-DONE"]})
    check("HO-MIX 开单 201", status == 201, str(status))
    status, done = post(f"/rounds/{ROUND}/handovers/HO-MIX/receive",
                        {"receiver_id": "w2", "tags": ["SHAWL-DONE"]})
    check("先干净签收 SHAWL-DONE（制造“已签衣标”）", status == 201, f"{status} {done}")

    mixed = ["SHAWL-MIX", "SHAWL-DONE", "SCARF-FOREIGN"]
    status, mixed_resp = post(f"/rounds/{ROUND}/handovers/HO-MIX/receive",
                              {"receiver_id": "w2", "tags": mixed})
    show("混入冲突件的批次响应", mixed_resp)
    codes = {c["tag_id"]: c["code"] for c in mixed_resp.get("conflicts", [])}
    check("混批被整批退回 409 BATCH_CONFLICT",
          status == 409 and mixed_resp.get("code") == "BATCH_CONFLICT", f"{status} {mixed_resp}")
    check("指出 SHAWL-DONE = TAG_ALREADY_SIGNED（已签衣标）",
          codes.get("SHAWL-DONE") == "TAG_ALREADY_SIGNED", str(codes))
    check("指出 SCARF-FOREIGN = TAG_NOT_IN_ORDER（单外衣标）",
          codes.get("SCARF-FOREIGN") == "TAG_NOT_IN_ORDER", str(codes))
    check("好件 SHAWL-MIX 不在冲突清单中", "SHAWL-MIX" not in codes, str(codes))
    status, mix_tag = get(f"/rounds/{ROUND}/costume-tags/SHAWL-MIX")
    check("整批回退后好件 SHAWL-MIX 仍在 w1、版本 0（责任未转移）",
          mix_tag["current_keeper_id"] == "w1" and mix_tag["custody_version"] == 0, str(mix_tag))
    status, mix_order = get(f"/rounds/{ROUND}/handovers/HO-MIX")
    mix_item = next(i for i in mix_order["items"] if i["tag_id"] == "SHAWL-MIX")
    check("HO-MIX 中 SHAWL-MIX 仍 pending 且可签",
          mix_item["status"] == "pending" and mix_item["signable"] is True, str(mix_item))

    status, clean = post(f"/rounds/{ROUND}/handovers/HO-MIX/receive",
                         {"receiver_id": "w2", "tags": ["SHAWL-MIX"]})
    check("排除冲突后干净批次签收 SHAWL-MIX 成功 201", status == 201, f"{status} {clean}")

    # 6. 衣服转回原保管人，旧单仍不能签。
    section("步骤 6｜披肩转回原保管人 w1，旧单 HO-D2 仍不能签")
    status, ret = post(f"/rounds/{ROUND}/handovers",
                       {"id": "HO-RET", "sender_id": "w2", "receiver_id": "w1",
                        "tag_ids": ["SHAWL-DUAL"], "note": "两侧台轮轮转，披肩退回林姐"})
    check("w2 作为当前保管人开退回单 HO-RET 201", status == 201, f"{status} {ret}")
    status, ret_rec = post(f"/rounds/{ROUND}/handovers/HO-RET/receive",
                           {"receiver_id": "w1", "tags": ["SHAWL-DUAL"]})
    check("w1 签收退回成功（披肩回到原保管人）",
          status == 201 and ret_rec["transfers"][0]["to_keeper_id"] == "w1", f"{status} {ret_rec}")
    status, tag = get(f"/rounds/{ROUND}/costume-tags/SHAWL-DUAL")
    check("衣标当前保管人 = w1（与初始相同）但版本 = 2",
          tag["current_keeper_id"] == "w1" and tag["custody_version"] == 2, str(tag))
    status, old = post(f"/rounds/{ROUND}/handovers/HO-D2/receive",
                       {"receiver_id": "w3", "tags": ["SHAWL-DUAL"]})
    c = (old.get("conflicts") or [{}])[0]
    check("旧单 HO-D2 再签仍 409，且版本 0 != 2（身份回到 w1 也不复活）",
          status == 409 and c.get("code") == "CUSTODIAN_CHANGED_AFTER_ORDER"
          and c.get("current_keeper_id") == "w1"
          and c.get("base_custody_version") == 0
          and c.get("current_custody_version") == 2, f"{status} {old}")
    status, hist = get(f"/rounds/{ROUND}/costume-tags/SHAWL-DUAL/custody-history")
    check("保管流水共 2 次转移：w1→w2→w1",
          status == 200 and [(e["from_keeper_id"], e["to_keeper_id"]) for e in hist["events"]]
          == [("w1", "w2"), ("w2", "w1")], str(hist))

    # 7. 撤单只撤未签件；已签件由新保管人继续转交。
    section("步骤 7｜撤单 HO-CAN：只撤未签的 VEST-B；已签 VEST-A 由 w3 继续转交")
    status, _ = post(f"/rounds/{ROUND}/handovers",
                     {"id": "HO-CAN", "sender_id": "w1", "receiver_id": "w3",
                      "tag_ids": ["VEST-A", "VEST-B"]})
    check("HO-CAN 多件开单 201", status == 201, str(status))
    status, _ = post(f"/rounds/{ROUND}/handovers/HO-CAN/receive",
                     {"receiver_id": "w3", "tags": ["VEST-A"]})
    check("先签 VEST-A（分批签收）", status == 201, str(status))
    status, cancel = post(f"/rounds/{ROUND}/handovers/HO-CAN/cancel",
                          {"reason": "B 件本场不用"})
    show("撤单响应", cancel)
    check("撤单 200，仅撤销 VEST-B",
          status == 200 and cancel.get("cancelled_tags") == ["VEST-B"]
          and cancel.get("signed_tags") == ["VEST-A"], f"{status} {cancel}")
    status, bad_b = post(f"/rounds/{ROUND}/handovers/HO-CAN/receive",
                         {"receiver_id": "w3", "tags": ["VEST-B"]})
    check("已撤 VEST-B 再签 -> ITEM_CANCELLED 409",
          status == 409 and conflict_code_of(bad_b, "VEST-B") == "ITEM_CANCELLED", str(bad_b))
    status, relay = post(f"/rounds/{ROUND}/handovers",
                         {"id": "HO-RELAY", "sender_id": "w3", "receiver_id": "w2",
                          "tag_ids": ["VEST-A"], "note": "新保管人继续转交"})
    check("新保管人 w3 就已签 VEST-A 开新单 HO-RELAY 201", status == 201, f"{status} {relay}")
    status, _ = post(f"/rounds/{ROUND}/handovers/HO-RELAY/receive",
                     {"receiver_id": "w2", "tags": ["VEST-A"]})
    check("w2 签收 HO-RELAY，VEST-A 保管责任转移到 w2", status == 201, str(status))
    status, va = get(f"/rounds/{ROUND}/costume-tags/VEST-A")
    check("VEST-A 当前保管人 = w2", va["current_keeper_id"] == "w2", str(va))

    # 8. reserve 独占留衣：冲突在开单时。
    section("步骤 8｜reserve=true 开单即留衣：竞争单在【开单时】被拦")
    status, lock = post(f"/rounds/{ROUND}/handovers",
                        {"id": "HO-LOCK", "sender_id": "w1", "receiver_id": "w2",
                         "tag_ids": ["RES-1"], "reserve": True})
    check("独占单 HO-LOCK 开单 201（reserve=true）", status == 201 and lock.get("reserve") is True,
          f"{status} {lock}")
    status, lock2 = post(f"/rounds/{ROUND}/handovers",
                         {"id": "HO-LOCK2", "sender_id": "w1", "receiver_id": "w3",
                          "tag_ids": ["RES-1"]})
    show("竞争开单被拒响应", lock2)
    check("第二张单开单即 409 TAG_RESERVED（冲突发生在开单时）",
          status == 409 and lock2.get("code") == "TAG_RESERVED"
          and (lock2.get("conflicts") or [{}])[0].get("order_id") == "HO-LOCK",
          f"{status} {lock2}")

    section("演示结论")
    print(f"通过 {_passed} 项，失败 {_failed} 项。")
    print("题目指定的关键对照已验证：两张同衣标并存单均在开单成功；")
    print("第一个接衣人先签后，第二张单在【签收时】收到 CUSTODIAN_CHANGED_AFTER_ORDER；")
    print("reserve 模式下竞争单在【开单时】即收到 TAG_RESERVED。")
    return 0 if _failed == 0 else 1


def conflict_code_of(resp: dict, tag_id: str) -> str | None:
    return {c["tag_id"]: c["code"] for c in resp.get("conflicts", [])}.get(tag_id)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except urllib.error.URLError as exc:
        print(f"\n无法连接 {BASE_URL}：{exc}\n请先启动服务：docker compose up --build（或本地 uvicorn）。")
        sys.exit(3)
