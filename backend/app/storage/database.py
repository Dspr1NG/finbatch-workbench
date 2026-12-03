"""SQLite connection lifetime, schema and local single-instance ownership."""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO, Iterator


SCHEMA = (
    """CREATE TABLE IF NOT EXISTS meta_state (
        key TEXT NOT NULL PRIMARY KEY,
        value TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS transactions (
        tx_id TEXT NOT NULL PRIMARY KEY,
        account_id TEXT NOT NULL,
        tx_type TEXT NOT NULL CHECK (tx_type IN ('买入','卖出','转账')),
        amount_cents INTEGER NOT NULL CHECK (typeof(amount_cents)='integer' AND amount_cents > 0),
        risk_level TEXT NOT NULL CHECK (risk_level IN ('低','中','高'))
    )""",
    """CREATE TABLE IF NOT EXISTS task_configs (
        task_id TEXT NOT NULL PRIMARY KEY,
        name TEXT NOT NULL,
        description TEXT NOT NULL,
        estimated_ms INTEGER,
        dependencies_json TEXT NOT NULL,
        is_dynamic INTEGER NOT NULL DEFAULT 0,
        display_order INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS execution_runs (
        run_id TEXT NOT NULL PRIMARY KEY,
        status TEXT NOT NULL CHECK (status IN ('RUNNING','SUCCESS','FAILED')),
        max_workers INTEGER NOT NULL,
        fail_task_id TEXT,
        fail_task_ids_json TEXT,
        data_version INTEGER NOT NULL,
        config_version INTEGER NOT NULL,
        tx_count INTEGER NOT NULL,
        serial_total_ms INTEGER NOT NULL,
        parallel_total_ms INTEGER NOT NULL,
        cpm_min_total_ms INTEGER NOT NULL,
        actual_total_ms INTEGER,
        tasks_snapshot_json TEXT NOT NULL,
        dry_run_snapshot_json TEXT NOT NULL,
        risk_scan_result_json TEXT,
        error_message TEXT,
        last_seq INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        started_at TEXT NOT NULL,
        finished_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS execution_nodes (
        run_id TEXT NOT NULL REFERENCES execution_runs(run_id),
        task_id TEXT NOT NULL,
        name TEXT NOT NULL,
        dependencies_json TEXT NOT NULL,
        is_dynamic INTEGER NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('PENDING','RUNNING','SUCCESS','FAILED','SKIPPED')),
        estimated_ms INTEGER NOT NULL,
        planned_start_ms INTEGER NOT NULL,
        planned_end_ms INTEGER NOT NULL,
        worker_slot INTEGER NOT NULL,
        is_critical INTEGER NOT NULL,
        actual_start_offset_ms INTEGER,
        actual_end_offset_ms INTEGER,
        actual_ms INTEGER,
        scan_ms INTEGER,
        started_at TEXT,
        finished_at TEXT,
        message TEXT,
        PRIMARY KEY (run_id, task_id)
    )""",
)


class Database:
    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser().resolve()
        self._owner: BinaryIO | None = None

    def acquire(self) -> None:
        """Acquire the kernel lock before opening any SQLite connection."""
        if self._owner is not None:
            raise RuntimeError("数据库实例已启动")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        owner = Path(str(self.path) + ".lock").open("a+b")
        try:
            owner.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(owner.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            owner.close()
            raise RuntimeError(f"无法独占数据库（可能已有活跃服务）：{self.path}: {exc}") from exc
        self._owner = owner

    def release(self) -> None:
        if self._owner is not None:
            self._owner.close()
            self._owner = None

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=2.0, isolation_level=None)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=2000")
            yield conn
        finally:
            conn.close()

    @contextmanager
    def transaction(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        with self.connect() as conn:
            if not write:
                conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield conn
                conn.commit()
            except BaseException:
                conn.rollback()
                raise

