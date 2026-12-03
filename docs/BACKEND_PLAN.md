# FinBatch Workbench 后端施工计划

版本 R10 · 已冻结，待人工确认。适用于同机单实例、Python 3.12、FastAPI、标准库 sqlite3 的日终批处理演示。项目根为「全栈开发题目」。后端工程师负责 backend/ 与内部测试，验收方持有根目录 tests/。本计划与[原始字段及样例](./BACKEND_SPEC.md)、[独立测试矩阵](./TEST_CASES.md)、[手验步骤](./BACKEND_MANUAL_ACCEPTANCE.md)一起交接；评审产生的边界裁决定在本计划，变更轨迹见[评审记录](./PLAN_REVIEW_LOG.md)。

## 1. 目标、启动和施工顺序

验收员从空库启动服务，获得六任务和模拟流水，先比较排期，再启动真实执行，观察节点、断线恢复、失败分支与本轮风险明细。普通任务模拟耗时，T4 读库计算。前端联调只需要本计划所列 API。表、版本和默认数据由 lifespan 创建。以 Python 3.12 已安装、依赖源可达为起点，在 backend/ 安装固定依赖并启动，无数据库配置。核对默认端口 8000 和 /api/health；Windows、Linux 均使用同一条 Python 启动命令。

|顺序 / 预算|实施内容与依赖|离开本阶段的证据|
|---|---|---|
|A · 15 分钟|定公共类型、错误结构、默认拓扑和七笔风控夹具；先核对根目录已有断言与请求格式。|工程师可手算默认图、T2 故障和固定输入的金额，测试 DB 路径可隔离。|
|B · 25 分钟|建库、事务仓储、可复现流水、首次填充、重置和重启收口。|空库自动启动；重复启动保留版本及历史；组合初始化失败能回滚。|
|C · 25 分钟|纯图分析与纯规则扫描，可与 B 独立验证。|不启动 FastAPI 或 SQLite 即可通过时间窗、并列关键路径、精确分界与重叠样本。|
|D · 35 分钟|接通执行协调器、事务提交、异步等待和异常传播。|单/双槽运行、异常图、局部熔断、末节点与批次同事务均可复现。|
|E · 25 分钟|接通轻量路由、版本检查、GET 一致快照、SSE 和 CORS。|直接与绑定启动、首帧恢复、故障隔离和错误响应可通过 HTTP 观察。|
|F · 40 分钟|运行现成套件、针对竞争窗口补证、走黄金流程、启动计时与交接。|交付同一版本的 pytest 输出、运行 ID、关键请求响应；将真实发现及修正留给 DESIGN.md 作者。|
 
预算 165 分钟，留 15 分钟处理联调差异。内部测试随各阶段完成。独立验收员可在服务接口可用后并行手验。首次启动验收从项目根进入 backend，依次运行 `python -m pip install -r requirements.txt` 与 `python -m uvicorn app.main:app --host 127.0.0.1 --port 8000`，在同一计时表登记 t0（干净检出，开始安装依赖）、t1（health 首次就绪）、t2（默认预演并成功跑到终态），报告冷启动环境、是否命中包缓存及 t1−t0、t2−t0。完整题目的三分钟从干净检出开始安装到评审者在工作台完成整条流程，由联调负责人独立实测；后端把命令、前置环境和计时交给 README 作者。

## 2. 组件与数据流

|组件|输入、输出和职责|
|---|---|
|main / config / models|main 创建唯一协调器、存储和广播器，装配时注入；config 给常量，HTTP 请求/响应由 Pydantic v2 校验，业务状态、任务、交易记录保持普通 Python 类型。|
|api|解析 HTTP，调用应用操作，统一翻译业务异常；路由中不写 SQL、排期或节点转换。|
|dag_analyzer|输入任务、并发数、已解析的 T4 耗时，输出合法性、CPM 和六个时间窗；共用就绪优先级。|
|risk_scanner|纯函数接收流水，返回统计及明细。真实耗时、交易读库和补时由执行侧负责。|
|executor / 协调器|负责一次运行的状态和槽位、四个写入口的互斥、通知顺序。只依赖数据读写与通知接口；main 注入 SQLite 仓储，核心不导入 FastAPI、sqlite3 或 API 层。|
|storage|唯一直接操作 SQLite 的层；事务方法负责整体写入、一致读取、进程所有权和恢复。读扫描在线程里创建并关闭连接。|

依赖方向：HTTP DTO 和 api/errors 只在边界解析与翻译。普通任务类型、业务异常、执行所需的仓储/通知调用约定放现有共享类型或引擎一侧；SQLite 适配器实现约定，main 连接两端。仓储将读流水失败翻为 TaskReadFailure，将状态写入或提交不能确认翻为 StateStoreFailure。executor 对第一种采用任务失败分支，对第二种停止派发并通知健康状态。用内存替身分别诱发两种语义，再用独立 SQLite 读连接验证事务；引擎无需捕获 Web/驱动异常。

预演数据流：路由 → 一致读取版本/配置/流水数 → 纯分析 → 响应。执行数据流：路由 → 协调器 → 冻结输入及创建 run → 调度任务 → 提交节点/结果/批次 → 广播。订阅数据流：注册队列 → 仓储完整快照 → 增量。测试用替身控制时钟、扫描异常和提交屏障，保留实际事务验证跨层行为。

## 3. 数据、版本与运行隔离

详细列名和约束见[五张表](./BACKEND_SPEC.md#31-sqlite-表结构-ddl)。同一笔金额从生成到存储与聚合均使用整数分。

|表与键|唯一职责与关键约束|
|---|---|
|meta_state(key)|data_version 与 config_version 首次为 1；重启不递增。|
|transactions(tx_id)|账户、交易类型、正整数金额、账户风险等级；同批同账户等级固定。默认 3,000 条，公开生成入口接受 1,000–5,000 条。约 5%–8% 命中，覆盖三条规则及重叠，固定 seed 可复现。|
|task_configs(task_id)|恰有 T1–T6，名称/顺序/动态标记固定；保存完整六项。普通估时为 100–10,000 ms；T4 存 NULL，依赖可改，传入整数估时忽略。|
|execution_runs(run_id)|RUNNING/SUCCESS/FAILED，双版本、条数、参数、冻结六任务和完整预演、当前 last_seq、起止时刻、实际总历时、错误和完整 T4 结果。|
|execution_nodes(run_id,task_id)|父键引用运行；冻结依赖、预计时段、预计槽位和关键标记；记录状态、实际开始/结束偏移、UTC 时刻、节点耗时、scan_ms、原因。|

仓储建表时为金额添加 CHECK(typeof(amount_cents)='integer' AND amount_cents>0)，execution_nodes.run_id 显式 REFERENCES execution_runs(run_id)，每条新连接在开启事务前设置 PRAGMA foreign_keys=ON。B 阶段用独立临时库尝试存储 100.5 分及没有父运行的节点，分别应被约束拒绝；再写入合法整数分并保留 H07 的对账证据。默认路径 backend/data/finbatch.db；可用 FINBATCH_DB_PATH 指向新测试库。首次建表、填充六任务与流水和两个版本在同一事务提交。

 data/init(false) 仅替换流水，data_version +1；true 同时恢复任务，两版本各 +1。PUT tasks 和 tasks/reset 即使恢复同值也使 config_version +1。失败请求无部分更新、无版本变化。历史按冻结内容查询，重生成流水后仍能读取原 Top 50。运行期间四个写入口受同一把协调锁保护，T4 从未被更换的本批数据读取。所有 GET 快照在一次显式读事务内取得数据和相应版本。

## 4. 图与排期

默认任务按 T1 至 T6：行情同步 800/无；流水清洗 1200/T1；持仓核算 1500/T1；规则扫描 动态/T2,T3；流动性评估 1000/T3；报表归档 600/T4,T5。单位 ms。T4 估时 = max(400, round(300 + 0.4 × tx_count))。按整数流水量，1,000/1,750/3,000/5,000 条分别得 700/1,000/1,500/2,300 ms。

校验六个 ID 唯一齐全，去重依赖，拒绝未知引用和非法耗时。按依赖方向做三色 DFS，保留栈返回闭环 dependency_chain、按首次出现去重的 cycle_nodes，以及反向的执行边 [上游,下游]。草稿校验无副作用。源和汇可能多个。

正向 ES=max(各前置 EF，空取0)，EF=ES+dur；全图最长时间 C=max(EF)。倒推 LF=min(各后继 LS，汇取 C)，LS=LF−dur。零松弛节点及两端关键且 EF[u]=ES[v] 的边才关键。枚举全部最长路径，路径按字典序排列，返回有序去重并集：critical_nodes 按 ID 升序；critical_edges 按（上游 ID，下游 ID）字典序。路径内部顺序始终是执行方向。串行时长为所有 dur 之和。受限排期优先按节点至汇的最长剩余时间降序、ID 升序，领取最小空槽。每次跳到最近完成点，同一时刻的完成先全部释放，再派发。执行按真实完成事件驱动，允许预计槽位与实际占用不同。

|数据 / 图 / 槽|串行 / 受限排期 / CPM（ms）|独立预期|
|---|---|---|
|3,000 默认 / 2|6600 / 4400 / 4400|关键 T1→T3→T4→T6；T3、T2 在 800 同开，T4 在 2300 开始。|
|3,000 默认 / 1|6600 / 6600 / 4400|依次 T1,T3,T2,T4,T5,T6。|
|1,750 默认 / 2|6100 / 3900 / 3900|经 T3 后分别走 T4、T5。关键节点 [T1,T3,T4,T5,T6]，边依次 T1→T3、T3→T4、T3→T5、T4→T6、T5→T6。|
|1,000 默认 / 2|5800 / 3900 / 3900|仅经 T5 的长路径。|
|3,000 全无依赖 / 2|6600 / 3300 / 1500|单点 T3、T4 并列关键，实际峰值2。|
|3,000 默认仅 T3=300 / 2|5400 / 4100 / 4100|T5 在 1100 获准运行，T2 到 2000 才完成。|

## 5. 风控核算

R1=高风险且金额≥10,000,000分；R2=转账且金额≥50,000,000分；R3=中风险且金额≥30,000,000分。稳定代码依次为 HIGH_RISK_LARGE_TX、SUPER_LARGE_TRANSFER、MEDIUM_RISK_ABNORMAL。同笔按规则顺序保留全部标签。按交易去重后统计笔数和金额，rule_hit_counts 可重复计数；两套分类各自之和等于命中数，中风险命中计数恒等于 R3。flagged_rate=round(命中数/扫描数,4)，空输入返回 0.0。按金额降序、流水号升序取 min(50,命中数)。已扫描零命中保留带零值、空明细的对象；T4 未成功时 run 的结果为 null。T4 成功后保留本轮结果，即使 T6 失败。

在阶段 C 的纯函数测试单独喂入低风险转账 49,999,999 分及中风险转账 50,000,000 分。预期仅后一笔命中，金额 50,000,000 分，标签 [R2,R3]，三规则计数 0/1/1，命中率 0.5。该对照保留原七笔夹具。

TC-D01 七笔夹具应得 4 笔、150,000,000 分；三规则计数 2/2/1，明细 TX-01、TX-06、TX-04、TX-02。独立读连接核对真实默认库的总额以及第 50/51 名同额样本，不用扫描器自己生成期望。

## 6. 执行、事务、订阅与恢复

普通节点仅在所有直接前置 SUCCESS 且有空槽时由 PENDING→RUNNING；正常为 SUCCESS，实际错误或注入错误为 FAILED。故障注入发生在 round(0.6×估时) 后。T4 注入失败时跳过扫描；正常时线程读库、纯函数统计；以单调时钟等待至 max(预估截止,扫描完成)，scan_ms 至少显示 1，actual_ms 包含补时。保存 UTC 与相对开始偏移，正常整批从起点到最终收口计时，时间单位 ms。

一个节点失败：在同一事务内标为 FAILED，按**冻结图**找到直接与间接下游中仍 PENDING 的节点，按 ID 记 SKIPPED 并注明根因；未执行节点的全部实际时间字段为 null。独立分支继续。最后一项完成或跳过时同事务提交节点、T4 结果（如有）、批次终态和序号。六节点全成功则批次 SUCCESS；节点失败或系统级启动/重启中断均使批次 FAILED。默认注入 T1/T2/T3/T4/T5/T6，各自跳过集合为 {2,3,4,5,6}/{4,6}/{4,5,6}/{6}/{6}/空集（编号均为 T）。修改 T4 只依赖 T3 后令 T2 失败，只有 T2 失败，含 T6 的其余五节点成功，结果保留而批次失败。

启动被接受的边界是运行行和六个 PENDING 节点的首次事务提交。提交后保存这份不可变的初始 202 响应，再安排后台任务；即使安排任务抛出异常，也返回该初始快照和 run_id。此时在一个事务内按 ID 将六个未派发节点改为 SKIPPED（所有实际字段为 null、原因为后台调度未能启动），整批为 FAILED（系统级原因），run.finished_at 与 actual_total_ms 取本进程确认失败时的时刻与单调历时。占用序号 1–6 及 run_finished=7，提交成功才释放名额；若收口无法持久化，仍保留已接受的 ID，进入下述存储故障路径。§3 的冻结快照和 GET 历史记录可对应这一结果。

每轮创建时 last_seq=0，六个待处理节点。每次节点变更占 1，末尾 run_finished 再占 1。先事务提交再按序入队，网络发送在锁外；最后节点与批次状态同成同败。默认 T2 故障示例中终态 seq=11。普通事件省略 risk_scan_result，T4 成功增量带完整结果。HTTP 终态只依赖库内已提交状态。

执行、重生成、保存、重置四个写操作在同一进程锁内从检查持有到 commit。运行期间的修改、重复启动返回 409 和活动 ID。运行时不长期占 SQLite 事务。采用本地文件、单 Uvicorn worker；进程启动先用针对规范 DB 路径的 OS 文件锁取得独占权，强杀自动释放；第二个实例在碰库前退出。读写连接分离，启动时设置 SQLite WAL，新连接 busy_timeout=2000 ms，短写事务串行；所有数据库操作由仓储拥有，独立读事务保证一致性。

SSE：在发送 HTTP 响应头前，先注册本运行队列，再在一个读事务中读 run、nodes、扫描结果和 last_seq。未知 ID 先注销再返回 404 RUN_NOT_FOUND；首帧存储不可用或故障运行不可继续订阅时，先注销再返回 503 STORAGE_UNAVAILABLE。注册、读取、流关闭及异常都须覆盖队列清理。首帧 snapshot(id=last_seq)，终态即关闭。只发送大于已发送游标的连续增量；跳号时重新读一致快照，断连清理队列，15秒无更新发注释心跳。刷新先 latest 再订阅；重连用权威快照覆盖，支持接入时节点已完成。

重启独占同库后收口。已有六终态按事实重算；中断的 RUNNING 节点转 FAILED，保留开始信息，实际结束时刻/偏移/耗时/扫描耗时未知为 null；PENDING 转 SKIPPED，原已成功 T4 结果保留。整批 FAILED 的 finished_at 记录恢复确认时刻，真正中断的 actual_total_ms 为 null；逐变更计 seq，终态记录恢复幂等。存储写入失败时不发相应事件。在运行的串行状态转换入口置内存存储故障标记，保持该活动 ID，停止派发；已运行任务可结束或取消，迟到的完成/失败回调只回收资源，不再写库、占用序号、发事件或释放活动 ID。写入口与健康检查返回 503 STORAGE_UNAVAILABLE，记录已知 run_id，向该 run 的既有队列投递内部关闭信号，唤醒等待者、断流并注销，不占 seq，不伪造 run_finished；新订阅在发头前返回 503。重启后用原 run_id 的终态首帧恢复，按最后可靠提交收口。用屏障使 T2 的终态写失败，再放行已运行的 T3 完成回调；H05 记录数据库行、last_seq 和事件流均未因此前进。

## 7. HTTP 与事件契约

地址 127.0.0.1:8000，统一 /api 前缀。CORS 放行 http://localhost:5173 和 http://127.0.0.1:5173，验收以 OPTIONS 带 Origin、申请 POST 和 content-type 两次验证。UTC 为 ISO-8601 Z，金额整数分。关键数组采用 §4 的确定性排序。字段级完整成功样例与枚举取[接口详细定义](./BACKEND_SPEC.md#52-接口详细定义)。

|方法与路径（省略 /api）|请求 → 响应|
|---|---|
|GET /health|200 status、initialized、双版本、active_run_id；健康故障按本计划 503。|
|POST /data/init；GET /data/summary|count 默认3000，reset_tasks 默认false，seed 可选整数；200 双版本、tx_count、按等级/类型全库计数、t4_estimated_ms、公式。GET 同形。|
|GET /tasks；PUT /tasks；POST /tasks/reset|200 双版本、tx_count、tasks；PUT 接收完整六项 task_id/estimated_ms/dependencies；reset 恢复默认。|
|POST /dag/dry-run|max_workers 默认2（1–6），tasks 省略/null 用保存版，非空六项评估草稿。200 返回 is_draft、plan_key、双版本、条数、并发数、三种总时长、saved_ms、speedup_ratio、关键路径/节点/边、六项 schedule。|
|POST /dag/execute|202 直接返回创建时 RunDetail，六项 PENDING、last_seq=0；可选 fail_task_id。直接执行省略 plan_key、可选一个或两个 expected_* 版本；绑定执行传保存态预演原 key、双预期版本及同一并发数。|
|GET /dag/runs/latest；GET /dag/runs/{run_id}|200 包装 {run:RunDetail}；latest 无历史为 {run:null}，优先活动批次，其次最后创建。未知 ID 返回 404。|
|GET /dag/runs/{run_id}/events|预检失败为 JSON 404/503，成功才发 200 text/event-stream；snapshot 为 RunDetail，node_updated 带 seq/run_id/完整 node，run_finished 带 seq/run_id/status/actual_total_ms/finished_at/error_message。|

保存版 key = v1:<data_version>:<config_version>:<max_workers>，草稿 null。草稿欲运行须保存后重评估；显式 null、格式无效、key 与声明的版本矛盾、绑定缺版本为 400；在结构合法的四个写请求中，先判存储故障，再检查活动批次，随后校验业务参数及版本；过期 409 STALE_VERSION，只有并发不一致为 409 PLAN_MISMATCH。直接执行使用当前保存版。首次提交前的校验拒绝不创建 run；首次提交已成功的情况按 §6 保留 202 与 run_id，包括后台任务安排失败。模板绑定标识不是持久化表。

写请求只接受上表及引用样例中声明的输入字段；任务输入项只接受 task_id、dependencies、estimated_ms，T4 耗时可省略、为 null 或整数。JSON 数值参数要求真正的整数，布尔参数要求布尔值；拒绝布尔冒充整数、字符串转数值、执行请求夹带 tasks、未声明键。请求解析、形状/类型失败先返回 400 INVALID_PARAMETER，包含定位字段和原因（无效 JSON 的 field 为 body），不创建运行。形状合法的工作区写操作依次检查 503、运行互斥 409、参数业务范围和版本；绑定模式的版本与并发比较按上段顺序。

订阅方收到 run_finished 或已终态的 snapshot 时主动关闭 EventSource，避免正常 EOF 重连。非终态连接错误先停止当前订阅，通过 /health 及原 run_id 的 GET 辨认运行与服务状态；健康时可对该 ID 重订，503 时等待服务恢复再重订，以新快照覆盖旧视图。

错误体固定 code/message/details。400 INVALID_PARAMETER(field,reason) 包含框架请求解析/校验；400 INVALID_DURATION(task_id,estimated_ms)、INVALID_DEPENDENCY(task_id,invalid_dependencies)、CYCLE_DETECTED(dependency_chain,cycle_nodes,cycle_edges)；404 RUN_NOT_FOUND(run_id)；409 RUN_IN_PROGRESS(active_run_id)、STALE_VERSION(expected/current 双版本，未提供的预期项为 null)、PLAN_MISMATCH(planned_max_workers,requested_max_workers)；503 STORAGE_UNAVAILABLE(run_id 可空)。TaskReadFailure 或普通扫描异常走节点 FAILED，HTTP 启动已接受；StateStoreFailure 由协调器记录，健康检查和新写请求按 503 响应。

## 8. 交付与独立验收

根目录独立测试 39 个编号/38 个 pytest 方法（E03/E04 合并）；工程师在 backend/tests 补纯模块与 H01–H07，验收员独立走 M01–M09。内部测试不把生产输出当预期。除 TC-D01，另核对 §5 的 R2 下边界和 R2+R3 两行样本。改图后熔断、T5 单点、双来源 CORS、持续存储故障另作对应专项断言。另注入后台任务安排失败，断言 202 返回可查 ID、六项 SKIPPED、终态 seq=7、下一轮可成功。先在项目根运行 `python -m pytest tests/test_backend_acceptance.py -v`，再进入 backend 运行 `python -m pytest tests -v`。将运行 ID、输入版本、期望/实际及失败证据对应到交付版。

黄金链：默认成功 R1 有明细 → R2 注入 T2 故障 → 运行期间 latest 与 SSE 重连恢复 R2 → T4/T6 跳过、T3/T5 完成、R2 无扫描 → 回查 R1 内容不变。扩展证据覆盖输入互斥、读快照并发提交、真实扫描异常、末次事务回滚、已全成功但未收口的遗留记录。接口验收另查 execute(tasks=草稿)、布尔/字符串并发数均返回 400 且无新 run；演练终态主动关闭订阅及服务恢复后按原 ID 重订。H05/H06 验证冻结时订阅退出、未知 ID 获真实 HTTP 404、失败首帧获 503、队列均无遗留。用可控屏障验证增量顺序；测试订阅若晚于变化，识别首帧已有该状态。现有独立套件仍须按原样运行，偶发失败记录首帧与序号交验收方复核。手验状态与运行记录待实现后填写。交接分别保存后端 t0/t1/t2 记录和联调负责人按相同起点测得的完整工作台用时。
