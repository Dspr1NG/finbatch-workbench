# FinBatch 后端手动验收

**当前状态：待执行。** 本清单供独立验收员在后端交付后使用。通过 REST、SSE、只读数据库查询与真实进程重启取证。所有操作使用同一个专用测试库，按 M01–M09 顺序执行；若单独重做某项，先恢复该项写明的起始数据和配置。自动化矩阵见 [TEST_CASES.md](./TEST_CASES.md)，接口字段见 [BACKEND_SPEC.md](./BACKEND_SPEC.md)。

## 准备环境与记录

1. 记录交付版本（提交号或压缩包名）、验收人、Python 版本、操作系统和时间。按交付说明安装后端依赖，从项目的 `backend/` 目录打开 PowerShell。使用 Python 3.12 环境、Swagger UI 或其他 HTTP 客户端，以及支持无缓冲流的 `curl.exe`。M06 需要能只读打开 SQLite 的客户端。
2. 用下列命令分配一个此前不存在的测试库。保存输出的完整路径，M09 重启时继续用它。每次从头验收使用新路径。

   ```powershell
   $env:FINBATCH_DB_PATH = Join-Path $env:TEMP ("finbatch-accept-" + [guid]::NewGuid() + ".db")
   $env:FINBATCH_DB_PATH
   python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1
   ```

3. 从上述启动日志记录服务 PID。打开 `http://127.0.0.1:8000/docs` 发送请求。下文的路径均相对 `http://127.0.0.1:8000/api`。保存 HTTP 状态码、请求和响应。打开第二个 PowerShell 在运行中查看 SSE：

   ```powershell
   $baseUrl = 'http://127.0.0.1:8000/api'
   $runId = (Invoke-RestMethod "$baseUrl/dag/runs/latest").run.run_id
   curl.exe -sS -N "$baseUrl/dag/runs/$runId/events"
   ```

   在新批次启动后执行后两行，核对返回的 ID。可在验收目录用 `Start-Transcript` 记录终端输出。已结束批次只返回一帧终态快照即关闭，观察中间状态要在运行中连接。

### 两种请求模板

**预演与绑定启动。** 发送 `POST /dag/dry-run`，请求为 `{"max_workers":2,"tasks":null}`。把响应中的两个版本、`max_workers` 和 `plan_key` 原样填入 `POST /dag/execute`，例如：

```json
{"max_workers":2,"expected_data_version":1,"expected_config_version":1,"plan_key":"v1:1:1:2","fail_task_id":null}
```

上面的版本号仅适用于初始示例。后文“启动”均按这一流程操作，指定失败时只替换 `fail_task_id`。成功启动返回 `202` 与 `run_id`。运行详情取自 `GET /dag/runs/{run_id}` 的 `run`。每次存新配置或重生成流水后重新用保存态预演获取凭据。

**任务草稿或保存请求。** 用下面的完整数组作为模板，按用例仅修改指定字段。草稿预演用 `{"max_workers":2,"tasks":[六行]}`，保存用 `PUT /tasks` 的 `{"tasks":[六行]}`。方括号中的“六行”代表实际数组。

```json
[
  {"task_id":"T1","estimated_ms":800,"dependencies":[]},
  {"task_id":"T2","estimated_ms":1200,"dependencies":["T1"]},
  {"task_id":"T3","estimated_ms":1500,"dependencies":["T1"]},
  {"task_id":"T4","estimated_ms":null,"dependencies":["T2","T3"]},
  {"task_id":"T5","estimated_ms":1000,"dependencies":["T3"]},
  {"task_id":"T6","estimated_ms":600,"dependencies":["T4","T5"]}
]
```

## M01　首次启动

用新库依次请求 `GET /health`、`/data/summary`、`/tasks`、`/dag/runs/latest`。四次均为 `200`。健康状态为 `ok`、已初始化、两个版本均为 1、当前运行 ID 为空。流水总数为 3,000，按风险等级和交易类型分别求和都等于 3,000。任务列表与模板一致，读出的 T4 耗时为 1,500 ms，只有它标为动态。首次查询历史返回 `{"run":null}`。保存四个响应。

## M02　默认排期、并发上限与关键路径

保持 3,000 条、默认任务。分别以并发 2 和 1 请求保存态预演。两次 `is_draft=false`，每份响应有与其并发数对应的非空 `plan_key`。逐行核对预计时间，不以真实运行的墙钟时间替代预估值。

| 并发 | 串行 / 并行 / 依赖最长路径（ms） | 独立检查 |
|---|---|---|
| 2 | 6600 / 4400 / 4400 | T1 从 0 到 800；T3 从 800 到 2300；T2 从 800 到 2000；T4 从 2300 到 3800；T5 从 2300 到 3300；T6 从 3800 到 4400。关键路径 T1→T3→T4→T6。 |
| 1 | 6600 / 6600 / 4400 | 唯一槽位依次为 T1、T3、T2、T4、T5、T6，时间窗首尾相接。 |

保留第一份凭据。仅把其中 `max_workers` 从 2 改成 1，仍使用原两路的 key 启动，应为 `409 PLAN_MISMATCH`。显式传入 `plan_key:null` 应为 `400 INVALID_PARAMETER`。两次失败后 `latest.run` 仍为 `null`。

## M03　流水变化、旧版本拒绝与并列路径

1. 用 `POST /data/init` 发送 `{"count":1750,"reset_tasks":false,"seed":17}`。流水版加 1，配置版不变，T4 为 1,000 ms。此时带上 M02 两路的原始凭据启动，应为 `409 STALE_VERSION`，返回当前版本；未产生运行记录。
2. 重新预演，并发 2。预计串行 6,100 ms，并行与依赖最长路径均为 3,900 ms。两条关键路径分别为 T1→T3→T4→T6、T1→T3→T5→T6。依次将 `count` 改为 1,000、3,000 并重生成，保持 `reset_tasks:false`。1,000 条时 T4 为 700 ms，双并发预演仅剩经 T5 的关键路径；最终恢复到 3,000 条。
3. 发 `{"count":999,"reset_tasks":false}`，应为 `400 INVALID_PARAMETER`，再次查询 `/data/summary` 应与步骤 2 最后一次成功后的数量及版本一致。

## M04　非法草稿、逐节点释放与保存生效

1. 记录默认保存态预演的凭据。改完整草稿，让 T1 的依赖为 `["T6"]`。分别尝试草稿预演和保存，两者均返回 `400 CYCLE_DETECTED`。`dependency_chain` 首尾相同，任意相邻 A、B 均为「A 依赖 B」，对应 `cycle_edges` 中有执行边 `[B,A]`。重查 `/tasks`，T1 依赖仍为空且版本不变。
2. 从默认模板重新生成合法草稿，**仅改 T3 为 300 ms**。草稿预演应给 `is_draft=true`、`plan_key=null`。T1 在 800 ms 结束；T3 在 1,100 ms 结束，T5 立即从 1,100 ms 开始；此时 T2 到 2,000 ms 才结束。并行总耗时为 4,100 ms，关键路径为 T1→T2→T4→T6。再次请求保存态预演，T3 仍为 1,500 ms。
3. `PUT /tasks` 保存步骤 2 的六行，配置版加 1。持步骤 1 的旧保存态凭据启动，应为 `409 STALE_VERSION`。重新做保存态预演再启动，运行快照中的 T3 预计耗时为 300 ms，T5 计划起点为 1,100 ms，最终六节点成功。
4. 待终态后调用 `POST /data/init`，请求 `{"count":3000,"seed":17,"reset_tasks":true}`。与调用前相比，**两个版本各加 1**；T3 恢复为 1,500 ms。再按步骤 3 的 `run_id` 查询旧运行，其中 T3 仍为 300 ms。

## M05　六个节点同时就绪

用默认耗时，把六行 `dependencies` 全改为 `[]` 并保存。两路保存态预演应得 **串行 6,600 ms、并行 3,300 ms、依赖最长路径 1,500 ms**。关键路径仅为两个单节点路径 `[T3]`、`[T4]`。按槽位逐行核对：

| 槽位 | 预计占用次序与半开区间（ms） |
|---|---|
| 1 | T3 [0,1500)，T2 [1500,2700)，T6 [2700,3300) |
| 2 | T4 [0,1500)，T5 [1500,2500)，T1 [2500,3300) |

启动该方案，记录最终运行详情。按真实起止偏移将六个区间列在时间轴上，任意时刻占用不超过两条，至少有两条重叠。相同毫秒的结束点与开始点允许重合。实际先后可受系统耗时影响，槽位表用于比对预演。终态须等到六节点均完成。取证后 `POST /tasks/reset` 并确认配置版加 1，T6 又依赖 T4、T5。

## M06　成功批次与独立风控对账

在恢复后的默认任务、3,000 条流水上以两路正常启动，保留 ID，记为 **R1**。核对六节点 `SUCCESS`、整批 `SUCCESS`，T4 的 `scan_ms ≥ 1`，节点总耗时不少于扫描耗时。保存完整 `risk_scan_result`。为了独立核算，在同一份测试库上打开**只读连接**，执行：

```sql
WITH marks AS (
  SELECT *, (risk_level='高' AND amount_cents>=10000000) AS r1,
            (tx_type='转账' AND amount_cents>=50000000) AS r2,
            (risk_level='中' AND amount_cents>=30000000) AS r3
  FROM transactions
)
SELECT COUNT(*) AS total_scanned, SUM(r1 OR r2 OR r3) AS flagged_count,
       SUM(CASE WHEN r1 OR r2 OR r3 THEN amount_cents ELSE 0 END) AS flagged_total_amount_cents,
       SUM(r1) AS rule_1, SUM(r2) AS rule_2, SUM(r3) AS rule_3
FROM marks;
```

逐列对比 API 的扫描总笔数、去重命中数、命中总额（分）和三个规则计数。命中率为命中数除以扫描数后保留四位小数；两套命中分布之和各等于去重命中数，中风险命中数等于规则 3 计数。用下列查询比对 API 明细的流水号、金额、顺序；从中选一条同时命中规则 1 和 2 的记录查验两个标签（若前 50 没有重叠交易，记录该情况，由 TC-D01 的固定样本覆盖标签）。

```sql
SELECT tx_id, amount_cents, risk_level, tx_type FROM transactions
WHERE (risk_level='高' AND amount_cents>=10000000)
   OR (tx_type='转账' AND amount_cents>=50000000)
   OR (risk_level='中' AND amount_cents>=30000000)
ORDER BY amount_cents DESC, tx_id ASC LIMIT 50;
```

记录 R1 的结果与查询输出，然后关闭只读数据库连接。在已终态的 R1 上连接 SSE，应收到同一运行的终态快照，随后连接自行结束。

## M07　T2 失败、写入互斥、断流重连与运行隔离

1. 默认依赖下，仅把 T3、T5 的耗时各改为 10,000 ms 并保存，以便手工观察。重新两路预演，启动时指定 `fail_task_id:"T2"`，记为 **R2**。立即用第二个终端订阅 R2 的 SSE。第三个窗口预先准备好重复启动、`POST /data/init`、`PUT /tasks`、`POST /tasks/reset` 四个有效请求。
2. 在 R2 活跃时发送四个请求。均应返回 `409 RUN_IN_PROGRESS`，`details.active_run_id` 均等于 R2；数据版和配置版保持不变。若人工操作错过运行窗口，在空闲时恢复 3,000 条和步骤 1 的任务配置，重新预演、发起失败批次，记下新的 R2。
3. T2 失败后、T3 或 T5 还在执行时，读取当前快照，确认整批仍为 `RUNNING`，T4、T6 已被标为 `SKIPPED`。用 Ctrl+C 仅中断 SSE 客户端，查询 `GET /dag/runs/latest` 应返回 R2。重新订阅 R2；首帧为同一 ID 的全量 `snapshot`，序号不小于断开前最后看到的序号。正常连接下，增量从新快照的下一序号连续递增，最后收到 `run_finished`。断线期间发生的变化可由新快照补齐。
4. 最终对账：T1、T3、T5 成功；T2 失败；T4、T6 跳过且记录了 T2 原因；它们的 `started_at`、`finished_at`、`actual_start_offset_ms`、`actual_end_offset_ms`、`actual_ms`、`scan_ms` 均为 `null`。整批 `FAILED`，`risk_scan_result=null`。R2 在该契约下最终 `last_seq=11`。以 ID 重查 R1，其原结果仍非空且与 M06 一致。完成后 `POST /tasks/reset` 应恢复为 `200`。

## M08　T4 成功后下游失败

默认依赖下仅将 T6 耗时改为 8,000 ms 并保存，重新两路预演，指定 **T6** 失败并订阅 SSE。T4 成功事件携带扫描结果，其后的 T6 节点增量应省略 `risk_scan_result` 键。在 T6 正在执行时及整批终态时各取一次当前运行快照，两次 `risk_scan_result` 均等于该次 T4 事件里的结果。最终 T6 为 `FAILED`，其他五节点均为 `SUCCESS`。用本次 ID 与 R1、R2 区分取证。终态后恢复默认任务。

## M09　进程独占与中断恢复

1. 把默认配置中的 T1 改成 10,000 ms，保存并重新两路预演。**提前准备**两个命令窗口，一个用于尝试相同库的第二实例，另一个用于按启动日志中的 PID 结束当前测试服务。
2. 启动新批次，确认 T1 为 `RUNNING`。从同一个 `backend/` 工作目录、同一 Python 环境，在另一个终端把 `FINBATCH_DB_PATH` 设为 M01 的同一绝对路径，再执行 `python -m uvicorn app.main:app --host 127.0.0.1 --port 8001 --workers 1`。备用端口须空闲。第二实例应因数据库已有活跃服务而启动失败。查询原服务，原批次无「重启中断」且继续推进。保存第二实例退出日志与原批次快照。
3. 为可靠观察中断，可待上一步批次成功后，再发起一轮同设置的批次，记为 R3。通过 `GET /dag/runs/{R3}` 看到 T1 处于 `RUNNING`、其余节点为 `PENDING` 后，立即用 `Stop-Process -Id <M01记录的测试服务PID> -Force` 结束该专用服务进程。在原终端以原绝对库路径、同一端口、单 worker 重新启动，勿新建数据库。
4. `GET /health` 的 `active_run_id=null`。R3 整批为 `FAILED`，有重启说明，`finished_at` 为恢复确认时间，`actual_total_ms=null`。被中断的 T1 为 `FAILED`，保留 `started_at`，其 `finished_at`、`actual_end_offset_ms`、`actual_ms`、`scan_ms` 为 `null`；其余未执行节点为 `SKIPPED` 且实际时间字段为空。若强停时 T1 已结束，根据中断前最后留证的活动节点判断；观测点不确定就重做。
5. 恢复默认任务，重新预演并成功跑完一批，保留其运行 ID；再次查询 R1，确认其快照仍可读。本轮验收结束后关闭测试实例，保留测试库或按验收约定归档。

## 需要复核的自动化证据

手动操作能验证公开行为，以下判定还需查看同一交付版本的测试报告、用例输入和断言；报告应能区分真实异常与请求里的模拟故障。

| 验证点 | 需要看到的证据 |
|---|---|
| 真正的并发请求与提交原子性 | 同时放行两次启动，只有一条新增运行记录；在重生成与启动交错时，运行冻结的版本、流水数与 T4 实扫数一致；组合重置中途失败时，任务、流水、版本均回滚。 |
| 真实扫描异常 | 扫描函数主动抛异常，T4 失败，T6 跳过，独立分支成功，整批结束并允许发起下一轮。 |
| 首帧一致读取与有序通知 | 人为控制节点提交与快照读取交错；合并首帧与其后增量的结果，应与最终 REST 快照一致。跟随 T4 成功事件立刻查询，结果已落库。 |
| 临界崩溃 | 模拟最后一个节点与整批结束的提交窗口，或构造「批次运行中但六节点全部成功」的遗留记录后恢复，结果为整批成功；另覆盖真正执行中断，核对未知耗时字段。 |
| 风控边界 | 固定样本覆盖相差一分、同笔命中两条规则、零命中。零命中的已扫描结果是有效对象，命中数为 0；M07 的未扫描为 `null`。 |

## 验收记录

每个手动用例分别登记，证据可为同一目录中的请求响应、SSE 文本、SQL 查询输出或进程日志。异常应附可重放的请求体和第一个不符的字段。状态使用「未执行／通过／失败／受阻」。

| 用例 | 结论 | 运行 ID 或版本 | 实际值、证据路径或阻塞原因 |
|---|---|---|---|
| M01 首启 | 未执行 | — | — |
| M02 默认排期 | 未执行 | — | — |
| M03 数据与版本 | 未执行 | — | — |
| M04 草稿与落库 | 未执行 | — | — |
| M05 六节点竞争 | 未执行 | — | — |
| M06 扫描对账 | 未执行 | R1 待填 | — |
| M07 分支熔断与重连 | 未执行 | R2 待填 | — |
| M08 下游失败 | 未执行 | — | — |
| M09 重启与恢复 | 未执行 | R3 待填 | — |
| 自动化补证（上表五项） | 未执行 | 报告版本待填 | — |

通过条件为 M01–M09 全部通过，五项补证均可定位到同一交付版本的通过记录。保留失败和受阻项，修复后在新测试库按依赖顺序复验。
