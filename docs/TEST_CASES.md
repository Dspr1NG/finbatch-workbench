# FinBatch Workbench — 后端自动化验收矩阵

A–G 组共 **39 个用例编号**，对应[现有独立验收脚本](../tests/test_backend_acceptance.py)中的 **38 个测试方法**，其中 TC-E03 与 TC-E04 合并执行。H 组列出本轮规格新增的证明义务，由工程师在 `backend/tests/` 补齐。各组条目列的是预期，交付时记录实测结果。

手工操作、期望响应和取证格式见[独立手动验收手册](./BACKEND_MANUAL_ACCEPTANCE.md)。接口和恢复行为见[后端执行规格](./BACKEND_SPEC.md)。

---

## 运行方式（后端开发完成后执行）

在项目根目录执行（确保已安装 `backend/requirements.txt` 中的依赖，至少包含 `pytest` 与 `httpx`）：

```bash
python -m pytest tests/test_backend_acceptance.py -v
cd backend
python -m pytest tests -v
```

---

## 全量测试用例总表

### A. 启动初始化与模拟数据准备（5 条）

| 用例编号 | 测试场景 | 核心预期与断言 |
| :--- | :--- | :--- |
| `TC-A01` | 首次启动自动初始化 | 服务启动后无需手工调接口，`GET /api/health` 返回 `status="ok"`, `initialized=true`, `data_version=1`, `config_version=1`, `active_run_id=null`。 |
| `TC-A02` | 默认数据概览与对账 | `GET /api/data/summary` 返回 `tx_count=3000`，`by_risk_level` 与 `by_tx_type` 之和均为 `3000`，`t4_estimated_ms=1500`，公式文本包含 `1500`。 |
| `TC-A03` | 流水落盘分布合法性 | 直查 SQLite `transactions` 表：3,000 条 `tx_id` 唯一，字段值全部合法，`amount_cents` 全为正整数，且包含同时命中规则 1 与规则 2 的重叠异常样本。 |
| `TC-A04` | 初始化参数边界与版本递增 | `count=999` / `count=5001` 返回 `400 INVALID_PARAMETER`；`count=1000` 成功（`t4_estimated_ms=700`, `data_version+1`）；`count=5000` 成功（`t4_estimated_ms=2300`, `data_version+1`）。 |
| `TC-A05` | `seed` 可复现 & `reset_tasks` | 相同 `seed` 两次 `init` 产出一致的分布统计；`reset_tasks=true` 同时重置任务并递增 `config_version`。 |

### B. 任务配置管理与校验（5 条）

| 用例编号 | 测试场景 | 核心预期与断言 |
| :--- | :--- | :--- |
| `TC-B01` | 默认 6 任务规范 | `GET /api/tasks` 按 `T1~T6` 顺序返回，名称/依赖/默认耗时与题目完全一致，仅 `T4.is_dynamic=true`。 |
| `TC-B02` | 修改普通任务与依赖去重 | `PUT /api/tasks` 修改 `T2` 耗时与 `T5` 依赖（传重复依赖 `["T1","T1"]`），保存后去重为 `["T1"]` 且 `config_version+1`。 |
| `TC-B03` | `T4` 依赖可改、耗时只读 | `PUT /api/tasks` 修改 `T4` 依赖为 `["T2"]` 并传 `estimated_ms=9999`，保存后依赖生效，但 `T4.estimated_ms` 仍由公式动态计算而非 `9999`。 |
| `TC-B04` | 非法任务配置拦截 | 缺任务、引用不存在依赖（`INVALID_DEPENDENCY`）、耗时 `<100` 或 `>10000`（`INVALID_DURATION`）、成环依赖（`CYCLE_DETECTED`）均返回 `400`，且不污染已保存配置与 `config_version`。 |
| `TC-B05` | 一键重置默认配置 | `POST /api/tasks/reset` 恢复 T1–T6 默认值，且 `config_version+1`。 |

### C. 环检测与 Dry-Run 预演排期（7 条）

| 用例编号 | 测试场景 | 核心预期与断言 |
| :--- | :--- | :--- |
| `TC-C01` | 默认 `3,000` 条 & `max_workers=2` | `serial_total_ms=6600`, `parallel_total_ms=4400`, `cpm_min_total_ms=4400`, `saved_ms=2200`, `speedup_ratio=1.5`, `critical_paths=[["T1","T3","T4","T6"]]`, `critical_edges=[["T1","T3"],["T3","T4"],["T4","T6"]]`。 |
| `TC-C02` | `max_workers=1` 排期与 CPM 分离 | `3,000` 条下 `parallel_total_ms=6600`（退化为串行），但 **`cpm_min_total_ms` 仍为 `4400`**；排期顺序遵循共享优先级 `T1 → T3 → T2 → T4 → T5 → T6`，无时间重叠。 |
| `TC-C03` | `1,750` 条双关键路径并列 | `T4=1000ms` 与 `T5=1000ms` 相等：`cpm_min_total_ms=3900`，`critical_paths=[["T1","T3","T4","T6"],["T1","T3","T5","T6"]]`，`critical_nodes` 与 `critical_edges` 返回全部并集；`max_workers=1` 时同优先级按编号选 `T4` 先于 `T5`。 |
| `TC-C04` | 关键路径动态切换 & 草稿不落库 | ① `1,000` 条流水（`T4=700ms`）关键路径切为 `T1→T3→T5→T6`；② 传草稿把 `T2` 改为 `2200ms`，关键路径切为 `T1→T2→T4→T6`、`is_draft=true` 且数据库配置不变。 |
| `TC-C05` | 草稿环检测全场景 | 自环（`T1→T1`）、两节点环（`T2↔T3`）、跨层长环（`T1` 依赖 `T6`）均返回 `400 CYCLE_DETECTED`；校验 `dependency_chain`（依赖方向）与 `cycle_edges`（执行方向）完全一致、`message` 写明「依赖」方向，且已保存配置保持有效。 |
| `TC-C06` | `max_workers` 越界校验 | `max_workers=0` 与 `max_workers=7` 均返回 `400 INVALID_PARAMETER`。 |
| `TC-C07` | 排期通用不变量 | 每个任务 `planned_end_ms - planned_start_ms == estimated_ms`，所有依赖均在其开始前完成，同 `worker_slot` 内任务区间无重叠。 |

### D. `T4` 真实风控扫描与金额对账（3 条）

| 用例编号 | 测试场景 | 核心预期与断言 |
| :--- | :--- | :--- |
| `TC-D01` | 手写 7 条边界样本精确对账 | 注入含「60 万高危转账同时命中规则 1+2」「10万/30万/50万精确分界」「减 1 分不命中」「低风险非转账 80 万不命中」的 7 条流水并执行：`flagged_count=4`、`flagged_total_amount_cents=150_000_000`（60 万只加一次）、`rule_hit_counts={R1:2, R2:2, R3:1}`（总和 5 > 4）、`by_risk_level`/`by_tx_type` 之和均等于 `4`、`top_anomalies` 严格按金额降序且重叠记录含双规则标签。 |
| `TC-D02` | 已扫描但命中 0 笔 | 库中仅存低风险小额流水，执行完成后 `risk_scan_result` **非 `null`**，`flagged_count=0`, `flagged_rate=0.0`, `flagged_total_amount_cents=0`, `top_anomalies=[]`。 |
| `TC-D03` | 3,000 条流水的结果自洽性 | 默认库完整跑批后，`len(top_anomalies) <= 50` 且金额非增排序，`sum(by_risk_level) == sum(by_tx_type) == flagged_count`，`sum(rule_hit_counts) >= flagged_count`。对同一批输入独立重算的要求见 H07。 |

### E. 异步执行、确定性补时与故障熔断（9 条）

| 用例编号 | 测试场景 | 核心预期与断言 |
| :--- | :--- | :--- |
| `TC-E01` | 正常 6 节点执行与 `T4` 确定性补时 | 6 节点全部 `SUCCESS`，遵守拓扑先后；`T4` 的 `scan_ms >= 1` 且 `actual_ms >= estimated_ms - 50`（确定性补时生效）；整批 `status="SUCCESS"`。 |
| `TC-E02` | `max_workers=1` 实测串行约束 | 设为 `max_workers=1` 执行，通过 SSE 事件验证任意时刻同时处于 `RUNNING` 状态的节点数 `<= 1`。 |
| `TC-E03` | 指定 `T2` 失败局部熔断 | `T2=FAILED`；`T4, T6=SKIPPED` 且 `started_at / finished_at / actual_start_offset_ms / actual_end_offset_ms / actual_ms / scan_ms` **全部为 `null`**；`T3, T5=SUCCESS`；整批最终 `FAILED`；`risk_scan_result=null`。 |
| `TC-E04` | 整批终态延迟收口时机 | 在 `T2` 失败后、`T3/T5` 完成前，`run.status` 必须仍为 `RUNNING` 且未发出 `run_finished`，待全部 6 节点进入终态后才发 `run_finished` 并标为 `FAILED`。 |
| `TC-E05` | 指定根节点 `T1` 失败 | `T1=FAILED`，`T2~T6` 全部 `SKIPPED`（执行时间字段全 `null`），整批 `FAILED`，`risk_scan_result=null`。 |
| `TC-E06` | 指定 `T3` 失败 | `T3=FAILED`，`T4, T5, T6=SKIPPED`，`T1, T2=SUCCESS`，整批 `FAILED`，`risk_scan_result=null`。 |
| `TC-E07` | 指定 `T4` 自身失败 | `T4=FAILED`，`T6=SKIPPED`，`T1, T2, T3, T5=SUCCESS`，整批 `FAILED`，`risk_scan_result=null`。 |
| `TC-E08` | 指定终节点 `T6` 失败（保留 `T4` 结果） | `T1~T5=SUCCESS`，`T6=FAILED`，整批 `status="FAILED"`，**但本轮 `risk_scan_result` 依然非空且完整可读**。 |
| `TC-E09` | 落库优先于通知 | 收到 SSE `T4=SUCCESS` 的 `node_updated` 瞬间立即查 `GET /api/dag/runs/{run_id}`，已可直接读到 `T4=SUCCESS` 与非空 `risk_scan_result`。 |

### F. 版本防漂移、并发互斥与运行期保护（5 条）

| 用例编号 | 测试场景 | 核心预期与断言 |
| :--- | :--- | :--- |
| `TC-F01` | `data_version` 过期拦截 | 预演拿到 `data_version=v1`，重置流水变成 `v2` 后带 `expected_data_version=v1` 启动 → `409 STALE_VERSION`。 |
| `TC-F02` | `config_version` 过期拦截 | 预演拿到 `config_version=c1`，保存新任务变成 `c2` 后带 `expected_config_version=c1` 启动 → `409 STALE_VERSION`。 |
| `TC-F03` | 双请求并发启动原子互斥 | 并发同时发 2 个 `POST /api/dag/execute` → 严格 1 个 `202`，1 个 `409 RUN_IN_PROGRESS` 且 `details.active_run_id` 等于成功运行的 `run_id`。 |
| `TC-F04` | 运行期禁止改数据与改配置 | 运行期间调用 `POST /api/data/init`、`PUT /api/tasks`、`POST /api/tasks/reset` 均返回 `409 RUN_IN_PROGRESS`；运行结束后恢复正常 `200`。 |
| `TC-F05` | 非法 `fail_task_id` 与未知 `run_id` | `fail_task_id="T9"` 返回 `400 INVALID_PARAMETER`；查不存在的 `run_id` 返回 `404 RUN_NOT_FOUND`。 |

### G. SSE 实时流、页面刷新恢复与服务重启收口（5 条）

| 用例编号 | 测试场景 | 核心预期与断言 |
| :--- | :--- | :--- |
| `TC-G01` | SSE 首帧快照 + `seq` 单调去重 | 建连首帧必为 `event: snapshot`，后续 `node_updated` 与 `run_finished` 的 `seq` 严格递增且均 `> snapshot.last_seq`，终态后流优雅关闭。 |
| `TC-G02` | 已终态运行连接 SSE | 对已完成的 `run_id` 建立 SSE，收到终态 `snapshot` 后立即优雅关闭，不挂起超时。 |
| `TC-G03` | SSE 运行中断线重连 | 收到 2 条增量事件后主动断开并重连，新首帧 `snapshot` 包含最新进度，随后仅接收更新的 `seq` 直到 `run_finished`，最终与查询快照一致。 |
| `TC-G04` | **首要黄金验收用例（Golden E2E）** | 第 1 轮成功并查到风控明细 → 第 2 轮指定 `T2` 失败，运行中途模拟刷新（断流 + 查 `GET /api/dag/runs/latest` 拿到第 2 轮 + 重连 SSE 直到结束）→ 校验 `T4/T6 SKIPPED`、`T3/T5 SUCCESS`、整批 `FAILED`、`risk_scan_result=null` 绝不串显第 1 轮数据。 |
| `TC-G05` | **服务进程重启收口** | 在运行中强杀后端进程后对同一 SQLite 重启新进程 → `active_run_id=null`，遗留运行自动变为 `FAILED`（`error_message` 含「重启」），原 `RUNNING` 节点变 `FAILED`、原 `PENDING` 节点变 `SKIPPED`，且立即可发起下一轮新运行并成功完成。 |

### H. 交付时需补充的证据

工程师在临时数据库上运行以下用例。对需要精确时序的场景，用测试替身或同步屏障安排事件顺序，保留测试名称、步骤和实测断言。验收方可以重跑，不需要在对外 API 中增加故障开关。

| 编号 | 构造条件 | 独立通过标准 |
| --- | --- | --- |
| H01 就绪调度与并发 | 在 3,000 条流水上把六个依赖列表全部清空，保留默认耗时，双通道预演并实跑。再恢复默认依赖，仅把 T3 改为 300 ms。 | 第一张图串行 6,600、CPM 1,500、排期 3,300 ms，实际峰值活动数为 2。第二张图 T5 预计在 1,100 ms 开始，T2 到 2,000 ms 才结束。实际调度用可控时钟验证：T5 启动时，T2 仍为 RUNNING。 |
| H02 绑定预演 | 分别获取草稿与保存态预演，用新旧双版本、不同的并发数和显式空键尝试启动。 | 草稿键为 `null`；显式传空键返回 `400 INVALID_PARAMETER`；旧版本返回 `409 STALE_VERSION`；仅并发数不匹配返回 `409 PLAN_MISMATCH`。错误请求均不创建运行。绑定成功的排期与对应预演相同；省略键仍可直接启动。 |
| H03 两个入口争用同一输入 | 同时发起启动与 `data/init(reset_tasks=true)`，分别控制哪一个先取得写入权；再对任务保存与启动复测。运行期间以第二实例打开同一库。 | 初始化先提交时，运行读到完整的新输入（绑定旧版本时应拒绝启动）；启动先提交时，竞争写请求返回 `409` 且版本不变。第二实例在恢复逻辑之前拒绝同库启动，第一个实例的批次可正常完成。 |
| H04 真实任务异常 | 让 T4 的读取或扫描函数直接抛出异常，省略 `fail_task_id`。 | 默认图中 T4 失败、T6 跳过、T5 成功、本轮扫描结果为空。批次终态为 `FAILED`，随后一次正常运行可以成功。 |
| H05 提交与恢复 | 在终态提交边界模拟退出。另以存储夹具准备“六节点全成功但批次未收口”与“仍有运行中节点”两份记录后重启。 | 已提交的状态构成完整事务；全成功记录恢复为 `SUCCESS`，中断记录恢复为 `FAILED`。中断节点的实际结束及耗时未知，整批的 `actual_total_ms` 为 `null`，再次启动恢复过程不重复修改终态。 |
| H06 快照与事件一致 | 在首帧读取期间提交节点更新。另取 T4 已成功、T6 随后失败的一轮。分别记录原始 SSE 帧、最终 GET 及独立 SQLite 读连接的结果。 | 快照对应同一提交版本，后续事件序号从该版本连续递增，按序合并结果与最终 GET 一致。T4 成功通知到达时，独立 SQLite 连接可见扫描结果；后续普通事件保留该结果。 |
| H07 独立金额与 Top 50 | 对固定数据集，用独立查询按三条业务规则逐笔重算，至少构造 51 笔命中，含同金额、跨规则重叠及三档风险样本。完成后重生成流水，再查旧 `run_id`。 | 唯一命中笔数、命中金额合计（分）和分类计数与重算一致；按金额降序、流水号升序所得前 50 条及标签一致。历史结果在更换数据后保持原值。 |

独立纯函数测试还应直接向调度器和扫描器传入手写数据，不启动服务或连接数据库。验收记录中分列根目录脚本结果、内部测试结果和手验结果，保留失败或阻塞项及复验编号。
