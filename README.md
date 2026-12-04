# 后台快换派工服务（Wardrobe Quick-Change Dispatch）

演出后台的快换派工接口：服装员领取一张快换单即开工。系统只有在**本单与所有余单都能在演员下次上场前按时完成**时才发单，
并在响应里给出一套可行排法；无解时返回原因，**原有派工完全不变**。

技术栈：FastAPI + SQLite（WAL 模式）+ 回溯调度器，Docker Compose 一键启动。

## 业务规则与实现对照

| 规则 | 实现 |
| --- | --- |
| 一轮最多 12 单、3 位服装员 | `RoundIn` 限制 + `app/config.py` 常量，建场时校验 |
| 每位演员一轮只录一单 | `orders` 表 `UNIQUE(round_id, actor_id)` + 建场校验 |
| 录入退场秒、下次上场秒、连续换装用时、能接手的人 | `orders` / `order_eligibility` 表，用时须为正、窗口须容得下 |
| 演员退场后才能开工 | 领单时校验 `clock_sec >= exit_sec`，否则 422 `ACTOR_NOT_EXITED` |
| 服装员同一时间只做一单 | 求解器按闭开区间 `[start, end)` 保证人手不重叠；已派工为固定占用 |
| 领单即开工，每单只发一次 | 派工开工时间 = 当前钟点；`dispatches` 主键 `(round_id, order_id)` + 状态机 |
| 本单和余单都能按时完成才发单 | 强制本单在当前钟点开工，回溯求解全部待派单可行才提交 |
| 回包附一套可行排法 | `plan`：`fixed=true` 为已派工占用，`fixed=false` 为余单建议槽位 |
| 无解报原因，原派工照旧 | 409 + `code`/`reasons`；求解在事务内，失败整体回滚，不留任何记录 |
| 开工后按原用时占用人手 | 活动派工按 `start + duration` 持续占用，直到收到完工回报 |
| 可提前报完工 | `POST .../complete`，占用区间缩短到实际完工秒；不得早于开工、晚于计划结束、晚于当前钟点 |
| 排算期间完工回报、钟点推进可先入账 | 完工/时钟走独立短写事务；领单先只读试算，再 `BEGIN IMMEDIATE` 内按最新已入账状态复核 |
| 能否领单、余单怎么排按最后核定时已入账钟点与人手 | 写事务内重新评估，事务期间外部写入经 SQLite 写锁串行化后纳入判定 |

## 调度模型

- 每位服装员是一台“机器”，同一时刻最多处理一单（闭开区间，端点相接不算重叠）。
- 每张单是一个作业：最早开工 = 退场秒，最晚结束 = 下次上场秒，只能由 `eligible_crew` 接手。
- 领单中的作业为**强制作业**：必须在当前钟点、由指定服装员开工；其余作业由 DFS 回溯 + MRV
  （可选槽位最少的作业优先）求解，最多 12 作业 × 3 人手，规模小且求解完备。
- 已派工作为固定区间传入；提前完工后区间缩短，自然释放人手。

## API

启动后打开交互文档：<http://localhost:8000/docs>

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/health` | 健康检查 |
| `POST` | `/rounds` | 建场（3 位服装员、≤12 单，含全部录入字段） |
| `GET` | `/rounds/{id}` | 全场状态（钟点、单据、派工） |
| `POST` | `/rounds/{id}/clock` | 推进演出钟（只进不退） |
| `POST` | `/rounds/{id}/claims` | **领单开工**，成功 201 回可行排法，失败 409 回原因 |
| `POST` | `/rounds/{id}/orders/{oid}/complete` | 报完工（可提前；缺省完工秒=当前钟点） |
| `GET` | `/rounds/{id}/feasibility` | 干跑：当前状态下余单是否都能按时完成 |
| `GET` | `/rounds/{id}/plan` | 最近一次成功领单留存的可行排法（审计） |

错误统一为 `{"detail", "code", "reasons"}`。主要 `code`：
`ACTOR_NOT_EXITED`、`STAFF_BUSY`、`CLAIMED_ORDER_BLOCKED`、`CLAIMED_ORDER_WINDOW_MISSED`、
`NO_FEASIBLE_SCHEDULE`、`ORDER_TAKEN`、`CREW_NOT_ELIGIBLE`、`CLOCK_BACKWARDS`、
`COMPLETION_BEFORE_START`、`COMPLETION_AFTER_PLANNED_END`、`COMPLETION_IN_FUTURE`、
`ALREADY_COMPLETED`。

## 戏服交接 API（按衣标查保管人 / 分批签收）

同一件披肩被两侧台轮轮流使用时，服装员按**衣标编号**即可查到当前保管人；场次内的交接单支持多件开单、
分批扫码签收、整批冲突退回、撤单和独占留衣。所有保管人/接衣人编号都沿用建场时登记的本场服装员
（`crew.id`，作用域为 `round_id`），数据与派工服务同一个 SQLite 库、同一个 Compose 卷，重启不丢。

### 规则与实现对照

| 业务规则 | 实现 |
| --- | --- |
| 登记衣标和初始保管人 | `POST /rounds/{id}/costume-tags` 批量登记；保管人必须是本场 `crew`；衣标在场次内唯一（重复 409 `TAG_EXISTS`） |
| 交接沿用本场服装员编号 | 开单/签收/撤单里的 `sender_id`/`receiver_id`/`receiver_id` 全部外键到 `crew(round_id,id)`，未知编号 422 `CREW_NOT_FOUND` |
| 保管人可选多件开单 | `POST /rounds/{id}/handovers` 的 `tag_ids`（1–50 件）；开单人必须是每件衣标当前保管人，否则 409 `NOT_CURRENT_KEEPER` |
| 接衣人按单分批扫标签收 | `POST /rounds/{id}/handovers/{oid}/receive`（别名 `/scan`、`/sign`），一批可含多件；每批一个 `batch_id`，成功才逐件转移该批责任 |
| 每批成功才转移该批责任 | 签收校验与写入在同一个 `BEGIN IMMEDIATE` 事务；批次内任一冲突即 409 `BATCH_CONFLICT` 整批回滚，`conflicts` 逐件指出 |
| 扫到单外衣标 | 衣标不在本单清单 → `TAG_NOT_IN_ORDER`（未登记则 `TAG_NOT_REGISTERED`） |
| 扫到已签衣标 | 本单件已是 `signed` → `TAG_ALREADY_SIGNED` |
| 开单后换过保管人的衣服 | 每件单记录开单时 `custody_version` 快照；签收时版本或当前保管人不符 → `CUSTODIAN_CHANGED_AFTER_ORDER` |
| 转回原保管人，旧单也不能再签 | 每次转移 `custody_version+1`；A→B→A 后保管人编号虽回到 A，版本已变，旧单快照失效仍被拒（测试 `test_return_to_original_keeper_old_order_still_cannot_sign`） |
| 撤单只撤未签件 | `POST .../handovers/{oid}/cancel` 只把 `pending` 件置 `cancelled`；`signed` 件与已转移保管责任不动，新保管人可对其再开单 |
| 两人抢同一件：开单留衣 | 开单带 `"reserve": true` 即硬独占：活动预约中的衣标禁止任何竞争开单（409 `TAG_RESERVED`），签收/撤单后释放 |
| 两人抢同一件：两单并存先签得 | 默认 `reserve=false` 允许同衣标多单；并发/先后签收由写事务 + 版本快照串行化，先签者得，另一单签收时冲突 |
| 查衣标显示当前保管人和仍可签收的单 | `GET /rounds/{id}/costume-tags/{tag}` 返回 `current_keeper_*`、`custody_version`、`signable_orders`（当前真正可签的单）和 `orders`（含每件 `signable`/`conflict_code`） |
| 重启后照常查办 | 全部落 SQLite（WAL + 命名卷 `wardrobe-data`）；启动 `CREATE TABLE IF NOT EXISTS` 幂等建表；已做停进程→同库重启的实跑验证 |

主要错误码（新模块）：`TAG_EXISTS`、`TAG_NOT_FOUND`、`CREW_NOT_FOUND`、`SELF_HANDOVER`、
`HANDOVER_EXISTS`、`TAG_NOT_REGISTERED`、`NOT_CURRENT_KEEPER`、`TAG_RESERVED`、
`TAG_OPEN_ORDER_EXISTS`、`HANDOVER_NOT_FOUND`、`RECEIVER_MISMATCH`、`BATCH_CONFLICT`
（带 `conflicts[]`，每项含 `tag_id/code/message/current_keeper_id/order_sender_id/base_custody_version/current_custody_version/order_id`）、
`TAG_NOT_IN_ORDER`、`TAG_ALREADY_SIGNED`、`ITEM_CANCELLED`、`CUSTODIAN_CHANGED_AFTER_ORDER`、
`ORDER_NOT_OPEN`、`CANCEL_OPERATOR_MISMATCH`。

### 交接 API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/rounds/{rid}/costume-tags` | 登记衣标与初始保管人，体 `{"tags":[{tag_id,name,initial_keeper_id}]}` |
| `GET` | `/rounds/{rid}/costume-tags` | 列出衣标（可 `?keeper_id=` 过滤），含当前保管人与可签单 |
| `GET` | `/rounds/{rid}/costume-tags/{tag_id}` | 按衣标查当前保管人、`signable_orders` 与全部相关单状态 |
| `GET` | `/rounds/{rid}/costume-tags/{tag_id}/custody-history` | 该衣标保管责任转移流水 |
| `POST` | `/rounds/{rid}/handovers` | 开单：`{id,sender_id,receiver_id,tag_ids[],reserve?,note?}` |
| `GET` | `/rounds/{rid}/handovers` | 单列表，可过滤 `sender_id/receiver_id/tag_id/status` |
| `GET` | `/rounds/{rid}/handovers/{oid}` | 单详情与逐件 `signable/conflict_code` |
| `POST` | `/rounds/{rid}/handovers/{oid}/receive` | 分批扫签：`{receiver_id,tags[]}`，整批原子（别名 `/scan`、`/sign`） |
| `POST` | `/rounds/{rid}/handovers/{oid}/cancel` | 撤单：只撤未签件（body 可空，可选 `operator_id/reason`） |

### /docs 指定走查：两张同衣标单 → 第一人先签 → 第二笔何时冲突

启动后打开 <http://localhost:8000/docs>，按下面顺序点（或用仓库自带脚本
`python3 scripts/demo_handover.py` 一键复现，脚本含 43 项断言）：

```bash
# 0) 建场次（服装员 w1 林姐 / w2 小周 / w3 小陈；orders 给一条合法快换单即可）
curl -s -X POST localhost:8000/rounds -H 'Content-Type: application/json' -d '{
  "id":"show-robe",
  "crew":[{"id":"w1","name":"林姐"},{"id":"w2","name":"小周"},{"id":"w3","name":"小陈"}],
  "orders":[{"id":"q1","actor_id":"a1","exit_sec":0,"next_entry_sec":1000,"duration_sec":2,"eligible_crew":["w1"]}]}'

# 1) 登记共用披肩，初始保管人 w1
curl -s -X POST localhost:8000/rounds/show-robe/costume-tags -H 'Content-Type: application/json' -d '{
  "tags":[{"tag_id":"SHAWL-DUAL","name":"两侧台轮共用披肩","initial_keeper_id":"w1"}]}'

# 2) 开两张含同一衣标的并存单 —— 两张都应 201（冲突不在开单时）
curl -s -X POST localhost:8000/rounds/show-robe/handovers -H 'Content-Type: application/json' -d '{
  "id":"HO-D1","sender_id":"w1","receiver_id":"w2","tag_ids":["SHAWL-DUAL"]}'
curl -s -X POST localhost:8000/rounds/show-robe/handovers -H 'Content-Type: application/json' -d '{
  "id":"HO-D2","sender_id":"w1","receiver_id":"w3","tag_ids":["SHAWL-DUAL"]}'

# 3) 查衣标：当前保管人 w1，signable_orders = [HO-D1, HO-D2]
curl -s localhost:8000/rounds/show-robe/costume-tags/SHAWL-DUAL

# 4) 第一个接衣人 w2 先签 HO-D1 —— 201，保管责任 w1->w2，版本 0->1
curl -s -X POST localhost:8000/rounds/show-robe/handovers/HO-D1/receive \
  -H 'Content-Type: application/json' -d '{"receiver_id":"w2","tags":["SHAWL-DUAL"]}'

# 5) 再查衣标：当前保管人 w2，signable_orders 为空，HO-D2 标 CUSTODIAN_CHANGED_AFTER_ORDER
curl -s localhost:8000/rounds/show-robe/costume-tags/SHAWL-DUAL

# 6) 第二个接衣人 w3 签 HO-D2 —— 409 BATCH_CONFLICT，冲突发生在【签收时】
curl -s -X POST localhost:8000/rounds/show-robe/handovers/HO-D2/receive \
  -H 'Content-Type: application/json' -d '{"receiver_id":"w3","tags":["SHAWL-DUAL"]}'
```

若改用独占留衣（步骤 2 的开单体加 `"reserve": true` 给 HO-D1），则 HO-D2 在**开单时**就会收到
409 `TAG_RESERVED`；两种策略对应题目所说的“开单就给一人留衣”与“两张单并存、先签者接衣”。

### 签收时混入冲突件（整批退回）

```bash
# HO-MIX 含 GOOD 与 OLD；先干净签掉 OLD 制造“已签衣标”，再混批扫描
curl -s -X POST localhost:8000/rounds/show-robe/handovers/HO-MIX/receive \
  -H 'Content-Type: application/json' -d '{"receiver_id":"w2","tags":["GOOD","OLD","OUTSIDE"]}'
# -> 409 BATCH_CONFLICT：conflicts 中 OLD=TAG_ALREADY_SIGNED、OUTSIDE=TAG_NOT_IN_ORDER；
#    GOOD 不在冲突列表，且其保管人/状态原样不变（整批原子回滚）。
```

### 快速试单（/docs 里也可直接点）

```bash
# 建场
curl -X POST localhost:8000/rounds -H 'Content-Type: application/json' -d '{
  "id": "show-1",
  "crew": [{"id":"w1","name":"Ada"},{"id":"w2","name":"Bo"},{"id":"w3","name":"Cy"}],
  "orders": [
    {"id":"o1","actor_id":"a1","exit_sec":0,"next_entry_sec":60,"duration_sec":10,"eligible_crew":["w1","w2"]},
    {"id":"o2","actor_id":"a2","exit_sec":0,"next_entry_sec":30,"duration_sec":8,"eligible_crew":["w1","w2"]}
  ]}'
# 领单（成功回包里的 plan 含余单建议槽位）
curl -X POST localhost:8000/rounds/show-1/claims -H 'Content-Type: application/json' \
  -d '{"order_id":"o1","crew_id":"w1"}'
# 提前报完工
curl -X POST localhost:8000/rounds/show-1/orders/o1/complete -H 'Content-Type: application/json' \
  -d '{"completed_sec": 7}'
```

## Docker Compose 启动

```bash
docker compose up --build
# 服务：http://localhost:8000  ，交互文档：http://localhost:8000/docs
```

SQLite 数据库保存在命名卷 `wardrobe-data`（容器内 `/data/wardrobe.db`，WAL 模式）。
本地不用 Docker 时：

```bash
python -m venv --without-pip .venv && . .venv/bin/activate   # 环境已带 pip 可省略
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## 测试

```bash
pip install -r requirements.txt pytest httpx
python -m pytest tests/ -q
```

- `tests/test_scheduler.py`：调度器单测（窗口、固定占用、强制开工、回溯、12×3 规模）。
- `tests/test_api.py`：端到端规则（建场校验、领单、冲突、时钟、完工、无解回滚、完整生命周期）。
- `tests/test_concurrency.py`：多线程并发领单、时钟/完工与领单交错，验证不重发、不重叠、状态自洽。
- `tests/test_costume_handover.py`：戏服交接 28 个用例（登记、双单同标、签收冲突时点、混批原子性、
  回转旧单失效、撤单语义、reserve 留衣、并发先签得、重启持久化、/docs 与别名路由）。
- `scripts/demo_handover.py`：对运行中的服务一键走查题目场景（纯标准库，43 项断言）。

当前全量：`python -m pytest tests/ -q` → **73 passed**（原 45 + 戏服交接 28）。

## 目录

```
app/
  config.py            # 12 单 / 3 人等上限与 DB 路径
  database.py          # SQLite schema（含戏服交接 5 张新表）、WAL、连接与写事务
  scheduler.py         # 回溯调度器（强制开工 + MRV + 无解原因）
  schemas.py           # Pydantic 请求/响应模型（派工 + 戏服交接）
  services.py          # 派工业务规则、领单两阶段评估、时钟与完工；APIError 带 conflicts
  costume_service.py   # 戏服交接：登记、开单、分批签收原子事务、冲突判定、撤单、预约
  costume_routes.py    # 戏服交接 FastAPI 路由（含 /costumes、/scan、/sign 别名）
  main.py              # FastAPI 路由装配与异常映射
tests/                 # 73 个测试（含 test_costume_handover.py 28 个）
scripts/
  demo_handover.py     # 题目指定场景的端到端演示与断言
Dockerfile, docker-compose.yml, requirements.txt
DELIVERY.md            # 本次戏服交接交付说明（做了什么/测了什么/待补）
```

## 待补事项

- 未做鉴权/多租户隔离；当前任何人都可调接口，生产需加认证与按场次授权（戏服交接同样如此）。
- 时间均为整数秒的虚拟演出钟；未接真实时钟/自动到期，完工与钟点完全由调用方上报。
- 单实例 SQLite + 写锁串行化满足后台规模；多实例水平扩展需换 Postgres 等并改造事务。
- 求解器只返回一套可行排法，未做最优目标（如最少换手、负载均衡）；需要时可在可行解上加优化目标。
- 无分页/批量查询与历史归档接口，单据量大时需补列表过滤与归档（交接单列表目前支持过滤但未分页）。
- 戏服交接的“服装员编号”复用建场 `crew`，尚未与真实人事/门禁系统对接；也未做扫码设备鉴权。
- 本次交付所在沙箱没有 Docker CLI/守护进程且禁止用户命名空间，`docker compose up --build` 未能在本机实跑；
  已用与 Dockerfile 相同的依赖版本和 `uvicorn app.main:app` 启动方式做完整 HTTP 验证（含重启持久化），
  Compose 文件仅做了 YAML 解析与静态核对，详见 `DELIVERY.md`。
