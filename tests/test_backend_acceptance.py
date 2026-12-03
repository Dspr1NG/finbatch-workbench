"""FinBatch Workbench — 后端黑盒契约与全量验收测试套件（兜底测试）.

覆盖 docs/TEST_CASES.md 中全部 35 条测试用例（A ~ G 组），包括：
- 启动自动初始化与数据分布
- 任务配置管理与 T4 只读耗时
- 环检测（含依赖方向与执行边）、CPM 与 max_workers 排期分离、并列关键路径
- T4 真实风控扫描与分位精确对账（多规则重叠去重）
- 异步并发状态机、确定性补时、各节点单点故障熔断与整批终态时机
- 落库优先于通知、版本锁防漂移、并发双击原子互斥、运行期写锁
- SSE 首帧快照 + seq 单调递增 + 断线重连 + 首要黄金验收用例 + 进程重启收口
"""

from __future__ import annotations

import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
import pytest

from conftest import (
    BackendServer,
    collect_sse_until_finished,
    iter_sse_messages,
    start_backend_server,
    wait_run_terminal,
)

DEFAULT_TASKS_SPEC = [
    {"task_id": "T1", "name": "行情数据同步", "estimated_ms": 800, "dependencies": [], "is_dynamic": False},
    {"task_id": "T2", "name": "交易流水清洗", "estimated_ms": 1200, "dependencies": ["T1"], "is_dynamic": False},
    {"task_id": "T3", "name": "账户持仓核算", "estimated_ms": 1500, "dependencies": ["T1"], "is_dynamic": False},
    {"task_id": "T4", "name": "高风险交易规则扫描", "estimated_ms": 1500, "dependencies": ["T2", "T3"], "is_dynamic": True},
    {"task_id": "T5", "name": "资金流动性评估", "estimated_ms": 1000, "dependencies": ["T3"], "is_dynamic": False},
    {"task_id": "T6", "name": "日终风控报表归档", "estimated_ms": 600, "dependencies": ["T4", "T5"], "is_dynamic": False},
]


def _make_draft(overrides: dict[str, dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    overrides = overrides or {}
    result = []
    for item in DEFAULT_TASKS_SPEC:
        row = {
            "task_id": item["task_id"],
            "estimated_ms": None if item["is_dynamic"] else item["estimated_ms"],
            "dependencies": list(item["dependencies"]),
        }
        if item["task_id"] in overrides:
            row.update(overrides[item["task_id"]])
        result.append(row)
    return result


def _set_fast_tasks(client: httpx.Client) -> dict[str, Any]:
    """Shrink non-dynamic durations to keep execution tests crisp while preserving DAG topology."""
    fast_payload = {
        "tasks": _make_draft(
            {
                "T1": {"estimated_ms": 150},
                "T2": {"estimated_ms": 250},
                "T3": {"estimated_ms": 450},
                "T5": {"estimated_ms": 300},
                "T6": {"estimated_ms": 150},
            }
        )
    }
    resp = client.put("/api/tasks", json=fast_payload)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _nodes_by_id(run: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {n["task_id"]: n for n in run["nodes"]}


def _replace_transactions_in_db(db_path: Path, rows: list[tuple[str, str, str, int, str]]) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("DELETE FROM transactions")
        conn.executemany(
            "INSERT INTO transactions (tx_id, account_id, tx_type, amount_cents, risk_level) "
            "VALUES (?, ?, ?, ?, ?)",
            rows,
        )
        conn.commit()
    finally:
        conn.close()


# =============================================================================
# A. 启动初始化与模拟数据准备
# =============================================================================


class TestGroupADataInit:
    def test_tc_a01_auto_init_on_startup(self, client: httpx.Client) -> None:
        resp = client.get("/api/health")
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ok"
        assert body["initialized"] is True
        assert body["data_version"] == 1
        assert body["config_version"] == 1
        assert body["active_run_id"] is None

    def test_tc_a02_default_data_summary_and_t4_formula(self, client: httpx.Client) -> None:
        resp = client.get("/api/data/summary")
        assert resp.status_code == 200
        body = resp.json()
        assert body["data_version"] == 1
        assert body["config_version"] == 1
        assert body["tx_count"] == 3000
        assert sum(body["by_risk_level"].values()) == 3000
        assert set(body["by_risk_level"].keys()) == {"低", "中", "高"}
        assert sum(body["by_tx_type"].values()) == 3000
        assert set(body["by_tx_type"].keys()) == {"买入", "卖出", "转账"}
        assert body["t4_estimated_ms"] == 1500
        assert "1500" in body["t4_estimate_formula"]

    def test_tc_a03_sqlite_transactions_validity_and_overlap_samples(
        self, server: BackendServer
    ) -> None:
        conn = sqlite3.connect(str(server.db_path))
        try:
            rows = conn.execute(
                "SELECT tx_id, account_id, tx_type, amount_cents, risk_level FROM transactions"
            ).fetchall()
        finally:
            conn.close()

        assert len(rows) == 3000
        tx_ids = [r[0] for r in rows]
        assert len(set(tx_ids)) == 3000

        rule1 = 0
        rule2 = 0
        rule3 = 0
        overlap_r1_r2 = 0
        for tx_id, account_id, tx_type, amount_cents, risk_level in rows:
            assert tx_id and account_id
            assert tx_type in ("买入", "卖出", "转账")
            assert risk_level in ("低", "中", "高")
            assert isinstance(amount_cents, int) and amount_cents > 0

            hit1 = risk_level == "高" and amount_cents >= 10_000_000
            hit2 = tx_type == "转账" and amount_cents >= 50_000_000
            hit3 = risk_level == "中" and amount_cents >= 30_000_000
            if hit1:
                rule1 += 1
            if hit2:
                rule2 += 1
            if hit3:
                rule3 += 1
            if hit1 and hit2:
                overlap_r1_r2 += 1

        assert rule1 > 0, "默认数据应包含命中规则 1（高危大额）的样本"
        assert rule2 > 0, "默认数据应包含命中规则 2（超大额转账）的样本"
        assert rule3 > 0, "默认数据应包含命中规则 3（中危大额）的样本"
        assert overlap_r1_r2 > 0, "默认数据应包含同时命中规则 1 与规则 2 的重叠样本"

    def test_tc_a04_init_count_boundaries_and_version_increment(self, client: httpx.Client) -> None:
        for invalid_count in (999, 5001, 0, -10):
            resp = client.post("/api/data/init", json={"count": invalid_count})
            assert resp.status_code == 400, f"count={invalid_count} 应被拦截: {resp.text}"
            assert resp.json()["code"] == "INVALID_PARAMETER"

        r1 = client.post("/api/data/init", json={"count": 1000})
        assert r1.status_code == 200, r1.text
        b1 = r1.json()
        assert b1["tx_count"] == 1000
        assert b1["t4_estimated_ms"] == 700
        assert b1["data_version"] == 2

        r2 = client.post("/api/data/init", json={"count": 5000})
        assert r2.status_code == 200, r2.text
        b2 = r2.json()
        assert b2["tx_count"] == 5000
        assert b2["t4_estimated_ms"] == 2300
        assert b2["data_version"] == 3

    def test_tc_a05_seed_reproducibility_and_reset_tasks(self, client: httpx.Client) -> None:
        r1 = client.post("/api/data/init", json={"count": 2000, "seed": 42})
        assert r1.status_code == 200
        s1 = r1.json()

        # Modify a task first, then re-init with same seed & reset_tasks=True
        put_resp = client.put("/api/tasks", json={"tasks": _make_draft({"T2": {"estimated_ms": 2000}})})
        assert put_resp.status_code == 200
        cfg_ver_after_put = put_resp.json()["config_version"]

        r2 = client.post("/api/data/init", json={"count": 2000, "seed": 42, "reset_tasks": True})
        assert r2.status_code == 200
        s2 = r2.json()
        assert s2["by_risk_level"] == s1["by_risk_level"]
        assert s2["by_tx_type"] == s1["by_tx_type"]
        assert s2["config_version"] == cfg_ver_after_put + 1

        tasks = {t["task_id"]: t for t in client.get("/api/tasks").json()["tasks"]}
        assert tasks["T2"]["estimated_ms"] == 1200


# =============================================================================
# B. 任务配置管理与校验
# =============================================================================


class TestGroupBTaskConfigs:
    def test_tc_b01_default_six_tasks(self, client: httpx.Client) -> None:
        resp = client.get("/api/tasks")
        assert resp.status_code == 200
        body = resp.json()
        assert body["config_version"] == 1
        assert body["data_version"] == 1
        assert body["tx_count"] == 3000

        tasks = body["tasks"]
        assert [t["task_id"] for t in tasks] == ["T1", "T2", "T3", "T4", "T5", "T6"]
        for actual, expected in zip(tasks, DEFAULT_TASKS_SPEC):
            assert actual["name"] == expected["name"]
            assert actual["estimated_ms"] == expected["estimated_ms"]
            assert actual["dependencies"] == expected["dependencies"]
            assert actual["is_dynamic"] is expected["is_dynamic"]

    def test_tc_b02_update_tasks_and_deduplicate_dependencies(self, client: httpx.Client) -> None:
        payload = {
            "tasks": _make_draft(
                {
                    "T2": {"estimated_ms": 2200, "dependencies": ["T1", "T1"]},
                    "T5": {"dependencies": ["T1", "T3", "T1"]},
                }
            )
        }
        resp = client.put("/api/tasks", json=payload)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["config_version"] == 2

        by_id = {t["task_id"]: t for t in body["tasks"]}
        assert by_id["T2"]["estimated_ms"] == 2200
        assert by_id["T2"]["dependencies"] == ["T1"]
        assert sorted(by_id["T5"]["dependencies"]) == ["T1", "T3"]

    def test_tc_b03_t4_dependencies_editable_duration_readonly(self, client: httpx.Client) -> None:
        payload = {
            "tasks": _make_draft(
                {
                    "T4": {"dependencies": ["T2"], "estimated_ms": 9999},
                }
            )
        }
        resp = client.put("/api/tasks", json=payload)
        assert resp.status_code == 200, resp.text
        by_id = {t["task_id"]: t for t in resp.json()["tasks"]}
        assert by_id["T4"]["dependencies"] == ["T2"]
        assert by_id["T4"]["is_dynamic"] is True
        assert by_id["T4"]["estimated_ms"] == 1500, "T4 耗时必须由公式动态生成，前端传入值不可覆盖"

    def test_tc_b04_invalid_task_updates_rejected_without_mutation(
        self, client: httpx.Client
    ) -> None:
        # 1. Missing task
        r_missing = client.put("/api/tasks", json={"tasks": _make_draft()[:5]})
        assert r_missing.status_code == 400

        # 2. Non-existent dependency
        r_dep = client.put("/api/tasks", json={"tasks": _make_draft({"T2": {"dependencies": ["T99"]}})})
        assert r_dep.status_code == 400
        assert r_dep.json()["code"] == "INVALID_DEPENDENCY"

        # 3. Duration out of range
        for bad_ms in (99, 10001):
            r_dur = client.put("/api/tasks", json={"tasks": _make_draft({"T2": {"estimated_ms": bad_ms}})})
            assert r_dur.status_code == 400
            assert r_dur.json()["code"] == "INVALID_DURATION"

        # 4. Cycle in PUT
        r_cycle = client.put("/api/tasks", json={"tasks": _make_draft({"T1": {"dependencies": ["T6"]}})})
        assert r_cycle.status_code == 400
        assert r_cycle.json()["code"] == "CYCLE_DETECTED"

        # Verify persisted config untouched
        current = client.get("/api/tasks").json()
        assert current["config_version"] == 1
        assert {t["task_id"]: t for t in current["tasks"]}["T1"]["dependencies"] == []

    def test_tc_b05_reset_tasks(self, client: httpx.Client) -> None:
        assert client.put("/api/tasks", json={"tasks": _make_draft({"T2": {"estimated_ms": 2500}})}).status_code == 200
        resp = client.post("/api/tasks/reset")
        assert resp.status_code == 200
        body = resp.json()
        assert body["config_version"] == 3
        assert {t["task_id"]: t for t in body["tasks"]}["T2"]["estimated_ms"] == 1200


# =============================================================================
# C. 环检测与 Dry-Run 预演排期
# =============================================================================


class TestGroupCDryRunAndCycles:
    def _assert_schedule_invariants(self, dry_run: dict[str, Any]) -> None:
        sched = {item["task_id"]: item for item in dry_run["schedule"]}
        assert len(sched) == 6
        for item in sched.values():
            assert item["planned_end_ms"] - item["planned_start_ms"] == item["estimated_ms"]
            assert 1 <= item["worker_slot"] <= dry_run["max_workers"]
            for dep in item["dependencies"]:
                assert sched[dep]["planned_end_ms"] <= item["planned_start_ms"]

        # Same worker_slot must have non-overlapping intervals
        by_slot: dict[int, list[tuple[int, int, str]]] = {}
        for item in sched.values():
            by_slot.setdefault(item["worker_slot"], []).append(
                (item["planned_start_ms"], item["planned_end_ms"], item["task_id"])
            )
        for slot, intervals in by_slot.items():
            intervals.sort()
            for (s1, e1, t1), (s2, e2, t2) in zip(intervals, intervals[1:]):
                assert e1 <= s2, f"worker_slot={slot} 存在时间重叠: {t1}[{s1},{e1}] vs {t2}[{s2},{e2}]"

        assert max(i["planned_end_ms"] for i in sched.values()) == dry_run["parallel_total_ms"]

    def test_tc_c01_default_3000_workers_2(self, client: httpx.Client) -> None:
        resp = client.post("/api/dag/dry-run", json={"max_workers": 2})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["is_draft"] is False
        assert body["tx_count"] == 3000
        assert body["serial_total_ms"] == 6600
        assert body["parallel_total_ms"] == 4400
        assert body["cpm_min_total_ms"] == 4400
        assert body["saved_ms"] == 2200
        assert body["speedup_ratio"] == 1.5
        assert body["critical_paths"] == [["T1", "T3", "T4", "T6"]]
        assert set(body["critical_nodes"]) == {"T1", "T3", "T4", "T6"}
        assert body["critical_edges"] == [["T1", "T3"], ["T3", "T4"], ["T4", "T6"]]
        self._assert_schedule_invariants(body)

    def test_tc_c02_workers_1_separates_parallel_schedule_from_cpm(
        self, client: httpx.Client
    ) -> None:
        resp = client.post("/api/dag/dry-run", json={"max_workers": 1})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["serial_total_ms"] == 6600
        assert body["parallel_total_ms"] == 6600
        assert body["cpm_min_total_ms"] == 4400, "max_workers=1 时依赖图关键路径长度仍应保持 4400"
        assert body["saved_ms"] == 0
        assert body["speedup_ratio"] == 1.0
        self._assert_schedule_invariants(body)

        ordered = [s["task_id"] for s in sorted(body["schedule"], key=lambda x: x["planned_start_ms"])]
        assert ordered == ["T1", "T3", "T2", "T4", "T5", "T6"]

    def test_tc_c03_tied_critical_paths_at_1750_transactions(self, client: httpx.Client) -> None:
        r_init = client.post("/api/data/init", json={"count": 1750})
        assert r_init.status_code == 200
        assert r_init.json()["t4_estimated_ms"] == 1000

        r_w2 = client.post("/api/dag/dry-run", json={"max_workers": 2})
        assert r_w2.status_code == 200
        b2 = r_w2.json()
        assert b2["cpm_min_total_ms"] == 3900
        assert b2["parallel_total_ms"] == 3900
        assert b2["critical_paths"] == [
            ["T1", "T3", "T4", "T6"],
            ["T1", "T3", "T5", "T6"],
        ]
        assert set(b2["critical_nodes"]) == {"T1", "T3", "T4", "T5", "T6"}
        expected_edges = {("T1", "T3"), ("T3", "T4"), ("T3", "T5"), ("T4", "T6"), ("T5", "T6")}
        assert {tuple(e) for e in b2["critical_edges"]} == expected_edges
        self._assert_schedule_invariants(b2)

        # Tie-breaking order when max_workers=1: T4 and T5 both have longest_to_end=1600 -> T4 before T5
        r_w1 = client.post("/api/dag/dry-run", json={"max_workers": 1})
        assert r_w1.status_code == 200
        b1 = r_w1.json()
        assert b1["cpm_min_total_ms"] == 3900
        assert b1["parallel_total_ms"] == b1["serial_total_ms"] == 6100
        ordered = [s["task_id"] for s in sorted(b1["schedule"], key=lambda x: x["planned_start_ms"])]
        assert ordered.index("T4") < ordered.index("T5")

    def test_tc_c04_dynamic_critical_path_switch_and_draft_isolation(
        self, client: httpx.Client
    ) -> None:
        # 1. 1,000 rows -> T4=700ms < T5=1000ms -> critical path shifts to T1->T3->T5->T6
        assert client.post("/api/data/init", json={"count": 1000}).status_code == 200
        r_small = client.post("/api/dag/dry-run", json={"max_workers": 2})
        assert r_small.status_code == 200
        assert r_small.json()["critical_paths"] == [["T1", "T3", "T5", "T6"]]

        # 2. Draft changes T2=2200ms without mutating saved config
        draft = _make_draft({"T2": {"estimated_ms": 2200}})
        r_draft = client.post("/api/dag/dry-run", json={"max_workers": 2, "tasks": draft})
        assert r_draft.status_code == 200
        b_draft = r_draft.json()
        assert b_draft["is_draft"] is True
        assert b_draft["critical_paths"] == [["T1", "T2", "T4", "T6"]]
        self._assert_schedule_invariants(b_draft)

        # Saved T2 must still be 1200ms
        saved = {t["task_id"]: t for t in client.get("/api/tasks").json()["tasks"]}
        assert saved["T2"]["estimated_ms"] == 1200

    def test_tc_c05_draft_cycle_detection_and_direction_consistency(
        self, client: httpx.Client
    ) -> None:
        cases = [
            ("self_loop", _make_draft({"T1": {"dependencies": ["T1"]}}), {"T1"}),
            (
                "two_node_loop",
                _make_draft(
                    {
                        "T2": {"dependencies": ["T1", "T3"]},
                        "T3": {"dependencies": ["T1", "T2"]},
                    }
                ),
                {"T2", "T3"},
            ),
            ("long_loop", _make_draft({"T1": {"dependencies": ["T6"]}}), None),
        ]

        for label, draft, expected_nodes in cases:
            deps_map = {t["task_id"]: set(t["dependencies"]) for t in draft}
            resp = client.post("/api/dag/dry-run", json={"max_workers": 2, "tasks": draft})
            assert resp.status_code == 400, f"[{label}] 应拦截成环草稿: {resp.text}"
            err = resp.json()
            assert err["code"] == "CYCLE_DETECTED"
            assert "依赖" in err["message"], f"[{label}] 错误信息需明确依赖方向: {err['message']}"

            details = err["details"]
            dep_chain = details["dependency_chain"]
            cycle_nodes = details["cycle_nodes"]
            cycle_edges = details["cycle_edges"]

            assert len(dep_chain) >= 2 and dep_chain[0] == dep_chain[-1]
            # Validate dependency direction: for every consecutive (a, b), b in deps[a]
            for a, b in zip(dep_chain, dep_chain[1:]):
                assert b in deps_map[a], f"[{label}] dependency_chain 方向错: {a} 不依赖 {b}"

            # Validate execution edges direction: [upstream, downstream] means upstream in deps[downstream]
            assert len(cycle_edges) == len(dep_chain) - 1
            for up, down in cycle_edges:
                assert up in deps_map[down], f"[{label}] cycle_edges 方向错: {down} 不依赖 {up}"

            assert set(cycle_nodes) == set(dep_chain[:-1])
            if expected_nodes is not None:
                assert set(cycle_nodes) == expected_nodes

        # Saved config remains completely valid
        saved = {t["task_id"]: t for t in client.get("/api/tasks").json()["tasks"]}
        assert saved["T1"]["dependencies"] == []

    def test_tc_c06_invalid_max_workers(self, client: httpx.Client) -> None:
        for bad_w in (0, 7, -1):
            resp = client.post("/api/dag/dry-run", json={"max_workers": bad_w})
            assert resp.status_code == 400
            assert resp.json()["code"] == "INVALID_PARAMETER"

    def test_tc_c07_custom_wide_dag_schedule_invariants(self, client: httpx.Client) -> None:
        # Make T2, T3, T5 all depend only on T1 (width=3) and verify workers=2 vs 3
        draft = _make_draft({"T5": {"dependencies": ["T1"]}})
        for w in (1, 2, 3, 6):
            resp = client.post("/api/dag/dry-run", json={"max_workers": w, "tasks": draft})
            assert resp.status_code == 200
            self._assert_schedule_invariants(resp.json())


# =============================================================================
# D. T4 真实风控扫描与精确分位对账
# =============================================================================


class TestGroupDRiskReconciliation:
    def test_tc_d01_handcrafted_overlap_and_boundary_reconciliation(
        self, server: BackendServer, client: httpx.Client
    ) -> None:
        _set_fast_tasks(client)
        _replace_transactions_in_db(
            server.db_path,
            [
                # Hit Rule 1 + Rule 2 (overlap!)
                ("TX-01", "ACC-01", "转账", 60_000_000, "高"),
                # Hit Rule 1 exact boundary (100,000.00 yuan)
                ("TX-02", "ACC-02", "买入", 10_000_000, "高"),
                # Miss Rule 1 by 1 cent
                ("TX-03", "ACC-03", "卖出", 9_999_999, "高"),
                # Hit Rule 3 exact boundary (300,000.00 yuan)
                ("TX-04", "ACC-04", "买入", 30_000_000, "中"),
                # Miss Rule 3 by 1 cent
                ("TX-05", "ACC-05", "卖出", 29_999_999, "中"),
                # Hit Rule 2 exact boundary (500,000.00 yuan, low risk transfer)
                ("TX-06", "ACC-06", "转账", 50_000_000, "低"),
                # Miss all rules (800,000.00 yuan but low risk non-transfer)
                ("TX-07", "ACC-07", "买入", 80_000_000, "低"),
            ],
        )

        exec_resp = client.post("/api/dag/execute", json={"max_workers": 2})
        assert exec_resp.status_code == 202, exec_resp.text
        run = wait_run_terminal(server.base_url, exec_resp.json()["run_id"])
        assert run["status"] == "SUCCESS"

        risk = run["risk_scan_result"]
        assert risk is not None
        assert risk["total_scanned"] == 7
        assert risk["flagged_count"] == 4
        assert risk["flagged_rate"] == round(4 / 7, 4)
        assert risk["flagged_total_amount_cents"] == 150_000_000
        assert risk["rule_hit_counts"] == {
            "HIGH_RISK_LARGE_TX": 2,
            "SUPER_LARGE_TRANSFER": 2,
            "MEDIUM_RISK_ABNORMAL": 1,
        }
        assert risk["by_risk_level"] == {"低": 1, "中": 1, "高": 2}
        assert risk["by_tx_type"] == {"买入": 2, "卖出": 0, "转账": 2}

        anomalies = risk["top_anomalies"]
        assert [a["tx_id"] for a in anomalies] == ["TX-01", "TX-06", "TX-04", "TX-02"]
        assert anomalies[0]["hit_rules"] == ["HIGH_RISK_LARGE_TX", "SUPER_LARGE_TRANSFER"]
        assert anomalies[1]["hit_rules"] == ["SUPER_LARGE_TRANSFER"]
        assert anomalies[2]["hit_rules"] == ["MEDIUM_RISK_ABNORMAL"]
        assert anomalies[3]["hit_rules"] == ["HIGH_RISK_LARGE_TX"]

    def test_tc_d02_scanned_with_zero_hits_is_not_null(
        self, server: BackendServer, client: httpx.Client
    ) -> None:
        _set_fast_tasks(client)
        _replace_transactions_in_db(
            server.db_path,
            [
                ("TX-SAFE-1", "ACC-1", "买入", 500_000, "低"),
                ("TX-SAFE-2", "ACC-2", "卖出", 800_000, "中"),
            ],
        )

        exec_resp = client.post("/api/dag/execute", json={"max_workers": 2})
        assert exec_resp.status_code == 202
        run = wait_run_terminal(server.base_url, exec_resp.json()["run_id"])
        assert run["status"] == "SUCCESS"

        risk = run["risk_scan_result"]
        assert risk is not None, "已扫描命中 0 笔时 risk_scan_result 必须为对象而非 null"
        assert risk["total_scanned"] == 2
        assert risk["flagged_count"] == 0
        assert risk["flagged_rate"] == 0.0
        assert risk["flagged_total_amount_cents"] == 0
        assert risk["top_anomalies"] == []

    def test_tc_d03_default_3000_rows_full_reconciliation(
        self, server: BackendServer, client: httpx.Client
    ) -> None:
        _set_fast_tasks(client)
        exec_resp = client.post("/api/dag/execute", json={"max_workers": 2})
        assert exec_resp.status_code == 202
        run = wait_run_terminal(server.base_url, exec_resp.json()["run_id"])
        assert run["status"] == "SUCCESS"

        risk = run["risk_scan_result"]
        assert risk is not None
        assert risk["total_scanned"] == 3000
        assert risk["flagged_count"] > 0
        assert sum(risk["by_risk_level"].values()) == risk["flagged_count"]
        assert sum(risk["by_tx_type"].values()) == risk["flagged_count"]
        assert sum(risk["rule_hit_counts"].values()) >= risk["flagged_count"]
        assert risk["flagged_rate"] == round(risk["flagged_count"] / 3000, 4)

        anomalies = risk["top_anomalies"]
        assert 1 <= len(anomalies) <= 50
        amounts = [a["amount_cents"] for a in anomalies]
        assert amounts == sorted(amounts, reverse=True)


# =============================================================================
# E. 异步执行、确定性补时与故障熔断状态机
# =============================================================================


class TestGroupEExecutionAndFaultPropagation:
    def _assert_skipped_node_fields_clean(self, node: dict[str, Any]) -> None:
        assert node["status"] == "SKIPPED"
        assert node["started_at"] is None
        assert node["finished_at"] is None
        assert node["actual_start_offset_ms"] is None
        assert node["actual_end_offset_ms"] is None
        assert node["actual_ms"] is None
        assert node["scan_ms"] is None
        assert node["message"], "SKIPPED 节点应记录熔断原因"

    def test_tc_e01_normal_execution_and_t4_deterministic_padding(
        self, server: BackendServer, client: httpx.Client
    ) -> None:
        _set_fast_tasks(client)
        # Use 1,000 rows so T4 estimated_ms = 700ms (fast enough for test, clearly padded > scan_ms)
        assert client.post("/api/data/init", json={"count": 1000}).status_code == 200

        exec_resp = client.post("/api/dag/execute", json={"max_workers": 2})
        assert exec_resp.status_code == 202
        run = wait_run_terminal(server.base_url, exec_resp.json()["run_id"])
        assert run["status"] == "SUCCESS"
        assert run["actual_total_ms"] is not None and run["actual_total_ms"] > 0
        assert run["error_message"] is None

        nodes = _nodes_by_id(run)
        for tid, n in nodes.items():
            assert n["status"] == "SUCCESS", f"{tid} 状态异常: {n}"
            assert n["started_at"] is not None and n["finished_at"] is not None
            assert n["actual_ms"] is not None and n["actual_ms"] > 0
            for dep in n["dependencies"]:
                assert (
                    nodes[dep]["actual_end_offset_ms"] <= n["actual_start_offset_ms"] + 15
                ), f"{tid} 在前置 {dep} 完成前启动"

        t4 = nodes["T4"]
        assert t4["estimated_ms"] == 700
        assert t4["scan_ms"] is not None and t4["scan_ms"] >= 1
        assert t4["actual_ms"] >= t4["estimated_ms"] - 50, (
            f"T4 应确定性补时到预估时长: scan_ms={t4['scan_ms']}, actual_ms={t4['actual_ms']}, est={t4['estimated_ms']}"
        )
        assert run["risk_scan_result"] is not None
        assert run["risk_scan_result"]["scan_ms"] == t4["scan_ms"]

    def test_tc_e02_max_workers_1_never_runs_two_nodes_concurrently(
        self, server: BackendServer, client: httpx.Client
    ) -> None:
        _set_fast_tasks(client)
        assert client.post("/api/data/init", json={"count": 1000}).status_code == 200

        exec_resp = client.post("/api/dag/execute", json={"max_workers": 1})
        assert exec_resp.status_code == 202
        run_id = exec_resp.json()["run_id"]
        messages = collect_sse_until_finished(server.base_url, run_id)

        running_set: set[str] = set()
        max_observed_running = 0
        for msg in messages:
            if msg.event == "snapshot":
                running_set = {n["task_id"] for n in msg.data["nodes"] if n["status"] == "RUNNING"}
            elif msg.event == "node_updated":
                node = msg.data["node"]
                if node["status"] == "RUNNING":
                    running_set.add(node["task_id"])
                else:
                    running_set.discard(node["task_id"])
            max_observed_running = max(max_observed_running, len(running_set))

        assert max_observed_running == 1, f"max_workers=1 时观测到并发数={max_observed_running}"

    def test_tc_e03_and_e04_t2_failure_propagation_and_delayed_batch_finish(
        self, server: BackendServer, client: httpx.Client
    ) -> None:
        # Make T3 (600ms) + T5 (350ms) clearly outlive T2 failure (~150ms)
        payload = {
            "tasks": _make_draft(
                {
                    "T1": {"estimated_ms": 150},
                    "T2": {"estimated_ms": 250},
                    "T3": {"estimated_ms": 600},
                    "T5": {"estimated_ms": 350},
                    "T6": {"estimated_ms": 150},
                }
            )
        }
        assert client.put("/api/tasks", json=payload).status_code == 200

        exec_resp = client.post("/api/dag/execute", json={"max_workers": 2, "fail_task_id": "T2"})
        assert exec_resp.status_code == 202
        run_id = exec_resp.json()["run_id"]

        seen_t2_failed = False
        checked_still_running_after_t2_failed = False
        events_order: list[tuple[str, str]] = []

        with httpx.Client(base_url=server.base_url, timeout=20.0) as stream_client:
            with stream_client.stream("GET", f"/api/dag/runs/{run_id}/events") as resp:
                assert resp.status_code == 200
                for msg in iter_sse_messages(resp):
                    if msg.event == "node_updated":
                        tid = msg.data["node"]["task_id"]
                        st = msg.data["node"]["status"]
                        events_order.append((tid, st))
                        if tid == "T2" and st == "FAILED":
                            seen_t2_failed = True
                        if seen_t2_failed and tid in ("T4", "T6") and st == "SKIPPED":
                            # While T3/T5 are still unfinished, run MUST still be RUNNING
                            mid_run = client.get(f"/api/dag/runs/{run_id}").json()["run"]
                            mid_nodes = _nodes_by_id(mid_run)
                            if mid_nodes["T5"]["status"] != "SUCCESS":
                                assert mid_run["status"] == "RUNNING", (
                                    "T2 失败跳过 T4/T6 后，在 T3/T5 未完成前整批必须保持 RUNNING"
                                )
                                checked_still_running_after_t2_failed = True
                    elif msg.event == "run_finished":
                        events_order.append(("RUN", msg.data["status"]))
                        break

        assert seen_t2_failed
        assert checked_still_running_after_t2_failed, "未能在 T2 失败后、T5 完成前验证整批保持 RUNNING"
        # run_finished must come AFTER T5 SUCCESS
        assert events_order.index(("T5", "SUCCESS")) < events_order.index(("RUN", "FAILED"))

        final_run = client.get(f"/api/dag/runs/{run_id}").json()["run"]
        assert final_run["status"] == "FAILED"
        assert final_run["risk_scan_result"] is None
        nodes = _nodes_by_id(final_run)
        assert nodes["T1"]["status"] == "SUCCESS"
        assert nodes["T2"]["status"] == "FAILED"
        assert nodes["T3"]["status"] == "SUCCESS"
        assert nodes["T5"]["status"] == "SUCCESS"
        self._assert_skipped_node_fields_clean(nodes["T4"])
        self._assert_skipped_node_fields_clean(nodes["T6"])
        assert "T2" in nodes["T4"]["message"]
        assert "T2" in nodes["T6"]["message"]

    def test_tc_e05_t1_root_failure_skips_all_downstream(
        self, server: BackendServer, client: httpx.Client
    ) -> None:
        _set_fast_tasks(client)
        resp = client.post("/api/dag/execute", json={"max_workers": 2, "fail_task_id": "T1"})
        assert resp.status_code == 202
        run = wait_run_terminal(server.base_url, resp.json()["run_id"])
        assert run["status"] == "FAILED"
        assert run["risk_scan_result"] is None

        nodes = _nodes_by_id(run)
        assert nodes["T1"]["status"] == "FAILED"
        for tid in ("T2", "T3", "T4", "T5", "T6"):
            self._assert_skipped_node_fields_clean(nodes[tid])

    def test_tc_e06_t3_failure_skips_t4_t5_t6_keeps_t2_success(
        self, server: BackendServer, client: httpx.Client
    ) -> None:
        _set_fast_tasks(client)
        resp = client.post("/api/dag/execute", json={"max_workers": 2, "fail_task_id": "T3"})
        assert resp.status_code == 202
        run = wait_run_terminal(server.base_url, resp.json()["run_id"])
        assert run["status"] == "FAILED"
        assert run["risk_scan_result"] is None

        nodes = _nodes_by_id(run)
        assert nodes["T1"]["status"] == "SUCCESS"
        assert nodes["T2"]["status"] == "SUCCESS"
        assert nodes["T3"]["status"] == "FAILED"
        for tid in ("T4", "T5", "T6"):
            self._assert_skipped_node_fields_clean(nodes[tid])

    def test_tc_e07_t4_self_failure_has_null_risk_result_and_keeps_t5(
        self, server: BackendServer, client: httpx.Client
    ) -> None:
        _set_fast_tasks(client)
        assert client.post("/api/data/init", json={"count": 1000}).status_code == 200
        resp = client.post("/api/dag/execute", json={"max_workers": 2, "fail_task_id": "T4"})
        assert resp.status_code == 202
        run = wait_run_terminal(server.base_url, resp.json()["run_id"])
        assert run["status"] == "FAILED"
        assert run["risk_scan_result"] is None

        nodes = _nodes_by_id(run)
        assert nodes["T1"]["status"] == "SUCCESS"
        assert nodes["T2"]["status"] == "SUCCESS"
        assert nodes["T3"]["status"] == "SUCCESS"
        assert nodes["T4"]["status"] == "FAILED"
        assert nodes["T5"]["status"] == "SUCCESS"
        self._assert_skipped_node_fields_clean(nodes["T6"])

    def test_tc_e08_t6_failure_preserves_t4_risk_scan_result(
        self, server: BackendServer, client: httpx.Client
    ) -> None:
        _set_fast_tasks(client)
        assert client.post("/api/data/init", json={"count": 1000}).status_code == 200
        resp = client.post("/api/dag/execute", json={"max_workers": 2, "fail_task_id": "T6"})
        assert resp.status_code == 202
        run = wait_run_terminal(server.base_url, resp.json()["run_id"])
        assert run["status"] == "FAILED"

        nodes = _nodes_by_id(run)
        for tid in ("T1", "T2", "T3", "T4", "T5"):
            assert nodes[tid]["status"] == "SUCCESS"
        assert nodes["T6"]["status"] == "FAILED"
        assert run["risk_scan_result"] is not None, "T4 成功而 T6 失败时，本轮风控扫描结果仍必须可读"
        assert run["risk_scan_result"]["total_scanned"] == 1000

    def test_tc_e09_persist_before_notify_on_t4_success(
        self, server: BackendServer, client: httpx.Client
    ) -> None:
        _set_fast_tasks(client)
        assert client.post("/api/data/init", json={"count": 1000}).status_code == 200
        resp = client.post("/api/dag/execute", json={"max_workers": 2})
        assert resp.status_code == 202
        run_id = resp.json()["run_id"]

        verified = False
        with httpx.Client(base_url=server.base_url, timeout=20.0) as stream_client:
            with stream_client.stream("GET", f"/api/dag/runs/{run_id}/events") as sse_resp:
                for msg in iter_sse_messages(sse_resp):
                    if (
                        msg.event == "node_updated"
                        and msg.data["node"]["task_id"] == "T4"
                        and msg.data["node"]["status"] == "SUCCESS"
                    ):
                        assert msg.data.get("risk_scan_result") is not None
                        snap = client.get(f"/api/dag/runs/{run_id}").json()["run"]
                        assert _nodes_by_id(snap)["T4"]["status"] == "SUCCESS"
                        assert snap["risk_scan_result"] is not None, (
                            "收到 T4 SUCCESS 事件瞬间查库，必须已落盘完整 risk_scan_result"
                        )
                        verified = True
                    elif msg.event == "run_finished":
                        break
        assert verified


# =============================================================================
# F. 版本防漂移、并发互斥与运行期保护
# =============================================================================


class TestGroupFVersioningAndConcurrency:
    def test_tc_f01_stale_data_version_rejected(self, client: httpx.Client) -> None:
        dry = client.post("/api/dag/dry-run", json={"max_workers": 2}).json()
        assert client.post("/api/data/init", json={"count": 1500}).status_code == 200

        resp = client.post(
            "/api/dag/execute",
            json={
                "max_workers": 2,
                "expected_data_version": dry["data_version"],
                "expected_config_version": dry["config_version"],
            },
        )
        assert resp.status_code == 409
        body = resp.json()
        assert body["code"] == "STALE_VERSION"
        assert body["details"]["current_data_version"] == dry["data_version"] + 1

    def test_tc_f02_stale_config_version_rejected(self, client: httpx.Client) -> None:
        dry = client.post("/api/dag/dry-run", json={"max_workers": 2}).json()
        assert (
            client.put("/api/tasks", json={"tasks": _make_draft({"T1": {"estimated_ms": 500}})}).status_code
            == 200
        )

        resp = client.post(
            "/api/dag/execute",
            json={
                "max_workers": 2,
                "expected_data_version": dry["data_version"],
                "expected_config_version": dry["config_version"],
            },
        )
        assert resp.status_code == 409
        body = resp.json()
        assert body["code"] == "STALE_VERSION"
        assert body["details"]["current_config_version"] == dry["config_version"] + 1

    def test_tc_f03_concurrent_double_click_atomic_mutex(
        self, server: BackendServer, client: httpx.Client
    ) -> None:
        _set_fast_tasks(client)
        assert client.post("/api/data/init", json={"count": 1000}).status_code == 200

        def _fire() -> httpx.Response:
            with httpx.Client(base_url=server.base_url, timeout=10.0) as c:
                return c.post("/api/dag/execute", json={"max_workers": 2})

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(_fire)
            f2 = pool.submit(_fire)
            responses = [f1.result(), f2.result()]

        codes = sorted(r.status_code for r in responses)
        assert codes == [202, 409], f"并发双击应严格一个 202、一个 409，实际: {codes}"

        ok_resp = next(r for r in responses if r.status_code == 202)
        conflict_resp = next(r for r in responses if r.status_code == 409)
        active_id = ok_resp.json()["run_id"]
        assert conflict_resp.json()["code"] == "RUN_IN_PROGRESS"
        assert conflict_resp.json()["details"]["active_run_id"] == active_id

        wait_run_terminal(server.base_url, active_id)

    def test_tc_f04_mutations_blocked_during_active_run(
        self, server: BackendServer, client: httpx.Client
    ) -> None:
        # Keep run alive long enough to test all 3 write locks
        payload = {
            "tasks": _make_draft(
                {
                    "T1": {"estimated_ms": 600},
                    "T2": {"estimated_ms": 400},
                    "T3": {"estimated_ms": 400},
                    "T5": {"estimated_ms": 300},
                    "T6": {"estimated_ms": 200},
                }
            )
        }
        assert client.put("/api/tasks", json=payload).status_code == 200
        assert client.post("/api/data/init", json={"count": 1000}).status_code == 200

        exec_resp = client.post("/api/dag/execute", json={"max_workers": 2})
        assert exec_resp.status_code == 202
        run_id = exec_resp.json()["run_id"]

        r_init = client.post("/api/data/init", json={"count": 2000})
        r_put = client.put("/api/tasks", json=payload)
        r_reset = client.post("/api/tasks/reset")

        for label, resp in (("data/init", r_init), ("tasks PUT", r_put), ("tasks/reset", r_reset)):
            assert resp.status_code == 409, f"运行中调用 {label} 应返回 409: {resp.text}"
            assert resp.json()["code"] == "RUN_IN_PROGRESS"
            assert resp.json()["details"]["active_run_id"] == run_id

        wait_run_terminal(server.base_url, run_id)

        # Once finished, mutations work again
        assert client.post("/api/tasks/reset").status_code == 200
        assert client.post("/api/data/init", json={"count": 1500}).status_code == 200

    def test_tc_f05_invalid_fail_task_id_and_unknown_run(self, client: httpx.Client) -> None:
        r_bad_fail = client.post("/api/dag/execute", json={"max_workers": 2, "fail_task_id": "T9"})
        assert r_bad_fail.status_code == 400
        assert r_bad_fail.json()["code"] == "INVALID_PARAMETER"

        r_404 = client.get("/api/dag/runs/run_does_not_exist")
        assert r_404.status_code == 404
        assert r_404.json()["code"] == "RUN_NOT_FOUND"


# =============================================================================
# G. SSE 实时流、页面刷新恢复与服务重启收口
# =============================================================================


class TestGroupGSSEAndRecovery:
    def test_tc_g01_sse_snapshot_and_strictly_increasing_seq(
        self, server: BackendServer, client: httpx.Client
    ) -> None:
        _set_fast_tasks(client)
        assert client.post("/api/data/init", json={"count": 1000}).status_code == 200
        exec_resp = client.post("/api/dag/execute", json={"max_workers": 2})
        assert exec_resp.status_code == 202
        run_id = exec_resp.json()["run_id"]

        messages = collect_sse_until_finished(server.base_url, run_id)
        assert len(messages) >= 2
        assert messages[0].event == "snapshot"
        prev_seq = messages[0].data["last_seq"]
        assert isinstance(prev_seq, int)

        for msg in messages[1:]:
            assert msg.event in ("node_updated", "run_finished")
            seq = msg.data["seq"]
            assert seq > prev_seq, f"SSE seq 必须严格递增且无重复: {seq} <= {prev_seq}"
            prev_seq = seq

        assert messages[-1].event == "run_finished"
        assert messages[-1].data["status"] == "SUCCESS"

    def test_tc_g02_sse_on_completed_run_closes_cleanly(
        self, server: BackendServer, client: httpx.Client
    ) -> None:
        _set_fast_tasks(client)
        assert client.post("/api/data/init", json={"count": 1000}).status_code == 200
        run_id = client.post("/api/dag/execute", json={"max_workers": 2}).json()["run_id"]
        wait_run_terminal(server.base_url, run_id)

        start = time.monotonic()
        with httpx.Client(base_url=server.base_url, timeout=5.0) as c:
            with c.stream("GET", f"/api/dag/runs/{run_id}/events") as resp:
                assert resp.status_code == 200
                frames = list(iter_sse_messages(resp))
        elapsed = time.monotonic() - start
        assert elapsed < 3.0, "已终态运行的 SSE 应发完快照后立即关闭，不可挂起"
        assert len(frames) >= 1
        assert frames[0].event == "snapshot"
        assert frames[0].data["status"] == "SUCCESS"

    def test_tc_g03_sse_midrun_disconnect_and_reconnect(
        self, server: BackendServer, client: httpx.Client
    ) -> None:
        _set_fast_tasks(client)
        assert client.post("/api/data/init", json={"count": 1000}).status_code == 200
        run_id = client.post("/api/dag/execute", json={"max_workers": 2}).json()["run_id"]

        # First connection: read snapshot + 2 incremental events, then drop
        first_seen_seq = -1
        with httpx.Client(base_url=server.base_url, timeout=10.0) as c1:
            with c1.stream("GET", f"/api/dag/runs/{run_id}/events") as resp1:
                count_inc = 0
                for msg in iter_sse_messages(resp1):
                    if msg.event == "snapshot":
                        first_seen_seq = msg.data["last_seq"]
                    else:
                        first_seen_seq = msg.data["seq"]
                        count_inc += 1
                        if count_inc >= 2 or msg.event == "run_finished":
                            break

        # Reconnect and consume until terminal
        reconnected = collect_sse_until_finished(server.base_url, run_id)
        assert reconnected[0].event == "snapshot"
        snap_seq = reconnected[0].data["last_seq"]
        assert snap_seq >= first_seen_seq

        prev = snap_seq
        for msg in reconnected[1:]:
            assert msg.data["seq"] > prev
            prev = msg.data["seq"]

        final_snap = client.get(f"/api/dag/runs/{run_id}").json()["run"]
        assert final_snap["status"] == "SUCCESS"

    def test_tc_g04_golden_e2e_two_runs_with_midrun_refresh(
        self, server: BackendServer, client: httpx.Client
    ) -> None:
        """首要黄金验收用例：
        1) 第 1 轮成功执行并看到异常明细；
        2) 第 2 轮指定 T2 失败，在执行中途模拟刷新页面（查 /runs/latest + 重连 SSE）；
        3) 刷新后必须回到第 2 轮，最终 T4/T6 SKIPPED、T3/T5 SUCCESS、整批 FAILED、风控结果为 null。
        """
        payload = {
            "tasks": _make_draft(
                {
                    "T1": {"estimated_ms": 150},
                    "T2": {"estimated_ms": 300},
                    "T3": {"estimated_ms": 600},
                    "T5": {"estimated_ms": 350},
                    "T6": {"estimated_ms": 150},
                }
            )
        }
        assert client.put("/api/tasks", json=payload).status_code == 200
        assert client.post("/api/data/init", json={"count": 1000}).status_code == 200

        # Round 1: normal full success
        r1_start = client.post("/api/dag/execute", json={"max_workers": 2})
        assert r1_start.status_code == 202
        run1_id = r1_start.json()["run_id"]
        run1 = wait_run_terminal(server.base_url, run1_id)
        assert run1["status"] == "SUCCESS"
        assert run1["risk_scan_result"] is not None
        assert run1["risk_scan_result"]["total_scanned"] == 1000

        latest_after_r1 = client.get("/api/dag/runs/latest").json()["run"]
        assert latest_after_r1["run_id"] == run1_id
        assert latest_after_r1["risk_scan_result"] is not None

        # Round 2: fail T2, refresh mid-run
        r2_start = client.post("/api/dag/execute", json={"max_workers": 2, "fail_task_id": "T2"})
        assert r2_start.status_code == 202
        run2_id = r2_start.json()["run_id"]
        assert run2_id != run1_id

        # Simulate user refreshing browser mid-run (~350ms in: T1 done, T2 failed/failing, T3 running)
        time.sleep(0.35)
        refreshed_latest = client.get("/api/dag/runs/latest").json()["run"]
        assert refreshed_latest is not None
        assert refreshed_latest["run_id"] == run2_id, "刷新后必须恢复到第 2 轮而非第 1 轮"
        assert refreshed_latest["status"] == "RUNNING"
        assert refreshed_latest["risk_scan_result"] is None, "第 2 轮绝不可串显第 1 轮的风控结果"

        # Re-subscribe SSE for run2 until finished
        sse_msgs = collect_sse_until_finished(server.base_url, run2_id)
        assert sse_msgs[0].event == "snapshot"
        assert sse_msgs[0].data["run_id"] == run2_id
        assert sse_msgs[-1].event == "run_finished"
        assert sse_msgs[-1].data["status"] == "FAILED"

        final_run2 = client.get("/api/dag/runs/latest").json()["run"]
        assert final_run2["run_id"] == run2_id
        assert final_run2["status"] == "FAILED"
        assert final_run2["risk_scan_result"] is None

        nodes = _nodes_by_id(final_run2)
        assert nodes["T1"]["status"] == "SUCCESS"
        assert nodes["T2"]["status"] == "FAILED"
        assert nodes["T3"]["status"] == "SUCCESS"
        assert nodes["T5"]["status"] == "SUCCESS"
        for skipped_id in ("T4", "T6"):
            assert nodes[skipped_id]["status"] == "SKIPPED"
            assert nodes[skipped_id]["started_at"] is None
            assert nodes[skipped_id]["finished_at"] is None
            assert nodes[skipped_id]["actual_ms"] is None

    def test_tc_g05_process_restart_reconciles_interrupted_run(self, tmp_path: Path) -> None:
        db_path = tmp_path / "restart_recovery.db"
        srv1 = start_backend_server(db_path)
        interrupted_run_id: str
        try:
            with httpx.Client(base_url=srv1.base_url, timeout=10.0) as c1:
                # Start a default-duration run (~4.4s) and hard-kill mid-run
                resp = c1.post("/api/dag/execute", json={"max_workers": 2})
                assert resp.status_code == 202
                interrupted_run_id = resp.json()["run_id"]
                time.sleep(0.3)
                mid = c1.get(f"/api/dag/runs/{interrupted_run_id}").json()["run"]
                assert mid["status"] == "RUNNING"
        finally:
            # Hard kill simulates sudden crash / restart while RUNNING
            srv1.stop(force=True)

        # Restart fresh backend process pointing at the same SQLite DB
        srv2 = start_backend_server(db_path)
        try:
            with httpx.Client(base_url=srv2.base_url, timeout=10.0) as c2:
                health = c2.get("/api/health").json()
                assert health["active_run_id"] is None, "重启后不应被遗留 RUNNING 锁死"

                old_run = c2.get(f"/api/dag/runs/{interrupted_run_id}").json()["run"]
                assert old_run["status"] == "FAILED"
                assert old_run["finished_at"] is not None
                assert old_run["error_message"] and "重启" in old_run["error_message"]
                for node in old_run["nodes"]:
                    assert node["status"] in ("SUCCESS", "FAILED", "SKIPPED"), (
                        f"重启收口后节点不可残留 PENDING/RUNNING: {node}"
                    )
                    if node["status"] == "SKIPPED":
                        assert node["started_at"] is None
                        assert node["actual_ms"] is None

                # Confirm a brand new batch can start and finish cleanly right after recovery
                _set_fast_tasks(c2)
                assert c2.post("/api/data/init", json={"count": 1000}).status_code == 200
                new_resp = c2.post("/api/dag/execute", json={"max_workers": 2})
                assert new_resp.status_code == 202
                new_run = wait_run_terminal(srv2.base_url, new_resp.json()["run_id"])
                assert new_run["status"] == "SUCCESS"
        finally:
            srv2.stop()
