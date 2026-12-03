# FinBatch Workbench — 后端开发执行规格说明书

> **致开发 Agent**：请严格按照本文档在 `backend/` 目录下实现全部后端代码与测试。本文档已锁定分层边界、数据模型、算法口径、状态机、风控对账规则与 API/SSE 契约。**请勿修改 `frontend/` 目录下的任何文件。**

---

## 1. 技术栈与运行要求

- **语言与框架**：Python 3.12 + FastAPI + Uvicorn + Pydantic v2
- **数据存储**：Python 标准库 `sqlite3`（零外部服务依赖），默认数据库文件路径为 `backend/data/finbatch.db`，支持环境变量 `FINBATCH_DB_PATH` 覆盖（便于 `pytest` 使用临时库）
- **依赖清单**：`backend/requirements.txt` 固定可安装版本（建议包含 `fastapi`, `uvicorn[standard]`, `pydantic`, `pytest`, `httpx`）
- **启动方式**：在 `backend/` 目录安装 `requirements.txt` 后，以单 worker 启动。
  ```bash
  python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
  ```
- **部署边界**：一个 SQLite 文件同时只服务于一个应用进程；测试可在不同端口启动使用不同数据库的进程。数据库文件位于本地磁盘。
- **CORS**：允许 `http://localhost:5173` 与 `http://127.0.0.1:5173` 的全部方法与请求头。

---

## 2. 架构分层与依赖方向（强制约束）

```text
api/ (FastAPI 路由层)
  ├── 调用 engine/dag_analyzer.py   [纯函数：零 FastAPI、零 SQLite 依赖]
  ├── 调用 engine/risk_scanner.py   [纯函数：零 FastAPI、零 SQLite 依赖]
  ├── 调用 engine/executor.py       [调度状态机与广播器：零 FastAPI 依赖，通过存储接口持久化]
  └── 调用 storage/repository.py    [数据存储层：唯一直接操作 SQLite 的模块]
```

**严禁事项**：
- `engine/` 目录内任何文件**禁止** `import fastapi` 或 `import sqlite3`。
- `executor.py` 负责决定节点何时启动、何时跳过、如何计算实际耗时与并发控制；SQLite 的事务读写全部委托给 `storage/repository.py`。
- **落库优先于通知**：每一次节点状态变更（含 `T4` 扫描结果）和整批结束，**必须先在一个 SQLite 事务内落库并提交成功，再发布 SSE 事件**，防止前端收到「T4 成功」后查不到扫描结果。

---

## 3. 数据存储层设计（`backend/app/storage/`）

### 3.1 SQLite 表结构 DDL

1. **`meta_state`（版本与全局元信息）**
   - `key TEXT PRIMARY KEY`
   - `value TEXT NOT NULL`
   - 预置并维护两个单调递增整型版本号：
     - `data_version`：首次初始化置为 `1`；每次 `POST /api/data/init` 成功后 `+1`
     - `config_version`：首次初始化置为 `1`；每次 `PUT /api/tasks`、`POST /api/tasks/reset` 或 `POST /api/data/init` 携带 `reset_tasks=true` 成功后 `+1`

2. **`transactions`（模拟交易流水表）**
   - `tx_id TEXT PRIMARY KEY`（格式如 `TX20261203000001`）
   - `account_id TEXT NOT NULL`（格式如 `ACC-1001` ~ `ACC-1200`）
   - `tx_type TEXT NOT NULL CHECK(tx_type IN ('买入', '卖出', '转账'))`
   - `amount_cents INTEGER NOT NULL CHECK(amount_cents > 0)`（**整数分，严禁浮点**）
   - `risk_level TEXT NOT NULL CHECK(risk_level IN ('低', '中', '高'))`

3. **`task_configs`（6 个金融日终任务配置表）**
   - `task_id TEXT PRIMARY KEY`（`T1` ~ `T6`）
   - `name TEXT NOT NULL`
   - `description TEXT NOT NULL`
   - `estimated_ms INTEGER`（普通任务为正整数；`T4` 可存 `NULL`，读取时始终由 `risk_scanner.estimate_t4_ms(tx_count)` 动态计算）
   - `dependencies_json TEXT NOT NULL`（JSON 字符串数组，如 `["T2", "T3"]`）
   - `is_dynamic INTEGER NOT NULL DEFAULT 0`（仅 `T4` 为 `1`）
   - `display_order INTEGER NOT NULL`（`1` ~ `6`）

4. **`execution_runs`（批处理运行实例表）**
   - `run_id TEXT PRIMARY KEY`（UUID 或可读时间戳 ID，如 `run_20261203_213000_abcd`）
   - `status TEXT NOT NULL CHECK(status IN ('RUNNING', 'SUCCESS', 'FAILED'))`
   - `max_workers INTEGER NOT NULL`
   - `fail_task_id TEXT`（兼容单节点演练，多选或未选时为 `NULL`）
   - `fail_task_ids_json TEXT`（本轮选中的节点编号数组，旧记录从 `fail_task_id` 还原）
   - `data_version INTEGER NOT NULL`
   - `config_version INTEGER NOT NULL`
   - `tx_count INTEGER NOT NULL`
   - `serial_total_ms INTEGER NOT NULL`
   - `parallel_total_ms INTEGER NOT NULL`
   - `cpm_min_total_ms INTEGER NOT NULL`
   - `actual_total_ms INTEGER`（运行中为 `NULL`。正常收口用单调时钟统计本批历时；进程中断导致实际结束时刻未知时为 `NULL`，见 §3.2）
   - `tasks_snapshot_json TEXT NOT NULL`（冻结本次运行启动时的 6 个任务配置与动态耗时）
   - `dry_run_snapshot_json TEXT NOT NULL`（冻结本次运行对应的完整 Dry-Run 排期与关键路径）
   - `risk_scan_result_json TEXT`（初始为 `NULL`；仅当 `T4` 成功时写入完整风控结果 JSON）
   - `error_message TEXT`（整批失败原因，如节点故障摘要或服务重启中断）
   - `last_seq INTEGER NOT NULL DEFAULT 0`（本轮运行已提交事件的单调递增序号）
   - `created_at TEXT NOT NULL`
   - `started_at TEXT NOT NULL`
   - `finished_at TEXT`

5. **`execution_nodes`（运行节点明细表）**
   - `run_id TEXT NOT NULL`
   - `task_id TEXT NOT NULL`
   - `name TEXT NOT NULL`
   - `dependencies_json TEXT NOT NULL`
   - `is_dynamic INTEGER NOT NULL`
   - `status TEXT NOT NULL CHECK(status IN ('PENDING', 'RUNNING', 'SUCCESS', 'FAILED', 'SKIPPED'))`
   - `estimated_ms INTEGER NOT NULL`（`T4` 为本次冻结的动态预估耗时）
   - `planned_start_ms INTEGER NOT NULL`
   - `planned_end_ms INTEGER NOT NULL`
   - `worker_slot INTEGER NOT NULL`（预演分配的通道号，从 `1` 开始）
   - `is_critical INTEGER NOT NULL`（`0` / `1`，是否位于依赖关键路径上）
   - `actual_start_offset_ms INTEGER`（相对 `run.started_at` 的毫秒偏移；`PENDING` / `SKIPPED` 为 `NULL`）
   - `actual_end_offset_ms INTEGER`（`PENDING` / `RUNNING` / `SKIPPED` 及跨重启时中断的节点为 `NULL`）
   - `actual_ms INTEGER`（`PENDING` / `RUNNING` / `SKIPPED` 及跨重启时中断的节点为 `NULL`）
   - `scan_ms INTEGER`（仅 `T4` 成功时有值，纯读库+规则计算耗时；其他节点与未成功 `T4` 为 `NULL`）
   - `started_at TEXT`（`PENDING` / `SKIPPED` 必须为 `NULL`）
   - `finished_at TEXT`（`PENDING` / `RUNNING` / `SKIPPED` 及实际结束时刻未知的中断节点为 `NULL`）
   - `message TEXT`（失败报错信息或熔断跳过原因，如 `上游节点 T2 执行失败，已熔断跳过`）
   - `PRIMARY KEY (run_id, task_id)`

### 3.2 启动初始化与数据分布规范

- **预置 6 个任务默认配置**（完全对齐题目原文）：

| `task_id` | `name` | `estimated_ms` | `dependencies` | `is_dynamic` | `description` |
| :--- | :--- | :---: | :--- | :---: | :--- |
| `T1` | 行情数据同步 | `800` | `[]` | `false` | 模拟拉取收盘行情基准数据 |
| `T2` | 交易流水清洗 | `1200` | `["T1"]` | `false` | 模拟对日终原始流水进行格式校验与去重 |
| `T3` | 账户持仓核算 | `1500` | `["T1"]` | `false` | 模拟计算各账户最新资产与持仓分布 |
| `T4` | 高风险交易规则扫描 | 动态计算 | `["T2", "T3"]` | `true` | 真实读取模拟流水数据，筛选高风险异常交易并生成统计摘要 |
| `T5` | 资金流动性评估 | `1000` | `["T3"]` | `false` | 模拟评估整体资金敞口与流动性指标 |
| `T6` | 日终风控报表归档 | `600` | `["T4", "T5"]` | `false` | 模拟汇总风控扫描与流动性评估结果并归档 |

- **默认交易流水生成（默认 `3,000` 条，允许范围 `1,000 ~ 5,000`）**：
  - 每次生成先给账户分配风险等级，同一批数据内同一 `account_id` 的等级稳定。账户占比建议为低风险 ~65%、中风险 ~25%、高风险 ~10%。
  - 交易类型占比建议：买入 ~40%、卖出 ~35%、转账 ~25%。
  - 金额分布需分层构造，确保 **约 5% ~ 8%** 的交易命中高风险规则，且 **三种规则均有命中，并包含同时命中规则 1 和规则 2 的重叠样本**（例如高风险账户单笔 60 万~200 万元转账）。
  - 金额统一按整数分生成（建议精确到角或元对应的分，如 `100_000_00` 或带零头分如 `60_528_050`，方便验证精确对账）。
- **启动、占用与恢复**：
  1. 解析 `FINBATCH_DB_PATH` 的规范绝对路径，创建父目录，在建表和恢复前取得与该数据库绑定、进程生存期内持有的非阻塞操作系统独占锁（如针对同目录同名锁文件加 OS 文件锁）。第二个服务进程获取失败即输出原因并退出，不改库。进程被强杀后 OS 自动释放锁；锁文件是否存在不能用于判定所有者是否存活。写入型 API 共用的进程内锁见 §4.5。
  2. 在事务中初始化表、空任务模板、空流水和对应版本；首次版本均为 `1`。正常重启保留已保存数据、版本和历史。恢复完成后才对外报告 `initialized=true`。
  3. 对遗留 `RUNNING` 逐批在同一事务收口。若六个节点均已终态，六个成功则恢复为 `SUCCESS`，已有失败或跳过则恢复为 `FAILED`；保留节点和已成功的 T4 结果。优先采用已记录的最晚节点结束时刻和最大结束偏移作为批次结束时刻及总耗时；没有可靠的结束记录时，总耗时为 `null`。
  4. 若还有未终态节点，整批为 `FAILED`，`error_message` 标明「服务重启导致运行中断」。执行中的节点转为 `FAILED` 并记录重启原因，保留开始时间和开始偏移；未知的结束时间、结束偏移、实际耗时和扫描耗时均为 `null`。未派发节点转为 `SKIPPED`，所有实际时间字段为 `null`。已终态节点完整保留。此时 `run.finished_at` 为恢复确认时刻，`actual_total_ms=null`，停机时间不计入运行时长。
  5. 每条恢复产生的节点变更以及批次收口各占一个连续 `seq`，同事务更新 `last_seq`。已终态的批次跳过恢复，重复启动不会再改动这些记录。

---

## 4. 核心算法与业务逻辑规范（`backend/app/engine/`）

### 4.1 `T4` 动态预估耗时公式（`risk_scanner.py`）

```python
def estimate_t4_ms(tx_count: int) -> int:
    return max(400, round(300 + tx_count * 0.4))
```

- 关键校验点：
  - `1,000` 条 → `700 ms`
  - `1,750` 条 → `1,000 ms`（与 `T5` 完全相等，用于验证**双关键路径并列**）
  - `3,000` 条（默认）→ `1,500 ms`（默认串行 `6,600 ms`，默认依赖关键路径 `T1 → T3 → T4 → T6 = 4,400 ms`）
  - `5,000` 条 → `2,300 ms`
- 同时向前端返回人类可读公式说明，如：`"max(400, round(300 + 3000 × 0.4)) = 1500 ms"`。

### 4.2 环检测与合法性校验（`dag_analyzer.py`）

同一套校验函数被 `PUT /api/tasks`、`POST /api/dag/dry-run`、`POST /api/dag/execute` 共用：

1. **基础校验**：
   - 任务集合必须包含且仅包含 `T1 ~ T6`（不允许缺失或重名）；
   - 每个依赖 ID 必须属于当前任务集合（否则报 `INVALID_DEPENDENCY`）；
   - 依赖列表去重；
   - 非动态任务（`T1, T2, T3, T5, T6`）的 `estimated_ms` 必须为 `[100, 10000]` 之间的整数（否则报 `INVALID_DURATION`）；
   - **`T4` 的 `dependencies` 允许修改，但 `estimated_ms` 由公式动态生成、前端只读**（`PUT /api/tasks` 与 Dry-Run 草稿都允许省略该值、传 `null` 或整数，任何传入整数都被忽略，始终取 `estimate_t4_ms(tx_count)`）。
2. **环检测（三色 DFS，覆盖自环、局部小环、跨层长环）**：
   - 注意区分 **依赖边** 与 **执行边**：若 `T1` 的 `dependencies` 包含 `T6`，表示 **「T1 依赖 T6」**（执行方向为 `T6 → T1`）。
   - 检测到环时抛出 `CycleDetectedError`，必须构造：
     - `dependency_chain`: 按 **依赖方向** 闭合的节点数组，例如 `["T1", "T6", "T4", "T2", "T1"]`；
     - `cycle_nodes`: 成环节点去重列表，如 `["T1", "T6", "T4", "T2"]`；
     - `cycle_edges`: 按 **执行方向 `[upstream, downstream]`** 排列的成环边列表，便于前端直接高亮拓扑图箭头，如 `[["T6", "T1"], ["T4", "T6"], ["T2", "T4"], ["T1", "T2"]]`；
     - `message`: 明确写明依赖方向的友好中文文案，例如：
       `检测到循环依赖：T1 依赖 T6 → T6 依赖 T4 → T4 依赖 T2 → T2 依赖 T1`（自环则写：`检测到循环依赖：T1 依赖 T1`）。

### 4.3 依赖关键路径（CPM）与有并发上限的排期（`dag_analyzer.py`）

**必须严格区分两个独立概念并返回独立字段**：

1. **串行总耗时**：
   - `serial_total_ms = sum(task.estimated_ms for task in tasks)`
2. **无并发限制的依赖关键路径（CPM）**：
   - 正向拓扑 DP 计算每个节点的最早开始 `ES[u]` 和最早完成 `EF[u] = ES[u] + dur[u]`：
     - `ES[u] = 0`（无前置）或 `max(EF[p] for p in deps[u])`
   - `cpm_min_total_ms = max(EF[u] for u in all_nodes)`
   - 反向拓扑 DP 计算每个节点的最晚完成 `LF[u]` 和最晚开始 `LS[u] = LF[u] - dur[u]`：
     - `LF[u] = cpm_min_total_ms`（无后继）或 `min(LS[s] for s in succs[u])`
   - 节点 `u` 位于关键路径上当且仅当 `ES[u] == LS[u]`（松弛时间 `slack == 0`）；
   - 执行边 `(u, v)` 位于关键路径上当且仅当 `u`、`v` 均关键且 `EF[u] == ES[v]`；
   - **支持并列关键路径**：枚举所有从关键源节点（`ES[u] == 0` 且关键）沿关键边到达关键汇节点（`EF[v] == cpm_min_total_ms` 且关键）的完整路径，按字典序排序后输出为 `critical_paths: list[list[str]]`，同时输出去重并集 `critical_nodes` 和 `critical_edges: list[list[str]]`（`[upstream, downstream]`）。
   - 同时计算每个节点到终点的最长路径长度 `longest_to_end_ms[u] = dur[u] + (0 if no succs else max(longest_to_end_ms[s] for s in succs[u]))`，供统一优先级排序使用。
3. **统一就绪任务排序规则（Dry-Run 与 Execution 共用同一个函数！）**：
   - 排序键：`(-longest_to_end_ms[task_id], task_id)`（关键剩余路径越长越优先；相同时按 `task_id` 字典序升序，如 `T4` 先于 `T5`）。
4. **受 `max_workers` 约束的离散事件排期模拟**：
   - 维护可用通道集合 `free_slots = {1, 2, ..., max_workers}`（每次取最小空闲 `worker_slot`）、当前仿真时间 `now = 0`、运行中集合 `running`、已就绪集合 `ready`。
   - 当 `ready` 非空且 `free_slots` 非空时，按统一排序键弹出最优任务，分配最小 `worker_slot`，记录 `planned_start_ms = now`、`planned_end_ms = now + estimated_ms`。
   - 无可派发任务时，推进 `now` 至 `running` 中最早结束任务的 `planned_end_ms`，结算所有在该时刻结束的任务，释放 `worker_slot`，将所有前置已完成的后继加入 `ready`。
   - 全部结束后：
     - `parallel_total_ms = max(item.planned_end_ms)`
     - `saved_ms = serial_total_ms - parallel_total_ms`
     - `speedup_ratio = round(serial_total_ms / parallel_total_ms, 2)`
   - **必须满足的不变量**：
     - `max_workers == 1` 时，`parallel_total_ms == serial_total_ms`，而 `cpm_min_total_ms` 依然保持依赖图理论最短值（如 `3,000` 条流水时 `parallel_total_ms = 6600`、`cpm_min_total_ms = 4400`）。

### 4.4 `T4` 真实风控扫描与对账口径（`risk_scanner.py`）

输入：`transactions: list[TransactionRecord]`（纯内存结构，便于单测直接喂手写流水）。

**3 条固定风控规则（金额单位：整数分）**：

| `rule_code` | `rule_name` | 命中条件 |
| :--- | :--- | :--- |
| `HIGH_RISK_LARGE_TX` | 高危账户大额交易 | `risk_level == '高'` 且 `amount_cents >= 10_000_000`（≥ 10 万元） |
| `SUPER_LARGE_TRANSFER` | 单笔超大额转账 | `tx_type == '转账'` 且 `amount_cents >= 50_000_000`（≥ 50 万元） |
| `MEDIUM_RISK_ABNORMAL` | 中危账户异常大额 | `risk_level == '中'` 且 `amount_cents >= 30_000_000`（≥ 30 万元） |

**严格对账规则（单测必验）**：
- 一笔交易同时命中多条规则时（例如高风险账户 `60_000_000` 分转账同时命中规则 1 和规则 2）：
  - `flagged_count` 只计 **1 笔**；
  - `flagged_total_amount_cents` 只累加 **`60_000_000` 分一次**；
  - `rule_hit_counts` 中，`HIGH_RISK_LARGE_TX` 与 `SUPER_LARGE_TRANSFER` 各 **+1**（因此 `sum(rule_hit_counts.values()) >= flagged_count`）；
  - 该交易的 `hit_rules` 列表按规则定义顺序包含全部命中的 `rule_code`。
- `flagged_rate`：`0.0`（当 `total_scanned == 0`）否则 `round(flagged_count / total_scanned, 4)`。
- `by_risk_level`（`{"低": n1, "中": n2, "高": n3}`）与 `by_tx_type`（`{"买入": m1, "卖出": m2, "转账": m3}`）均基于**去重后的命中交易**统计，各项之和**严格等于** `flagged_count`。
- 由三条规则可推得，`by_risk_level["高"] == rule_hit_counts["HIGH_RISK_LARGE_TX"]`，`by_risk_level["中"] == rule_hit_counts["MEDIUM_RISK_ABNORMAL"]`，低风险命中交易全是达到规则 2 的转账。
- `top_anomalies`：全部命中交易按 `(-amount_cents, tx_id)` 排序，取前 `50` 条。

### 4.5 异步并发执行器、故障熔断与有序事件流（`executor.py`）

1. **单运行原子锁（防止双开 & 并发篡改）**：
   - 同一服务实例的协调器持有 `asyncio.Lock` 和 `active_run_id`。四个写入口 `execute`、`data/init`、`PUT /tasks`、`tasks/reset` 共用此锁，持锁范围从检查活动运行开始，直到各自的 SQLite 事务提交或回滚。不得先检查空闲、释放锁后再提交写入。
   - 启动时先检查活动运行（存在即 `409 RUN_IN_PROGRESS`），再按 §5.2 校验绑定预演的标识或直接启动的可选版本。用同一份一致的输入生成排期，并在同一事务写入运行记录及六个 `PENDING` 节点。提交后在释放协调锁前设置活动 ID、安排后台调度。启动调度失败须收口已创建的记录并释放活动 ID。
   - 数据/配置修改先取得协调锁并检查活动运行，存在即 `409 RUN_IN_PROGRESS`，在任何修改前返回当前 `active_run_id`。运行的任务函数仅访问冻结的任务参数与本轮数据；操作通过 API 变更流水和任务。锁不跨越整个批次运行或单个节点的等待。

2. **节点状态机与精确字段约束**：
   - 合法流转：
     - `PENDING → RUNNING → SUCCESS`
     - `PENDING → RUNNING → FAILED`
     - `PENDING → SKIPPED`（**熔断跳过不经过 `RUNNING`**）
   - 跳过节点的 `started_at`、`finished_at`、`actual_start_offset_ms`、`actual_end_offset_ms`、`actual_ms`、`scan_ms` 全为空。因上游失败跳过时，`message` 写明失败节点 ID；服务重启导致未派发时，写明实际中断原因，见 §3.2。

3. **节点执行逻辑（确定性）**：
   - 就绪条件：节点状态为 `PENDING` 且所有前置依赖状态均为 `SUCCESS`。每次节点完成便填空闲槽，不等待同层其他任务结束。就绪排序与 Dry-Run 共用 `(-longest_to_end_ms[task_id], task_id)`。
   - **普通模拟节点（`T1, T2, T3, T5, T6`）**：
     - 正常：`await asyncio.sleep(estimated_ms / 1000.0)` → 标记 `SUCCESS`。
     - 若本节点在故障演练的选中列表中，等待 `round(estimated_ms * 0.6)` ms 后标记 `FAILED`，`message = f"模拟执行失败：节点 {task_id} 触发故障熔断演练"`。
   - **`T4` 真实扫描节点**：
     - 若 T4 在故障演练的选中列表中，等待 `round(estimated_ms * 0.6)` ms 后标记 `FAILED`，`risk_scan_result` 保持 `NULL`，其下游（如 `T6`）跳过。
     - 正常执行（**确定性补时**）：
       1. 记录开始单调时钟 `t0`；
       2. 由存储层在线程内建立并关闭本次只读连接，读取全部交易流水并交由 `risk_scanner.scan_transactions(txs)` 统计。读库和计算可一并交给 `asyncio.to_thread`。记录这段工作的实际耗时 `scan_ms`（四舍五入至毫秒，最低显示 1 ms）；
       3. 以同一单调时钟计时，若距离 `t0 + estimated_ms / 1000` 尚有余量，则异步等待至该时刻；扫描超时直接完成。补时依据实际时钟，不使用已舍入的显示值；
       4. 计算总耗时 `actual_ms = max(scan_ms, round((monotonic() - t0) * 1000))`；
       5. **在同一个 SQLite 事务中**写入 `T4` 终态（`SUCCESS`, `actual_ms`, `scan_ms`）+ `execution_runs.risk_scan_result_json` + 自增 `last_seq`，提交后再广播 `node_updated` 事件。

4. **单点故障熔断与整批结束判定**：
   - 节点函数或 T4 读库、扫描抛出的任务级异常，与故障注入进入同一失败分支。记录任务 ID 和可读原因、事务提交失败节点及级联跳过，继续独立分支；T4 失败时不写入扫描结果。后台任务必须消费执行异常。持久化提交失败时回滚，不发布未落库状态；无法确认最终状态时停止派发并报告服务故障，保留该轮记录供持锁恢复。
   - 任意节点变为 `FAILED` 时，立即沿执行图 BFS/DFS 找出所有**直接和间接下游**中当前仍为 `PENDING` 的节点（按 `task_id` 升序排列），**与该 `FAILED` 节点在同一个 SQLite 事务中原子更新为 `SKIPPED`**，为每条状态变更分配递增 `seq` 并更新 `execution_runs.last_seq`，提交后按 `seq` 顺序逐条广播。
   - 存在未终态的独立分支时，`run.status` 保持 `RUNNING`，调度循环继续推进其他可运行节点（如 T2 失败后的 `T3`、`T5`）。
   - **整批结束判定**：当且仅当 **全部 6 个节点均进入终态（`SUCCESS` / `FAILED` / `SKIPPED`）** 时：
     - 若全部为 `SUCCESS` → `run.status = 'SUCCESS'`；
     - 若存在任意 `FAILED` → `run.status = 'FAILED'`，`error_message` 汇总失败节点与跳过节点数量（例如 `"节点 T2 执行失败，已熔断跳过下游 2 个节点（T4, T6）"`）。
     - **注意结果归属**：若 `T4` 已 `SUCCESS` 但后续 `T6` 模拟失败，`run.status` 为 `FAILED`，但 `run.risk_scan_result_json` **保持有效且可读**。
     - 使最后一个未终态节点结束的那次事务同时写入节点变更（含级联跳过、T4 成功结果）、整批终态、`actual_total_ms`、`finished_at` 和全部序号。先分配各 `node_updated` 的序号，最后分配 `run_finished`。成功提交后释放本轮活动 ID，再按序发布；同一 `run_id` 只收口一次。

5. **SSE 零缝隙订阅与恢复协议（`EventBroker`）**：
   - 每个 `run_id` 有独立订阅队列。协调器按运行串行处理状态转换：分配连续序号、提交 SQLite 事务、将本事务的事件按序放入各订阅队列，然后才能发布下一次转换。初始待执行节点和快照不占事件序号。网络发送在锁外进行，慢订阅不阻塞调度。
   - 客户端连接 `GET /api/dag/runs/{run_id}/events` 时，**严格按以下顺序执行**：
     1. 先向 `broker` 注册一个新的 `asyncio.Queue`；
     2. 再由仓储在**同一个 SQLite 读事务**内读取运行行、六个节点、`risk_scan_result` 和 `last_seq`，构造自洽的 `snapshot`；HTTP 查询快照和 `latest`（包括选择目标运行）遵守相同规则；
     3. 立即发送 `event: snapshot`（`id: {snapshot.last_seq}`, `data: JSON(snapshot)`）；
     4. 若 `snapshot.status in ('SUCCESS', 'FAILED')`，直接注销队列并结束响应流；
     5. 否则循环从队列取事件（带 15 秒超时发 `: heartbeat\n\n` 保活）：
        - 将游标设为首帧的 `snapshot.last_seq`。丢弃 `seq <= 游标`；只发送下一连续序号，发送后推进游标。若发现跳号，用新的事务一致完整快照覆盖并重设游标，再继续。终态快照直接结束响应。
        - 收到 `run_finished` 后发完关闭；断连、异常和终态都注销订阅。重连以新完整首帧恢复，不依赖进程内历史重放。

---

## 5. RESTful API 与 SSE 契约

### 5.1 统一错误响应结构

路径存在时，请求体解析或参数校验失败统一映射为 `400 INVALID_PARAMETER`，基础校验中有更具体业务码的使用该码。所有 `4xx` / `5xx` 业务错误统一返回：

```json
{
  "code": "CYCLE_DETECTED",
  "message": "检测到循环依赖：T1 依赖 T6 → T6 依赖 T4 → T4 依赖 T2 → T2 依赖 T1",
  "details": {
    "dependency_chain": ["T1", "T6", "T4", "T2", "T1"],
    "cycle_nodes": ["T1", "T6", "T4", "T2"],
    "cycle_edges": [["T6","T1"], ["T4","T6"], ["T2","T4"], ["T1","T2"]]
  }
}
```

**标准错误码表**：

| HTTP 状态码 | `code` | 触发场景 | `details` 必填字段 |
| :---: | :--- | :--- | :--- |
| `400` | `CYCLE_DETECTED` | 依赖图存在环 | `dependency_chain`, `cycle_nodes`, `cycle_edges` |
| `400` | `INVALID_DEPENDENCY` | 引用了不存在的任务 ID | `task_id`, `invalid_dependencies` |
| `400` | `INVALID_DURATION` | 耗时超出 `[100, 10000]` | `task_id`, `estimated_ms` |
| `400` | `INVALID_PARAMETER` | 任务集合不完整或重复、请求结构错误、`max_workers`、`count`、`fail_task_id` 或预演绑定参数非法 | `field`, `reason` |
| `404` | `RUN_NOT_FOUND` | 查询不存在的 `run_id` | `run_id` |
| `409` | `RUN_IN_PROGRESS` | 运行中重复启动或尝试修改数据/配置 | `active_run_id` |
| `409` | `STALE_VERSION` | 请求使用的已保存版本过期 | `expected_data_version`, `current_data_version`, `expected_config_version`, `current_config_version`（未传的预期版本为 `null`） |
| `409` | `PLAN_MISMATCH` | 绑定预演的并发数与启动时不同 | `planned_max_workers`, `requested_max_workers` |

---

### 5.2 接口详细定义

#### ① `GET /api/health`
返回服务健康状态、当前版本与是否有活跃运行：
```json
{
  "status": "ok",
  "initialized": true,
  "data_version": 1,
  "config_version": 1,
  "active_run_id": null
}
```

#### ② `POST /api/data/init`
重新生成模拟交易流水（运行中返回 `409 RUN_IN_PROGRESS`）。
- 请求体：
```json
{
  "count": 3000,
  "reset_tasks": false,
  "seed": null
}
```
  - `count`：`1000 <= count <= 5000`，默认 `3000`；同一条数与整数 `seed` 再次生成时，数据分布可复现。
  - `reset_tasks=false`（默认）仅替换流水并将 `data_version` 递增一次；`true` 同时恢复六个默认任务并将两个版本各递增一次。流水替换、任务重置、版本更新共用一个写事务，失败全部回滚；历史运行、扫描摘要及异常明细始终保留。
- 响应体（`200`）：返回与 `GET /api/data/summary` 一致的数据概览。

#### ③ `GET /api/data/summary`
```json
{
  "data_version": 1,
  "config_version": 1,
  "tx_count": 3000,
  "by_risk_level": { "低": 1950, "中": 750, "高": 300 },
  "by_tx_type": { "买入": 1200, "卖出": 1050, "转账": 750 },
  "t4_estimated_ms": 1500,
  "t4_estimate_formula": "max(400, round(300 + 3000 × 0.4)) = 1500 ms"
}
```

#### ④ `GET /api/tasks`
实际按 `task_id` 顺序返回 T1–T6，以下仅节录 T1、T4。
```json
{
  "config_version": 1,
  "data_version": 1,
  "tx_count": 3000,
  "tasks": [
    {
      "task_id": "T1",
      "name": "行情数据同步",
      "description": "模拟拉取收盘行情基准数据",
      "estimated_ms": 800,
      "dependencies": [],
      "is_dynamic": false
    },
    {
      "task_id": "T4",
      "name": "高风险交易规则扫描",
      "description": "真实读取模拟流水数据，筛选高风险异常交易并生成统计摘要",
      "estimated_ms": 1500,
      "dependencies": ["T2", "T3"],
      "is_dynamic": true
    }
  ]
}
```

#### ⑤ `PUT /api/tasks`
批量保存任务依赖与预估耗时（运行中返回 `409`；校验失败或有环返回 `400` 且**不覆盖已保存配置**；成功后 `config_version + 1`）。
- 请求体：
```json
{
  "tasks": [
    { "task_id": "T1", "estimated_ms": 800, "dependencies": [] },
    { "task_id": "T2", "estimated_ms": 1200, "dependencies": ["T1"] },
    { "task_id": "T3", "estimated_ms": 1500, "dependencies": ["T1"] },
    { "task_id": "T4", "estimated_ms": null, "dependencies": ["T2", "T3"] },
    { "task_id": "T5", "estimated_ms": 1000, "dependencies": ["T3"] },
    { "task_id": "T6", "estimated_ms": 600, "dependencies": ["T4", "T5"] }
  ]
}
```
  - `T4.estimated_ms` 允许省略、传 `null` 或整数；忽略传入的整数，始终按公式计算。
- 响应体（`200`）：同 `GET /api/tasks`（含更新后的 `config_version`）。写入六个节点及递增版本共用一个事务。

#### ⑥ `POST /api/tasks/reset`
恢复题目默认 `T1~T6` 配置（运行中返回 `409`；成功后 `config_version + 1`）。响应体同 `GET /api/tasks`。

#### ⑦ `POST /api/dag/dry-run`
调度预演（支持传入尚未保存的前端草稿 `tasks`；传入草稿时**不修改数据库**；有环时返回 `400 CYCLE_DETECTED`）。
- 请求体：
```json
{
  "max_workers": 2,
  "tasks": null
}
```
  - `max_workers`：`1 <= max_workers <= 6`，默认 `2`。实际 `schedule` 按 `(planned_start_ms, worker_slot)` 稳定排序并返回六项，下例节录一项。
  - `tasks` 省略或为 `null` 时，以已保存配置评估；传完整六任务数组时评估草稿，不落库。仓储在一次读事务内读取版本、流水量和任务配置，排期基于该不可变输入计算。
  - 保存态预演返回 `plan_key = v1:<data_version>:<config_version>:<max_workers>`（各数为十进制整数），草稿返回 `is_draft=true, plan_key=null`。若要执行草稿内容，先 `PUT /api/tasks`，再按保存态重新预演，使用新键启动。故障注入只影响执行，不进入排期标识。
- 响应体（`200`）：
```json
{
  "is_draft": false,
  "plan_key": "v1:1:1:2",
  "data_version": 1,
  "config_version": 1,
  "tx_count": 3000,
  "max_workers": 2,
  "serial_total_ms": 6600,
  "parallel_total_ms": 4400,
  "cpm_min_total_ms": 4400,
  "saved_ms": 2200,
  "speedup_ratio": 1.5,
  "critical_paths": [["T1", "T3", "T4", "T6"]],
  "critical_nodes": ["T1", "T3", "T4", "T6"],
  "critical_edges": [["T1", "T3"], ["T3", "T4"], ["T4", "T6"]],
  "schedule": [
    {
      "task_id": "T1",
      "name": "行情数据同步",
      "dependencies": [],
      "is_dynamic": false,
      "estimated_ms": 800,
      "planned_start_ms": 0,
      "planned_end_ms": 800,
      "worker_slot": 1,
      "is_critical": true
    }
  ]
}
```

#### ⑧ `POST /api/dag/execute`
原子启动一次异步批处理运行（始终基于**已保存配置 + 当前流水数据**执行，并校验版本）。
- 请求体：
```json
{
  "max_workers": 2,
  "fail_task_id": null,
  "expected_data_version": 1,
  "expected_config_version": 1,
  "plan_key": "v1:1:1:2"
}
```
  - `fail_task_id`：`null` 或 `"T1"` ~ `"T6"`。
  - 多节点演练可传 `fail_task_ids` 数组，例如 `["T2", "T3"]`。空数组表示正常运行，重复编号只生效一次。若同时传入非空的 `fail_task_id`，数组去重后须只含该节点。每个已选且实际调度到的节点触发故障，被上游故障阻断的节点记为 `SKIPPED`。
  - **直接启动**：省略 `plan_key`，用当前已保存配置和请求的 `max_workers` 排期并运行。可以省略一个或两个 `expected_*`；传入哪个就严格比较哪个，过期返回 `409 STALE_VERSION`。直接启动不承诺复现此前的预演。请求不接受 `tasks` 草稿。
  - **按已保存预演启动**：传回非空 `plan_key` 和该预演的两个 `expected_*`。显式 `plan_key:null`、标识格式非法、缺少绑定所需版本、或键中的版本与请求声明互相矛盾，均为 `400 INVALID_PARAMETER`。在协调锁内先比对当前两版本，任一过期返回 `409 STALE_VERSION`；再比对键内并发数与执行请求的有效 `max_workers`（默认 2），不同返回 `409 PLAN_MISMATCH`。任何拒绝都不会新增运行或占用活动名额。
  - 两个版本、流水条数、任务配置和动态估时使用同一事务视图；同一输入复用相同排期算法。
- 响应体（`202 Accepted`）：返回新建运行的完整 `RunDetail` 初始快照（`status: "RUNNING"`, `last_seq: 0`）。

#### ⑨ `GET /api/dag/runs/latest` & `GET /api/dag/runs/{run_id}`
- `GET /api/dag/runs/latest`：响应固定为 `{ "run": RunDetail }` 或 `{ "run": null }`。优先取活动运行，否则按创建顺序取最新一条；未有历史时返回空包装。
- `GET /api/dag/runs/{run_id}`：返回 `{ "run": RunDetail }`（不存在则 `404 RUN_NOT_FOUND`）。

**`RunDetail` 字段示例**（`nodes` 仅节录 T4；实际响应始终返回六个节点）：
```json
{
  "run_id": "run_20261203_213000_a1b2c3",
  "status": "RUNNING",
  "max_workers": 2,
  "fail_task_id": "T2",
  "fail_task_ids": ["T2"],
  "data_version": 1,
  "config_version": 1,
  "tx_count": 3000,
  "serial_total_ms": 6600,
  "parallel_total_ms": 4400,
  "cpm_min_total_ms": 4400,
  "actual_total_ms": null,
  "critical_paths": [["T1", "T3", "T4", "T6"]],
  "critical_nodes": ["T1", "T3", "T4", "T6"],
  "critical_edges": [["T1", "T3"], ["T3", "T4"], ["T4", "T6"]],
  "error_message": null,
  "last_seq": 7,
  "created_at": "2026-12-03T13:30:00.000Z",
  "started_at": "2026-12-03T13:30:00.005Z",
  "finished_at": null,
  "nodes": [
    {
      "task_id": "T4",
      "name": "高风险交易规则扫描",
      "dependencies": ["T2", "T3"],
      "is_dynamic": true,
      "status": "SKIPPED",
      "estimated_ms": 1500,
      "planned_start_ms": 2300,
      "planned_end_ms": 3800,
      "worker_slot": 1,
      "is_critical": true,
      "actual_start_offset_ms": null,
      "actual_end_offset_ms": null,
      "actual_ms": null,
      "scan_ms": null,
      "started_at": null,
      "finished_at": null,
      "message": "上游节点 T2 执行失败，已熔断跳过"
    }
  ],
  "risk_scan_result": null
}
```

**`risk_scan_result` 非空结构**：以下使用独立验收用例 `TC-D01` 的七笔固定输入；`scan_ms` 为示意实测值。`total_scanned` 取实际读到的流水数。
```json
{
  "total_scanned": 7,
  "flagged_count": 4,
  "flagged_rate": 0.5714,
  "flagged_total_amount_cents": 150000000,
  "scan_ms": 14,
  "rule_definitions": [
    { "rule_code": "HIGH_RISK_LARGE_TX", "rule_name": "高危账户大额交易", "threshold_desc": "高风险账户且金额 ≥ ¥100,000" },
    { "rule_code": "SUPER_LARGE_TRANSFER", "rule_name": "单笔超大额转账", "threshold_desc": "转账类型且金额 ≥ ¥500,000" },
    { "rule_code": "MEDIUM_RISK_ABNORMAL", "rule_name": "中危账户异常大额", "threshold_desc": "中风险账户且金额 ≥ ¥300,000" }
  ],
  "rule_hit_counts": {
    "HIGH_RISK_LARGE_TX": 2,
    "SUPER_LARGE_TRANSFER": 2,
    "MEDIUM_RISK_ABNORMAL": 1
  },
  "by_risk_level": { "低": 1, "中": 1, "高": 2 },
  "by_tx_type": { "买入": 2, "卖出": 0, "转账": 2 },
  "top_anomalies": [
    { "tx_id": "TX-01", "account_id": "ACC-01", "tx_type": "转账", "amount_cents": 60000000, "risk_level": "高", "hit_rules": ["HIGH_RISK_LARGE_TX", "SUPER_LARGE_TRANSFER"] },
    { "tx_id": "TX-06", "account_id": "ACC-06", "tx_type": "转账", "amount_cents": 50000000, "risk_level": "低", "hit_rules": ["SUPER_LARGE_TRANSFER"] },
    { "tx_id": "TX-04", "account_id": "ACC-04", "tx_type": "买入", "amount_cents": 30000000, "risk_level": "中", "hit_rules": ["MEDIUM_RISK_ABNORMAL"] },
    { "tx_id": "TX-02", "account_id": "ACC-02", "tx_type": "买入", "amount_cents": 10000000, "risk_level": "高", "hit_rules": ["HIGH_RISK_LARGE_TX"] }
  ]
}
```

#### ⑩ `GET /api/dag/runs/{run_id}/events`（SSE，`Content-Type: text/event-stream`）
- 响应头：`Cache-Control: no-cache`, `Connection: keep-alive`, `X-Accel-Buffering: no`。
- 三种事件：
  1. `event: snapshot`（建连首帧必发）：`id: <last_seq>`，`data: <RunDetail JSON>`
  2. `event: node_updated`：`id: <seq>`，`data`:
     ```json
     {
       "seq": 5,
       "run_id": "run_...",
       "node": { "task_id": "T2", "status": "FAILED" }
     }
     ```
     上例节录节点字段，实际 `node` 是完整节点快照。仅 T4 成功的增量携带非空 `risk_scan_result`；普通增量省略该键，订阅端保留原值。新首帧的 `risk_scan_result` 是本轮完整权威值，包括 `null`。
  3. `event: run_finished`：`id: <seq>`，`data`:
     ```json
     {
       "seq": 11,
       "run_id": "run_...",
       "status": "FAILED",
       "actual_total_ms": 3320,
       "finished_at": "2026-12-03T13:30:03.325Z",
       "error_message": "节点 T2 执行失败，已熔断跳过下游 2 个节点（T4, T6）"
     }
     ```

---

## 6. 必须通过的自动化测试矩阵（`backend/tests/`）

交付时运行项目根目录的独立验收套件 `tests/test_backend_acceptance.py`，并在 `backend/tests/` 补充以下模块和竞争窗口测试。对于时序竞争使用可控屏障或故障注入，保留实际事务和事件订阅路径。

1. **`test_dag_analyzer.py`（纯算法单测）**
   - 默认 `3,000` 条流水、`max_workers=2`：`serial=6600`, `parallel=4400`, `cpm=4400`, `critical_paths=[["T1","T3","T4","T6"]]`。
   - 默认 `3,000` 条流水、`max_workers=1`：`serial=6600`, `parallel=6600`, `cpm=4400`（验证排期与 CPM 分离）。
   - `1,750` 条流水（`T4=1000ms` 等于 `T5=1000ms`）：返回两条并列关键路径 `[["T1","T3","T4","T6"], ["T1","T3","T5","T6"]]`，`critical_nodes` 含 `T4` 和 `T5`，且同优先级排期稳定选 `T4` 先于 `T5`。
   - 环检测：自环（`T1→T1`）、两节点环（`T2↔T3`）、跨层环（`T1` 依赖 `T6`）均抛 `CycleDetectedError`，`dependency_chain` 与 `cycle_edges` 方向正确、报错文案清晰。
   - 非法依赖 ID、超范围耗时拦截。
   - 保留默认 3,000 条及各耗时，清空六个任务的全部依赖，`max_workers=2`：`serial=6600`、`cpm=1500`、`parallel=3300`。单槽区间不重叠，预演首批为 T3、T4。
   - 默认图仅把 T3 改为 300 ms，并发 2。T1 在 800 ms 完成，T3 在 1,100 ms 完成，T5 随即开始，此时 T2 预计到 2,000 ms 才结束。

2. **`test_risk_scanner.py`（纯风控计算与对账单测）**
   - 使用手写小样本流水，重点验证：**一笔高风险账户 `60_000_000` 分转账同时命中规则 1 与规则 2** 时：
     - `flagged_count == 1`；
     - `flagged_total_amount_cents == 60_000_000`；
     - `rule_hit_counts["HIGH_RISK_LARGE_TX"] == 1` 且 `rule_hit_counts["SUPER_LARGE_TRANSFER"] == 1`；
     - `by_risk_level` 与 `by_tx_type` 之和均等于 `flagged_count`。
   - 边界值测试：`9_999_999` 分不命中、`10_000_000` 分命中；空流水列表返回 `flagged_rate == 0.0`。

3. **`test_executor.py`（状态机、熔断、确定性补时与持久化单测）**
   - 实跑上述六个独立节点，用实际状态变化验证双槽峰值为 2；默认图缩短 T3 至 300 ms 时，T5 在 T2 仍运行时启动。
   - 正常跑通：6 节点全部 `SUCCESS`，`T4` 的 `scan_ms > 0`、`actual_ms >= estimated_ms`（若扫描快于预估），且 `risk_scan_result` 已落库。
   - 指定 `T2` 失败：`T2 = FAILED`，`T4`/`T6 = SKIPPED` 且 `started_at/finished_at/actual_ms` 均为 `None`；`T3`/`T5 = SUCCESS`；`T2` 失败瞬间 `run.status` 仍为 `RUNNING`，直到 `T3`/`T5` 全部完成后整批才变为 `FAILED`；`risk_scan_result` 为 `None`。
   - 指定 `T6` 失败：`T4` 已成功，整批最终 `FAILED`，但 `risk_scan_result` 依然完整保留不为 `None`。
   - 落库优先于通知：验证收到 `T4` 的 `SUCCESS` 事件回调时，立即从 SQLite 查询已可读到完整的 `risk_scan_result`。
   - 将真实扫描函数替换为抛出异常的任务，保留实际执行器和仓储：T4 失败、T6 跳过、T5 成功，扫描结果为 `null`，下一批能启动。
   - 运行提交最后一次节点转换时制造事务失败，确认该节点终态与整批终态同成同败；回滚不发成功事件。
   - 恢复覆盖两种遗留记录：六节点均已成功、批次仍运行中，应恢复为 `SUCCESS`；仅部分任务完成时重启，应按 §3.2 记录中断与未知耗时，并允许下一轮启动。再次重启不修改已收口记录和序号。

4. **`test_api_integration.py`（REST + SSE 端到端集成测试）**
   - 自动初始化检查（`/api/health`, `/api/data/summary`, `/api/tasks`）。
   - 草稿环检测：`POST /api/dag/dry-run` 传 `T1` 依赖 `T6` 草稿 → 返回 `400 CYCLE_DETECTED`，随后 `GET /api/tasks` 仍为合法默认配置。
   - 版本校验：`POST /api/data/init` 改变 `data_version` 后，用旧版本调 `POST /api/dag/execute` → 返回 `409 STALE_VERSION`。
   - 并发防重与运行期锁定：运行中并发发起第二次 `execute` 返回 `409 RUN_IN_PROGRESS`（带 `active_run_id`）；运行中调 `PUT /api/tasks` 和 `POST /api/data/init` 均返回 `409 RUN_IN_PROGRESS`。
   - 绑定已保存预演：改变版本返回 `409 STALE_VERSION`；仅改变并发数返回 `409 PLAN_MISMATCH`；显式空键或绑定缺版本返回 `400 INVALID_PARAMETER`，均不创建运行。草稿不能直接绑定；保存并重新预演后可成功启动。省略键直接启动保持可用。
   - 同步卡住 `init` 在空闲检查后及提交前，再并发发起绑定旧版本的 `execute`。若初始化先取得锁，执行只能在其提交后报旧版本；反向次序，执行冻结旧输入，初始化报运行中。加入 `reset_tasks=true` 中途写失败用例，流水、配置和两个版本必须完整回滚。
   - 活跃服务运行期间，在另一端口以相同数据库启动第二个服务；它必须启动失败，第一批状态及正常完成不受影响。强杀首服务后新实例应能取得独占锁。
   - 在 SSE 首帧的两次底层查询之间安排一次节点提交，恢复后的事件状态与 GET 快照一致，序号连续。有 T4 成功后又 T6 失败的运行，合并增量后的扫描结果等于终态快照结果。断连与已终态订阅均释放队列。
   - **首要验收用例自动化**：第一轮正常执行 → 查 `latest` 有风控结果；第二轮指定 `T2` 失败 → 运行中查 `latest` 返回第二轮且 SSE 衔接无丢事件 → 结束后验证 `T4/T6 SKIPPED`、`T3/T5 SUCCESS`、`risk_scan_result is None`。
