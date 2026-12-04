# 戏服交接 API 交付说明

任务：为现有「后台快换派工服务」（FastAPI + SQLite + Docker Compose）增加**场次戏服交接 API**——
登记衣标与初始保管人，按本场服装员编号开多件交接单，接衣人分批扫码签收、整批原子转移责任，
冲突整批退回并指明原因；支持独占留衣与多单并存先签得；按衣标可查当前保管人与仍可签收的单；
重启后数据与查办照常。

结论：**功能已全部实现并通过验证**。全量测试 **73 passed**（原 45 个无回归 + 新增 28 个）；
用与 Dockerfile 相同的依赖和 `uvicorn app.main:app` 启动方式实跑 HTTP 服务，题目指定的
「两张同衣标单 → 第一人先签 → 看第二笔在开单还是签收时冲突」完整走查脚本 **43/43 断言通过**；
「签收混入冲突件」实测整批退回且好件不转移；停进程后用同一数据库文件重启，**7/7** 持久化检查通过。
本沙箱没有 Docker CLI/守护进程（见末尾「环境限制」），故 `docker compose up --build` 未在本机实跑。

---

## 1. 做了什么

### 1.1 改动文件

| 文件 | 类型 | 内容 |
| --- | --- | --- |
| `app/database.py` | 修改 | SCHEMA 新增 5 张表 + 3 个索引（见下）；`init_db` 仍为 `CREATE TABLE IF NOT EXISTS`，旧卷启动自动补表 |
| `app/schemas.py` | 修改 | 新增戏服交接请求/响应模型约 20 个（批量登记、开单、批签、撤单、冲突、衣标/单/流水视图） |
| `app/services.py` | 修改 | `APIError` 增加 `conflicts` 结构化冲突明细（向后兼容，旧错误体不变） |
| `app/costume_service.py` | **新增** | 全部戏服交接业务逻辑与事务 |
| `app/costume_routes.py` | **新增** | 11 条路由（主路径 + `/costumes`、`/scan`、`/sign` 别名），挂在 `/rounds/{round_id}` 下 |
| `app/main.py` | 修改 | 挂载 `costume_router`；错误处理器输出 `conflicts`；应用标题/版本升至 1.1.0 |
| `tests/test_costume_handover.py` | **新增** | 28 个端到端/并发/持久化测试 |
| `scripts/demo_handover.py` | **新增** | 纯标准库演示脚本，复现题目全部场景并带 43 项断言 |
| `README.md` | 修改 | 新增「戏服交接 API」章节：规则对照、API 表、/docs 逐步走查、混批示例、测试与目录更新 |
| `.gitignore` / `.dockerignore` | 修改 | 忽略 `.runtime/`、`*.log`；构建上下文排除运行数据/脚本/文档 |
| `DELIVERY.md` | **新增** | 本说明 |

`requirements.txt`、`Dockerfile`、`docker-compose.yml` **未改**：新功能只用标准库（`uuid/time/sqlite3`）
和已锁定的 fastapi/pydantic，镜像与 Compose 配置原样可用；SQLite 仍在命名卷 `wardrobe-data`
（容器内 `/data/wardrobe.db`，WAL）。

### 1.2 数据模型（均按场次 `round_id` 隔离，人员外键到本场 `crew`）

- `costume_tags`：衣标。`(round_id, tag_id)` 主键；`initial_keeper_id`、`current_keeper_id` 均外键
  `crew(round_id,id)`；`custody_version` 每次成功转移 +1（**版本快照是识别「开单后换过保管人」、
  包括「A→B→A 回到原保管人后旧单仍失效」的关键**）。
- `handover_orders`：交接单。`id` 在场次内唯一；`sender_id`（开单时当前保管人）、`receiver_id`；
  `reserve`（独占留衣）；`status: open|closed`（仍有 pending 件即 open）。
- `handover_items`：单内衣标件。`(order_id, tag_id)` 主键；`base_custody_version` 开单快照；
  `status: pending|signed|cancelled`；`signed_at/batch_id`。
- `handover_batches`：每个成功批次一条（`batch_id` 为主键，含件数）。
- `custody_events`：追加式保管责任流水（衣标、单、批次、from/to、新版本、时间）。

### 1.3 API（前缀 `/rounds/{round_id}`，Swagger 分组 `costume-handover`）

- `POST /costume-tags`：批量登记衣标+初始保管人（保管人须为本场服装员；重复衣标 409 `TAG_EXISTS`）。
- `GET /costume-tags[?keeper_id=]`、`GET /costume-tags/{tag_id}`：查衣标；详情含
  `current_keeper_id/name`、`custody_version`、**`signable_orders`（当前仍可签的单）** 和
  `orders`（每张相关单的 `signable/conflict_code`）。
- `GET /costume-tags/{tag_id}/custody-history`：转移流水。
- `POST /handovers`：多件开单 `{id,sender_id,receiver_id,tag_ids,reserve?,note?}`。
  开单即校验：场次/人员存在、收发不同人、衣标已登记、**开单人是每件衣标当前保管人**；
  `reserve=true` 时拒绝与任何活动 pending 清单竞争（`TAG_OPEN_ORDER_EXISTS`/`TAG_RESERVED`），
  普通单遇到活动预约则 `TAG_RESERVED`；默认 coexist 允许同衣标多单。
- `GET /handovers`（过滤 `sender_id/receiver_id/tag_id/status`）、`GET /handovers/{oid}`。
- `POST /handovers/{oid}/receive`（别名 `/scan`、`/sign`）：批签 `{receiver_id,tags[]}`。
  接收人必须与单上接衣人一致（422 `RECEIVER_MISMATCH`）。事务内先收集**全部**冲突再决定：
  任一冲突 → 409 `BATCH_CONFLICT` + `conflicts[]`，整批不写；全部合法 → 写批次、逐件置 signed、
  转移 `current_keeper`、版本 +1、写流水；单内无 pending 件则关单。
- `POST /handovers/{oid}/cancel`：把该单所有 pending 件置 `cancelled` 并关单；signed 件原样保留
  （新保管人可立刻对其开新单）；无未签件再撤 → 409 `ORDER_NOT_OPEN`。

错误响应沿用既有 `{detail, code, reasons}`，有冲突时额外带 `conflicts`（每项
`tag_id/code/message/current_keeper_id/order_sender_id/base_custody_version/current_custody_version/order_id`）。

### 1.4 关键语义决策（对应题目每一句话）

1. **冲突时点**：两张同衣标单默认并存，开单不拦；先签者在签收事务内推进版本，后签者在
   **签收时**收到 `CUSTODIAN_CHANGED_AFTER_ORDER`（实测确认，见下）。
2. **回到原保管人旧单仍死**：仅比对 keeper id 无法识别 A→B→A；因此用单调版本 + 开单快照，
   即使当前保管人编号又等于开单人，版本不符照样拒签。
3. **整批原子**：校验与写入同在 `BEGIN IMMEDIATE` 写事务；冲突在任何写入前抛出并回滚；
   并发签收靠 SQLite 写锁串行化 + 事务内重读快照，保证一件衣服不可能被两批重复转移。
4. **两种抢单策略都支持**：`reserve:true` 在**开单时**独占（竞争单 409 `TAG_RESERVED`，
   签收/撤单后释放）；默认 coexist 由先签收者得（败者签收时冲突）。
5. **撤单边界**：撤单 = 撤销全部未签件；已签件的保管责任已转移，不受撤单影响，可由新保管人继续转交。
6. **重启**：状态全在卷上的 SQLite；表结构幂等；已做真实进程重启验证。

---

## 2. 怎么启动与走查

### 2.1 Docker Compose（题目要求的主路径；在有 Docker 的环境执行）

```bash
cd /workspace
docker compose up --build
# 服务 http://localhost:8000 ；交互文档 http://localhost:8000/docs
```

首次启动自动建库建表；数据在命名卷 `wardrobe-data`（容器内 `/data/wardrobe.db`）。
重跑演示可先 `docker compose down -v` 清卷。

### 2.2 在 /docs 复现指定对照（也可用脚本）

打开 <http://localhost:8000/docs>，按 README「/docs 指定走查」一节依次调用：
`POST /rounds`（建含 w1/w2/w3 的场次）→ `POST /rounds/{id}/costume-tags`（登记
`SHAWL-DUAL` 初始 w1）→ 连续两次 `POST /rounds/{id}/handovers`（HO-D1 w1→w2、HO-D2 w1→w3，
都含 `SHAWL-DUAL`，**预期均 201**）→ `GET .../costume-tags/SHAWL-DUAL`（两张都在
`signable_orders`）→ w2 签 HO-D1（**201，w1→w2，v0→v1**）→ 再查衣标（keeper=w2、
`signable_orders=[]`、HO-D2 带 `CUSTODIAN_CHANGED_AFTER_ORDER`）→ w3 签 HO-D2
（**409 `BATCH_CONFLICT`，冲突在签收时**）。

一键脚本（对 Compose 起来的服务同样适用，纯标准库）：

```bash
python3 scripts/demo_handover.py                 # 默认 http://localhost:8000
BASE_URL=http://localhost:8000 python3 scripts/demo_handover.py
```

脚本还覆盖：混批冲突、A→B→A 旧单失效、撤单与已签件转交、reserve 开单冲突、流水查询，
结尾打印 `通过 43 项，失败 0 项`。

### 2.3 本机无 Docker 时的等价验证方式（本次实际使用）

```bash
python3 -m pip install --user --break-system-packages -r requirements.txt pytest httpx pyyaml
WARDROBE_DB=$PWD/.runtime/wardrobe.db \
  python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8000
python3 scripts/demo_handover.py
python3 -m pytest tests/ -q
```

这与 Dockerfile 的启动命令（`uvicorn app.main:app --host 0.0.0.0 --port 8000`）和依赖版本一致，
仅数据库路径换成本地文件（Compose 中是卷内 `/data/wardrobe.db`）。

---

## 3. 测了什么（实测证据）

### 3.1 自动化测试

```
$ python3 -m pytest tests/ -q
........................................................................ [ 98%]
.                                                                        [100%]
73 passed, 1 warning in 2.49s
```

- 原有 45 个测试（派工 API/调度器/并发）全部仍通过——新功能是纯增量挂载，未改既有路由行为；
  `services.APIError` 仅增加可选属性，错误体在无冲突时与原来逐字段一致。
- 新增 `tests/test_costume_handover.py` 28 个用例，首轮即全部通过：
  - 登记/查询：初始保管人、批量登记、未知保管人 422、重复衣标 409、批内重复 422、未知衣标 404、
    `/docs` 与 `/openapi.json` 暴露新路径；
  - 开单：多件详情、非保管人开单 409、自发自收 422、未知衣标/人员、单号重复、列表过滤与别名；
  - 题目主场景：`test_two_coexist_orders_same_tag_second_conflicts_at_signing`
    （两单开单均 201 → HO-D1 先签 201 → HO-D2 签收 409 且冲突码/版本快照/当前保管人全部断言）；
  - 回转：`test_return_to_original_keeper_old_order_still_cannot_sign`（w1→w2→w1 后版本 2，
    HO-2 仍 409，且 `current_keeper_id` 已是 w1）；
  - 批次：部分批次只转扫描件、**混批原子性**（好件+已签+单外，409 后好件仍 w1/v0、件仍 pending）、
    未登记衣标、重复签已签件、接收人不匹配、未知单；
  - 撤单：`test_cancel_sweeps_only_unsigned_and_signed_keeps_moving`（签 X 撤 Y →
    Y=cancelled/X=signed → 已签 X 由 w2 开 HO-RELAY 转给 w3；重复撤 409）、全 pending 撤单、
    操作人不符；
  - 预约：reserve 挡普通单/另一 reserve 单（`TAG_RESERVED`）、签收后释放可再开；
    先有 coexist 再 reserve 被 `TAG_OPEN_ORDER_EXISTS` 挡、撤 coexist 后可 reserve；
  - 并发：两线程并行签两张同标单 → 恰好 1×201 + 1×409，版本只 +1、流水只 1 条；
    同单同批两线程 → 同样恰好一个成功；
  - 持久化：`test_state_persists_across_database_reopen` 关闭连接后用新连接重开同一文件，
    状态、流水、重启后新开单/签收均正常。

### 3.2 实跑服务的题目指定流程（真实 HTTP，日志 `.runtime/demo-run2.log`）

- 演示脚本对运行中的 uvicorn 执行：**43 项检查全部 ✅，退出码 0**。
- 第二笔 HO-D2 在签收时的真实响应（节选）：

```json
{
  "detail": "扫描批次含 1 个冲突衣标，整批退回，未转移任何保管责任",
  "code": "BATCH_CONFLICT",
  "reasons": ["[SHAWL-DUAL] CUSTODIAN_CHANGED_AFTER_ORDER: 开单后该衣标保管责任已变动……"],
  "conflicts": [{
    "tag_id": "SHAWL-DUAL",
    "code": "CUSTODIAN_CHANGED_AFTER_ORDER",
    "current_keeper_id": "w2",
    "order_sender_id": "w1",
    "base_custody_version": 0,
    "current_custody_version": 1,
    "order_id": "HO-D2"
  }]
}
```

  即：**两张单在开单时都成功；冲突在第二个接衣人签收时爆发**，并精确指出保管人已从 w1 变为 w2。
- 「签收时混入冲突件」实测批次 `["SHAWL-MIX"(合法), "SHAWL-DONE"(本单已签), "SCARF-FOREIGN"(单外)]`：
  返回 409，冲突恰为 `SHAWL-DONE=TAG_ALREADY_SIGNED`、`SCARF-FOREIGN=TAG_NOT_IN_ORDER`；
  合法好件 `SHAWL-MIX` 未转移（仍 w1/v0、件 pending）；随后单独干净批次签收成功。
- 回转场景：HO-RET（w2→w1）签收后披肩回到 w1 但版本=2；再签 HO-D2 仍 409，
  冲突里 `current_keeper_id=w1` 而 `base=0/current=2`，证明旧单不因保管人归位而复活；流水为
  `w1→w2`、`w2→w1` 两条。
- 撤单场景：HO-CAN 含 VEST-A/VEST-B，先签 VEST-A；撤单响应 `cancelled_tags=["VEST-B"]、
  signed_tags=["VEST-A"]`；VEST-B 再签得 `ITEM_CANCELLED`；w3 对 VEST-A 开 HO-RELAY 转给 w2 成功。
- 留衣场景：HO-LOCK `reserve:true` 后，HO-LOCK2 开单即 409 `TAG_RESERVED` 且指明
  `order_id=HO-LOCK`——对照证明另一条策略下冲突发生在**开单时**。

### 3.3 重启验证（真实进程重启，非仅连接重开）

停掉 uvicorn 进程 → 不删库，用同一 `/workspace/.runtime/wardrobe.db` 重新启动 → 7 项检查全过：
披肩状态（w1/v2）与 2 条流水仍在；交接单仍 7 张；`/docs` 可访问；重启前未完成的 HO-LOCK 预约
仍挡住 HO-LOCK2（409 `TAG_RESERVED`）；重启后签收 HO-LOCK/RES-1 → 201 且保管人变 w2。

### 3.4 其他核对

- `python3 -m compileall app tests scripts` 通过；应用导入正常，OpenAPI 共 23 条路由，
  其中戏服交接 11 条（含别名）。
- `docker-compose.yml` 通过 PyYAML 解析，服务名/构建/端口/卷/环境变量结构完整；
  Dockerfile 仅 `COPY requirements.txt` + `COPY app ./app`，新模块自动入镜像，无新依赖。
- 既有测试在新增路由/错误字段后保持全绿（73 passed）。

---

## 4. 交付前改动核对

- 未做 git commit（按约定仅在用户要求时提交）。工作区即交付物；基线文件与 `HEAD` 中对应 blob
  原本一致（会话开始时索引处于「全部暂存删除 + 工作区未跟踪」的快照状态），本次改动均在工作区。
- 复核方式：可 `git archive HEAD | tar -x -C /tmp/baseline` 后与 `/workspace` 做
  `diff -ru`（排除 `.git`、`.runtime`、`__pycache__`、`.pytest_cache`）；新增文件为
  `app/costume_service.py`、`app/costume_routes.py`、`tests/test_costume_handover.py`、
  `scripts/demo_handover.py`、`DELIVERY.md`，修改文件为 `app/database.py`、`app/schemas.py`、
  `app/services.py`、`app/main.py`、`README.md`、`.gitignore`、`.dockerignore`。
- 本地验证用数据库与日志在 `.runtime/`（已 gitignore/dockerignore，不属于交付代码）。

## 5. 环境限制与待补

1. **Docker 未在本沙箱实跑**：环境中没有 `docker`/`docker-compose`/`podman` 可执行文件、
   无 `/var/run/docker.sock`，`unshare -Urn` 被拒（用户命名空间不可用）；非沙箱探测同样无 Docker。
   因此 Compose 构建/启动只做了 YAML 静态核对，运行时行为用**同版本依赖 + 同一 uvicorn 入口**
   在本机完整验证（HTTP、并发、重启）。在带 Docker 的交付/评测环境执行
   `docker compose up --build` 应直接可用；若需要，我可以在有 Docker 的环境补一次实机构建与
   `scripts/demo_handover.py`  against `localhost:8000` 的录屏/日志。
2. 未做认证鉴权与按场次授权（与基线一致的已知缺口）；生产需加登录态与服装员/管理员权限。
3. 交接单/衣标列表暂无分页与归档；量大时需补。
4. 接口路径与字段名按本仓库既有风格设计（`/rounds/{id}/...`、`receive`），并提供
   `/costumes`、`/scan`、`/sign` 别名降低与外部扫码端约定不一致的风险；若评测方有固定的
   路径/报文契约，需要按契约再做一层适配（业务内核与测试不受影响）。
5. 扫码设备/真实衣标 RFID 等硬件对接、操作审计的人员身份（目前 `operator_id` 仅撤单时可选校验）
   仍属待补。
