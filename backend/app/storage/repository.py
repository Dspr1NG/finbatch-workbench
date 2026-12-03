"""The SQLite adapter. A public operation owns its connection and transaction."""

from __future__ import annotations

import json
import random
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from app.config import default_tasks
from app.domain import StateStoreFailure, TaskReadFailure, check_versions, invalid, utc_now
from app.engine.risk_scanner import estimate_t4_ms
from app.storage.database import Database, SCHEMA


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _generate_transactions(count: int, seed: int | None) -> Iterator[tuple]:
    rng = random.Random(seed)
    levels = ["低"] * 130 + ["中"] * 50 + ["高"] * 20
    rng.shuffle(levels)
    accounts = {level: [i for i, value in enumerate(levels) if value == level]
                for level in ("低", "中", "高")}
    # Exactly one anomaly per 16 rows (rounded up), at seeded positions.
    flagged = set(rng.sample(range(count), (count + 15) // 16))
    anomaly_index = 0
    for i in range(count):
        tx_type = rng.choices(("买入", "卖出", "转账"), weights=(40, 35, 25))[0]
        if i in flagged:
            kind = anomaly_index % 4
            anomaly_index += 1
            level = ("高", "中", "低", "高")[kind]
            account = rng.choice(accounts[level])
            if kind in (2, 3):
                tx_type = "转账"
                amount = rng.randint(50_000_000, 200_000_000)
            elif kind == 1:
                amount = rng.randint(30_000_000, 49_999_999)
            else:
                amount = rng.randint(10_000_000, 49_999_999)
        else:
            account = rng.randrange(len(levels))
            level = levels[account]
            amount = rng.randint(1, 9_999_999)
        yield (f"TX{i + 1:08d}", f"ACC-{1001 + account}", tx_type, amount, level)


class Repository:
    def __init__(self, path: str | Path):
        self.db = Database(path)

    @contextmanager
    def _transaction(self, *, write: bool = False, failure=StateStoreFailure):
        try:
            with self.db.transaction(write=write) as conn:
                yield conn
        except (sqlite3.Error, json.JSONDecodeError) as exc:
            raise failure(str(exc)) from exc

    def open(self) -> None:
        self.db.acquire()
        try:
            with self.db.connect() as conn:
                conn.execute("PRAGMA journal_mode=WAL")
            with self._transaction(write=True) as conn:
                for statement in SCHEMA:
                    conn.execute(statement)
                columns = {col["name"] for col in conn.execute("PRAGMA table_info(execution_runs)")}
                if "fail_task_ids_json" not in columns:
                    conn.execute("ALTER TABLE execution_runs ADD COLUMN fail_task_ids_json TEXT")
                if not self._versions(conn):
                    self._write_tasks(conn, default_tasks())
                    self._replace_transactions(conn, 3000, 0)
                    conn.executemany("INSERT INTO meta_state VALUES (?, '1')",
                                     [("data_version",), ("config_version",)])
                self._recover(conn)
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        self.db.release()

    @staticmethod
    def _versions(conn: sqlite3.Connection) -> dict:
        return {row["key"]: int(row["value"]) for row in conn.execute(
            "SELECT key, value FROM meta_state WHERE key IN ('data_version','config_version')"
        )}

    @staticmethod
    def _bump(conn: sqlite3.Connection, key: str) -> None:
        conn.execute("UPDATE meta_state SET value=value+1 WHERE key=?", (key,))

    @staticmethod
    def _write_tasks(conn: sqlite3.Connection, tasks: list[dict]) -> None:
        conn.executemany(
            """INSERT INTO task_configs
               (task_id, name, description, estimated_ms, dependencies_json, is_dynamic, display_order)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(task_id) DO UPDATE SET
                   dependencies_json=excluded.dependencies_json, estimated_ms=excluded.estimated_ms""",
            [(t["task_id"], t["name"], t["description"], None if t["is_dynamic"] else t["estimated_ms"],
              _json(t["dependencies"]), int(t["is_dynamic"]), int(t["task_id"][1:])) for t in tasks],
        )

    @staticmethod
    def _replace_transactions(conn: sqlite3.Connection, count: int, seed: int | None) -> None:
        conn.execute("DELETE FROM transactions")
        conn.executemany(
            "INSERT INTO transactions(tx_id, account_id, tx_type, amount_cents, risk_level) VALUES(?,?,?,?,?)",
            _generate_transactions(count, seed),
        )

    def _workspace(self, conn: sqlite3.Connection) -> dict:
        versions = self._versions(conn)
        count = conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]
        tasks = []
        for row in conn.execute("SELECT * FROM task_configs ORDER BY display_order"):
            task = dict(row)
            task.pop("display_order")
            task["dependencies"] = json.loads(task.pop("dependencies_json"))
            task["is_dynamic"] = bool(task["is_dynamic"])
            if task["is_dynamic"]:
                task["estimated_ms"] = estimate_t4_ms(count)
            tasks.append(task)
        return {**versions, "tx_count": count, "tasks": tasks}

    def workspace(self) -> dict:
        with self._transaction() as conn:
            return self._workspace(conn)

    def health(self) -> dict:
        with self._transaction() as conn:
            versions = self._versions(conn)
            active = conn.execute(
                "SELECT run_id FROM execution_runs WHERE status='RUNNING' ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
            return {**versions, "status": "ok", "initialized": True,
                    "active_run_id": active[0] if active else None}

    def _summary(self, conn: sqlite3.Connection) -> dict:
        levels = dict.fromkeys(("低", "中", "高"), 0)
        types = dict.fromkeys(("买入", "卖出", "转账"), 0)
        for level, tx_type, n in conn.execute(
            "SELECT risk_level, tx_type, COUNT(*) FROM transactions GROUP BY risk_level, tx_type"
        ):
            levels[level] += n
            types[tx_type] += n
        count = sum(levels.values())
        estimate = estimate_t4_ms(count)
        return {**self._versions(conn), "tx_count": count, "by_risk_level": levels, "by_tx_type": types,
                "t4_estimated_ms": estimate,
                "t4_estimate_formula": f"max(400, round(300 + {count} × 0.4)) = {estimate} ms"}

    def summary(self) -> dict:
        with self._transaction() as conn:
            return self._summary(conn)

    def init_data(self, count: int, reset_tasks: bool, seed: int | None) -> dict:
        with self._transaction(write=True) as conn:
            self._replace_transactions(conn, count, seed)
            self._bump(conn, "data_version")
            if reset_tasks:
                self._write_tasks(conn, default_tasks())
                self._bump(conn, "config_version")
            return self._summary(conn)

    def save_tasks(self, tasks: list[dict], expected_config_version: int | None = None) -> dict:
        with self._transaction(write=True) as conn:
            if expected_config_version is not None:
                check_versions(self._versions(conn), expected_config_version=expected_config_version,
                               message="任务配置版本已变更，请重新读取后再保存")
            self._write_tasks(conn, tasks)
            self._bump(conn, "config_version")
            return self._workspace(conn)

    def reset_tasks(self) -> dict:
        return self.save_tasks(default_tasks())

    def read_transactions(self) -> list[dict]:
        # The scanner calls this on its own thread; the connection never crosses threads.
        with self._transaction(failure=TaskReadFailure) as conn:
            return [dict(row) for row in conn.execute("SELECT * FROM transactions ORDER BY tx_id")]

    def create_run(self, initial: dict, tasks: list[dict], plan: dict) -> None:
        with self._transaction(write=True) as conn:
            conn.execute(
                """INSERT INTO execution_runs
                   (run_id, status, max_workers, fail_task_id, fail_task_ids_json, data_version, config_version, tx_count,
                    serial_total_ms, parallel_total_ms, cpm_min_total_ms, actual_total_ms,
                    tasks_snapshot_json, dry_run_snapshot_json, risk_scan_result_json, error_message,
                    last_seq, created_at, started_at, finished_at)
                   VALUES (:run_id, :status, :max_workers, :fail_task_id, :fail_task_ids_json, :data_version, :config_version,
                           :tx_count, :serial_total_ms, :parallel_total_ms, :cpm_min_total_ms,
                           :actual_total_ms, :tasks_json, :plan_json, NULL, :error_message, :last_seq,
                           :created_at, :started_at, :finished_at)""",
                {**initial, "fail_task_ids_json": _json(initial["fail_task_ids"]),
                 "tasks_json": _json(tasks), "plan_json": _json(plan)},
            )
            conn.executemany(
                """INSERT INTO execution_nodes
                   (run_id, task_id, name, dependencies_json, is_dynamic, status, estimated_ms,
                    planned_start_ms, planned_end_ms, worker_slot, is_critical,
                    actual_start_offset_ms, actual_end_offset_ms, actual_ms, scan_ms, started_at,
                    finished_at, message)
                   VALUES (:run_id, :task_id, :name, :dependencies_json, :is_dynamic, :status,
                           :estimated_ms, :planned_start_ms, :planned_end_ms, :worker_slot,
                           :is_critical, :actual_start_offset_ms, :actual_end_offset_ms, :actual_ms,
                           :scan_ms, :started_at, :finished_at, :message)""",
                [{**node, "run_id": initial["run_id"], "dependencies_json": _json(node["dependencies"])}
                 for node in initial["nodes"]],
            )

    def commit_transition(self, run_id: str, nodes: list[dict], run_fields: dict) -> None:
        """Atomically persist changed nodes, optional result, and the event cursor."""
        fields = dict(run_fields)
        allowed = {"last_seq", "risk_scan_result", "status", "actual_total_ms", "finished_at", "error_message"}
        if fields.keys() - allowed or "last_seq" not in fields:
            raise ValueError("Invalid run transition fields")
        if "risk_scan_result" in fields:
            result = fields.pop("risk_scan_result")
            fields["risk_scan_result_json"] = None if result is None else _json(result)
        with self._transaction(write=True) as conn:
            changes = conn.executemany(
                """UPDATE execution_nodes SET status=:status, message=:message,
                       actual_start_offset_ms=:actual_start_offset_ms, actual_end_offset_ms=:actual_end_offset_ms,
                       actual_ms=:actual_ms, scan_ms=:scan_ms, started_at=:started_at, finished_at=:finished_at
                   WHERE run_id=:run_id AND task_id=:task_id""",
                [{**node, "run_id": run_id} for node in nodes],
            )
            if changes.rowcount != len(nodes):
                raise StateStoreFailure(f"未找到运行节点：{run_id}")
            assignments = ", ".join(f"{key}=:{key}" for key in fields)
            previous_seq = fields["last_seq"] - len(nodes) - int(fields.get("status") in ("SUCCESS", "FAILED"))
            changed = conn.execute(
                f"UPDATE execution_runs SET {assignments} WHERE run_id=:run_id AND last_seq=:previous_seq "
                "AND status='RUNNING'",
                {**fields, "run_id": run_id, "previous_seq": previous_seq},
            )
            if changed.rowcount != 1:
                raise StateStoreFailure(f"运行序号或状态已改变：{run_id}")

    @staticmethod
    def _read_nodes(conn: sqlite3.Connection, run_id: str) -> list[dict]:
        nodes = []
        for row in conn.execute("SELECT * FROM execution_nodes WHERE run_id=? ORDER BY task_id", (run_id,)):
            node = dict(row)
            node.pop("run_id")
            node["dependencies"] = json.loads(node.pop("dependencies_json"))
            node["is_dynamic"] = bool(node["is_dynamic"])
            node["is_critical"] = bool(node["is_critical"])
            nodes.append(node)
        return nodes

    def _detail(self, conn: sqlite3.Connection, row: sqlite3.Row | None) -> dict | None:
        if row is None:
            return None
        run = dict(row)
        stored_ids = run.pop("fail_task_ids_json")
        if stored_ids is None:  # Rows written by the single-fault schema.
            run["fail_task_ids"] = [run["fail_task_id"]] if run["fail_task_id"] else []
        else:
            run["fail_task_ids"] = json.loads(stored_ids)
        run.pop("tasks_snapshot_json")
        plan = json.loads(run.pop("dry_run_snapshot_json"))
        for key in ("critical_paths", "critical_nodes", "critical_edges"):
            run[key] = plan[key]
        result = run.pop("risk_scan_result_json")
        run["risk_scan_result"] = json.loads(result) if result is not None else None
        run["nodes"] = self._read_nodes(conn, run["run_id"])
        return run

    def get_run(self, run_id: str) -> dict | None:
        with self._transaction() as conn:
            row = conn.execute("SELECT * FROM execution_runs WHERE run_id=?", (run_id,)).fetchone()
            return self._detail(conn, row)

    def list_runs(self, limit: int, before: str | None) -> dict:
        with self._transaction() as conn:
            # Runs are appended once. Their insertion order also breaks timestamp ties.
            boundary = ""
            params = []
            if before is not None:
                cursor = conn.execute("SELECT rowid FROM execution_runs WHERE run_id=?", (before,)).fetchone()
                if cursor is None:
                    raise invalid("before", "运行游标不存在")
                boundary = "AND rowid < ?"
                params.append(cursor[0])
            rows = conn.execute(
                f"""SELECT run_id, status, created_at, started_at, actual_total_ms, tx_count, max_workers,
                           json_extract(risk_scan_result_json, '$.flagged_count') AS flagged_count
                    FROM execution_runs WHERE status IN ('SUCCESS', 'FAILED') {boundary}
                    ORDER BY rowid DESC LIMIT ?""",
                (*params, limit + 1),
            ).fetchall()
        return {
            "runs": [dict(row) for row in rows[:limit]],
            "next_cursor": rows[limit - 1]["run_id"] if len(rows) > limit else None,
        }

    def latest(self) -> dict | None:
        with self._transaction() as conn:
            row = conn.execute(
                "SELECT * FROM execution_runs ORDER BY (status='RUNNING') DESC, rowid DESC LIMIT 1"
            ).fetchone()
            return self._detail(conn, row)

    @staticmethod
    def _recover(conn: sqlite3.Connection) -> None:
        interrupted = "服务重启导致运行中断"
        for run_id, seq in conn.execute("SELECT run_id, last_seq FROM execution_runs WHERE status='RUNNING'").fetchall():
            nodes = conn.execute("SELECT * FROM execution_nodes WHERE run_id=?", (run_id,)).fetchall()
            live = [node for node in nodes if node["status"] in ("PENDING", "RUNNING")]
            status = "FAILED"
            error = interrupted
            finished_at = utc_now()
            elapsed = None
            if live:
                for node in live:
                    unstarted = node["status"] == "PENDING"
                    conn.execute(
                        """UPDATE execution_nodes SET status=?, message=?, actual_start_offset_ms=?,
                               started_at=?, finished_at=NULL, actual_end_offset_ms=NULL,
                               actual_ms=NULL, scan_ms=NULL WHERE run_id=? AND task_id=?""",
                        ("SKIPPED" if unstarted else "FAILED", interrupted,
                         None if unstarted else node["actual_start_offset_ms"],
                         None if unstarted else node["started_at"], run_id, node["task_id"]),
                    )
            else:
                if len(nodes) == 6 and all(node["status"] == "SUCCESS" for node in nodes):
                    status, error = "SUCCESS", None
                else:
                    error = "服务重启时确认批次存在失败或跳过的节点"
                finished_at = max((n["finished_at"] for n in nodes if n["finished_at"]), default=finished_at)
                elapsed = max((n["actual_end_offset_ms"] for n in nodes if n["actual_end_offset_ms"] is not None),
                              default=None)
            conn.execute(
                """UPDATE execution_runs SET status=?, error_message=?, finished_at=?, actual_total_ms=?,
                       last_seq=? WHERE run_id=?""",
                (status, error, finished_at, elapsed, seq + len(live) + 1, run_id),
            )

