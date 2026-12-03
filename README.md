# FinBatch Workbench · 金融日终风控调度工作台

这套工作台把六个有前后依赖的日终任务放在同一屏。用户可以按通道数预演排期、启动批次，再查看风控结果。T4 直接扫描 SQLite 中的模拟交易流水。点开一条异常明细，可以看到交易金额、账户风险等级和命中的规则。

## 本地启动

环境为 Windows PowerShell、Python 3.12、Node.js 22.12 或更高版本。首次安装依赖需要联网。在项目根目录打开两个终端。

**终端一 · 启动后端**

```powershell
cd backend
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

如果本机通过 `python` 启动 Python 3.12，把建环境那行换成 `python -m venv .venv`。使用 uv 管理已安装的 Python 时，可用 `& (uv python find 3.12) -m venv .venv`。

**终端二 · 启动前端**

```powershell
cd frontend
npm.cmd ci
npm.cmd run dev
```

打开[本地工作台](http://127.0.0.1:5173)。首次启动会自动创建 `backend/data/finbatch.db`，写入 3,000 笔模拟流水和六个默认任务。Vite 把页面的 `/api` 请求和 SSE 事件流代理到 8000 端口。可从页面同源的[健康检查](http://127.0.0.1:5173/api/health)确认连接。下次使用时，在两个终端分别执行最后一条启动命令即可。沿用同一数据库会保留配置和历史批次。

## 从预演到回看

| 操作 | 在页面上核对什么 |
| --- | --- |
| **1. 看默认排期** | 新库默认 3,000 笔、2 通道。并行预计 **4.40 s**，串行 **6.60 s**，加速比 **1.50×**。点「关键路径」可看到 T1 → T3 → T4 → T6。 |
| **2. 启动正常批次** | 点「启动运行」。右侧切到「运行实况」，显示实际用时和正在执行的节点。T4 完成后，可展开异常明细，查看每笔交易命中的规则。 |
| **3. 启动故障批次** | 返回配置，在图顶部的「故障演练」选中 T2，再启动。默认依赖下，T2 失败，T4、T6 跳过，T3、T5 仍成功。运行中刷新也能回到同一批次。 |
| **4. 比较两轮结果** | 返回配置，点「历史风控结果」。成功轮显示命中笔数，刚才的故障轮显示「本轮未扫描」。打开详情可查看该轮冻结的依赖图、排期和结果。返回配置会保留正在编辑的草稿。 |

**试改排期。** 将并发通道改为 1，预计用时变为 6.60 s，依赖关键路径仍为 4.40 s。切回 2 通道，将交易流水改为 1,750 笔，经 T4、T5 的两条关键路径均为 3.90 s。修改流水笔数会重新生成当前数据，已有批次仍保留原结果。

**试改依赖。** 点 T1 并勾选 T6，页面会标出循环依赖。取消勾选即可恢复排期。编辑节点会自动预演，点「保存修改」才写入配置。比如把 T4 改成只依赖 T3、保存，再让 T2 失败，整批仍为失败，另外五个节点都能成功，T4 的扫描结果也会保留。

## 真实运行记录与截图

以下两轮来自同一个独立 SQLite 库，均使用默认依赖、3,000 笔流水和 2 个通道。第一、二张截图是同一成功批次的运行中和结束画面。

| 截图 | 本轮实测 |
| --- | --- |
| [① T4 与 T5 并发执行](frontend/evidence/submission/01-parallel.png) | 两个节点同时显示「运行中」，右栏显示各自已用时间。 |
| [② 成功批次的风控明细](frontend/evidence/submission/02-risk-result.png) | `run_abfe1c55e2984435b8a610a87022ed2e` · 批次用时 **4.56 s**。扫描 **3,000 笔**，去重命中 **188 笔**，命中金额 **¥151,116,511.58**。 |
| [③ T2 故障后的节点状态](frontend/evidence/submission/03-t2-failure.png) | `run_766e5045445845738f4f8cbe9f7368a3` · 批次用时 **3.41 s**。T3、T5 成功，T4、T6 未执行，风控结果为「本轮未扫描」。 |

成功轮中，高风险账户大额交易命中 94 笔，超大额转账命中 94 笔，中风险账户异常大额交易命中 47 笔。同一笔交易可命中多条规则，因此三个计数相加为 235 次，去重后为 188 笔。金额以整数分按交易累计，已与原始流水独立对账。T4 成功扫描且零命中时，页面显示 0 笔。T4 成功后下游失败时，历史记录仍保留扫描结果。

![成功批次画面，左侧为依赖图和通道排期，右侧为命中金额、规则次数和异常交易明细](frontend/evidence/submission/02-risk-result.png)

## 自动化验收

| 验证范围 | 实测结果 |
| --- | --- |
| 独立后端验收 | **38 项通过**（81.16 s），覆盖 39 个用例编号。通过 HTTP、SSE 和进程重启验证接口行为。 |
| 后端内部测试 | **68 项通过**（75.70 s），覆盖关键路径与排期、冻结依赖图上的故障传播、事务与恢复、金额对账和历史分页。 |
| 前端与联调 | 类型检查、生产构建、独立测试服务的浏览器套件均通过。生产前端连接真实 FastAPI 和 SQLite 后，完整浏览器套件也已通过，覆盖运行中刷新、历史回看和返回草稿。 |

**后端测试** · 完成依赖安装后，从项目根目录执行。两组测试各自使用临时数据库。

```powershell
.\backend\.venv\Scripts\python.exe -m pytest tests/test_backend_acceptance.py -v
Push-Location backend
.\.venv\Scripts\python.exe -m pytest tests -v
Pop-Location
```

**前端测试** · 在 `frontend` 目录执行。浏览器套件默认用随机端口启动独立的内存 HTTP/SSE 服务。支持已安装的 Chrome、Edge 或 Playwright Chromium。缺少浏览器时先运行 `npx.cmd playwright install chromium`。

```powershell
npm.cmd run typecheck
npm.cmd run build
npm.cmd run test:browser
```

<details>
<summary>在真实 FastAPI 与 SQLite 上复跑完整浏览器套件</summary>

套件从无历史记录的默认配置开始，会调整流水和任务并执行多个批次。完成依赖安装后，从项目根目录打开三个新的 PowerShell 终端，使用单独的端口和数据库。

**终端一 · 测试后端**

```powershell
cd backend
$env:FINBATCH_DB_PATH = Join-Path $env:TEMP ("finbatch-e2e-" + [guid]::NewGuid() + ".db")
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8100
```

**终端二 · 前端生产预览**

```powershell
cd frontend
$env:FINBATCH_API_TARGET = "http://127.0.0.1:8100"
npm.cmd run build
npm.cmd run preview -- --host 127.0.0.1 --port 5174 --strictPort
```

**终端三 · 浏览器验收**

```powershell
cd frontend
$env:BASE_URL = "http://127.0.0.1:5174"
npm.cmd run test:browser
```

运行截图默认写入 `frontend/screenshots/`。可设置 `SCREENSHOT_DIR` 更换目录。完成后在前两个终端按 Ctrl+C 关闭测试服务。

</details>

## 设计与验收资料

开发从人工预设验收场景开始。后端方案经过十轮独立评审后定稿，前端依据 Figma 草图与接口文档并行实现。交卷前再由空白上下文的子代理按 README 实跑、查看截图并核对结果。开发分工、界面选型、AI 协作过程以及数据流图、任务状态机图见[设计与开发复盘](DESIGN.md)。

- [后端接口规格](docs/BACKEND_SPEC.md)和[历史列表接口](docs/历史风控列表接口需求.md)说明请求、响应与分页。
- [验收用例矩阵](docs/TEST_CASES.md)列出默认排期、故障注入、重启恢复与金额对账等场景的预期结果。
