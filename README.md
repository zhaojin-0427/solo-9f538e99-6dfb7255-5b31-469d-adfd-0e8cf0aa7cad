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

## 目录

```
app/
  config.py      # 12 单 / 3 人等上限与 DB 路径
  database.py    # SQLite schema、WAL、连接与写事务
  scheduler.py   # 回溯调度器（强制开工 + MRV + 无解原因）
  schemas.py     # Pydantic 请求/响应模型
  services.py    # 业务规则、领单两阶段评估、时钟与完工
  main.py        # FastAPI 路由与异常映射
tests/           # 44 个测试
Dockerfile, docker-compose.yml, requirements.txt
```

## 待补事项

- 未做鉴权/多租户隔离；当前任何人都可调接口，生产需加认证与按场次授权。
- 时间均为整数秒的虚拟演出钟；未接真实时钟/自动到期，完工与钟点完全由调用方上报。
- 单实例 SQLite + 写锁串行化满足后台规模；多实例水平扩展需换 Postgres 等并改造事务。
- 求解器只返回一套可行排法，未做最优目标（如最少换手、负载均衡）；需要时可在可行解上加优化目标。
- 无分页/批量查询与历史归档接口，单据量大时需补列表过滤与归档。
- Docker 环境在当前开发机不可用，Compose 文件仅做了静态核对，未实机构建（见交付说明）。
