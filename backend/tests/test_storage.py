"""SQLite guarantees checked against an independently opened connection or process."""

import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import httpx
import pytest

from app.domain import StateStoreFailure, TaskReadFailure
from app.engine.dag_analyzer import build_plan
from app.engine.executor import _initial_snapshot
from app.storage.repository import Repository


@pytest.fixture
def repo(tmp_path):
    repository = Repository(tmp_path / "finbatch.db")
    repository.open()
    try:
        yield repository
    finally:
        repository.close()


def create_running(repo, run_id):
    ws = repo.workspace()
    plan = build_plan(ws, 2)
    initial = _initial_snapshot(plan, [])
    initial["run_id"] = run_id
    repo.create_run(initial, ws["tasks"], plan)
    return initial


def test_sqlite_constraints_and_connection_settings(repo):
    with repo.db.transaction() as reader:
        assert reader.execute("SELECT value FROM meta_state WHERE key='data_version'").fetchone()[0] == "1"
        with pytest.raises(sqlite3.OperationalError) as rejected:
            reader.execute("UPDATE meta_state SET value='999' WHERE key='data_version'")
        assert rejected.value.sqlite_errorcode == sqlite3.SQLITE_READONLY
    assert repo.health()["data_version"] == 1
    with repo.db.connect() as conn:
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 2000
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            conn.execute("INSERT INTO transactions VALUES ('bad', 'A', '买入', 100.5, '低')")
        conn.execute("INSERT INTO transactions VALUES ('valid', 'A', '买入', 101, '低')")
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            conn.execute(
                """INSERT INTO execution_nodes
                   (run_id, task_id, name, dependencies_json, is_dynamic, status, estimated_ms,
                    planned_start_ms, planned_end_ms, worker_slot, is_critical)
                   VALUES ('missing','T1','x','[]',0,'PENDING',100,0,100,1,0)"""
            )


def test_seed_reproducibility_stable_account_risk_and_hit_fraction(repo):
    def all_rows():
        with closing(sqlite3.connect(repo.db.path)) as external:
            return external.execute("SELECT * FROM transactions ORDER BY tx_id").fetchall()

    repo.init_data(1750, True, 2048)
    first = all_rows()
    assert len({row[1] for row in first}) == len({(row[1], row[4]) for row in first})
    with closing(sqlite3.connect(repo.db.path)) as external:
        count, overlap = external.execute(
            """SELECT SUM((risk_level='高' AND amount_cents>=10000000)
                       OR (tx_type='转账' AND amount_cents>=50000000)
                       OR (risk_level='中' AND amount_cents>=30000000)),
                      SUM(risk_level='高' AND tx_type='转账' AND amount_cents>=50000000)
               FROM transactions"""
        ).fetchone()
    assert 0.05 <= count / 1750 <= 0.08
    assert overlap > 0
    repo.init_data(1000, False, 17)
    repo.init_data(1750, False, 2048)
    assert all_rows() == first


def test_initial_schema_and_seed_rollback_together(tmp_path, monkeypatch):
    path = tmp_path / "first.db"
    repository = Repository(path)

    def fail_after_tasks(conn, count, seed):
        assert conn.execute("SELECT COUNT(*) FROM task_configs").fetchone()[0] == 6
        raise sqlite3.OperationalError("failed while generating first dataset")

    monkeypatch.setattr(repository, "_replace_transactions", fail_after_tasks)
    with pytest.raises(StateStoreFailure, match="first dataset"):
        repository.open()
    with closing(sqlite3.connect(path)) as external:
        assert external.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == []
    # The OS lock must be released after the rejected startup.
    other = Repository(path)
    try:
        other.open()
        assert other.summary()["tx_count"] == 3000
    finally:
        other.close()


def test_h03_combined_init_aborts_after_replacing_rows_and_versions(repo):
    tasks = repo.workspace()["tasks"]
    tasks[1]["estimated_ms"] = 999
    repo.save_tasks(tasks)
    before = repo.workspace()
    original_rows = repo.read_transactions()
    with repo.db.connect() as conn:
        conn.execute("""CREATE TRIGGER reject_config BEFORE UPDATE ON task_configs
                        WHEN NEW.task_id='T4' BEGIN SELECT RAISE(ABORT, 'reset blocked'); END""")
    with pytest.raises(StateStoreFailure, match="reset blocked"):
        repo.init_data(1000, True, 2026)
    assert repo.workspace() == before
    assert repo.read_transactions() == original_rows


def test_accepted_run_and_six_nodes_are_one_transaction(repo):
    with repo.db.connect() as conn:
        conn.execute("""CREATE TRIGGER reject_last BEFORE INSERT ON execution_nodes
                        WHEN NEW.task_id='T6' BEGIN SELECT RAISE(ABORT, 'last node blocked'); END""")
    with pytest.raises(StateStoreFailure, match="last node blocked"):
        create_running(repo, "not-accepted")
    assert repo.latest() is None
    with closing(sqlite3.connect(repo.db.path)) as external:
        assert external.execute("SELECT COUNT(*) FROM execution_nodes").fetchone() == (0,)


def test_h05_recovery_reconciles_completed_and_interrupted_runs_idempotently(repo):
    create_running(repo, "completed")
    create_running(repo, "interrupted")
    starts = "2026-05-06T07:08:00.000Z"
    ends = "2026-05-06T07:08:00.999Z"
    later = "2026-05-06T07:08:01.100Z"
    # Simulate the two durable layouts without using the state machine under test.
    with repo.db.transaction(write=True) as conn:
        conn.execute("""UPDATE execution_nodes SET status='SUCCESS', started_at=?, finished_at=?,
                            actual_start_offset_ms=0, actual_end_offset_ms=999, actual_ms=999
                        WHERE run_id='completed'""", (starts, ends))
        conn.execute("""UPDATE execution_nodes SET finished_at=?,actual_end_offset_ms=1100,
                            actual_ms=1100 WHERE run_id='completed' AND task_id='T6'""", (later,))
        conn.execute("""UPDATE execution_nodes SET status='SUCCESS', started_at=?, finished_at=?,
                            actual_start_offset_ms=0, actual_end_offset_ms=999, actual_ms=999
                        WHERE run_id='interrupted' AND task_id IN ('T1','T2','T3','T4')""", (starts, ends))
        conn.execute("""UPDATE execution_nodes SET status='RUNNING', started_at=?, actual_start_offset_ms=999
                        WHERE run_id='interrupted' AND task_id='T5'""", (ends,))
        conn.execute("UPDATE execution_nodes SET scan_ms=7 WHERE task_id='T4'")
        conn.execute("UPDATE execution_runs SET last_seq=12 WHERE run_id='completed'")
        conn.execute("UPDATE execution_runs SET last_seq=9 WHERE run_id='interrupted'")
        conn.execute("UPDATE execution_runs SET risk_scan_result_json=?", (json.dumps({"total_scanned": 7}),))
    before_nodes = repo.get_run("interrupted")["nodes"][:4]
    completed_nodes = repo.get_run("completed")["nodes"]
    repo.close()
    repo.open()
    done = repo.get_run("completed")
    cut = repo.get_run("interrupted")
    assert done["status"] == "SUCCESS" and done["last_seq"] == 13
    assert done["finished_at"] == later and done["actual_total_ms"] == 1100
    assert done["error_message"] is None and done["nodes"] == completed_nodes
    assert cut["status"] == "FAILED" and cut["last_seq"] == 12
    assert "重启" in cut["error_message"] and cut["finished_at"] is not None
    assert cut["actual_total_ms"] is None and cut["nodes"][:4] == before_nodes
    t5, t6 = cut["nodes"][4:]
    assert (t5["status"], t5["started_at"], t5["actual_start_offset_ms"]) == ("FAILED", ends, 999)
    assert (t6["status"], t6["started_at"], t6["actual_start_offset_ms"]) == ("SKIPPED", None, None)
    for node in (t5, t6):
        assert all(node[key] is None for key in ("actual_end_offset_ms", "actual_ms", "scan_ms", "finished_at"))
    assert cut["risk_scan_result"] == done["risk_scan_result"] == {"total_scanned": 7}
    repo.close()
    repo.open()
    assert repo.get_run("completed") == done
    assert repo.get_run("interrupted") == cut
    assert repo.health()["active_run_id"] is None


def test_task_read_failure_is_distinct_from_failure_to_read_state(repo):
    with repo.db.connect() as conn:
        conn.execute("ALTER TABLE transactions RENAME TO missing_inputs")
    with pytest.raises(TaskReadFailure, match="transactions"):
        repo.read_transactions()
    with pytest.raises(StateStoreFailure, match="transactions"):
        repo.workspace()


def test_h03_competing_uvicorn_cannot_recover_owned_database(tmp_path):
    # Uvicorn's --port 0 requests a free port. Its redirected log announces the bound port.
    backend = Path(__file__).resolve().parents[1]
    db = tmp_path / "shared.db"
    env = {**os.environ, "FINBATCH_DB_PATH": str(db), "PYTHONIOENCODING": "utf-8"}
    command = [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "0"]
    log_path = tmp_path / "owner.log"
    with log_path.open("wb") as log:
        owner = subprocess.Popen(command, cwd=backend, env=env, stdout=log, stderr=subprocess.STDOUT)
        server_pid = None
        try:
            deadline = time.monotonic() + 12
            while True:
                lines = log_path.read_text(encoding="utf-8", errors="replace")
                url = re.search(r"http://127\.0\.0\.1:\d+", lines)
                if url:
                    server_pid = int(re.search(r"Started server process \[(\d+)\]", lines)[1])
                    break
                assert owner.poll() is None and time.monotonic() < deadline, lines
                time.sleep(0.05)
            with httpx.Client(base_url=url.group(), timeout=5, trust_env=False) as client:
                launch = client.post("/api/dag/execute", json={})
                assert launch.status_code == 202, launch.text
                run_id = launch.json()["run_id"]
                contender = subprocess.run(command, cwd=backend, env=env, capture_output=True, timeout=10)
                assert contender.returncode != 0
                assert "无法独占数据库" in contender.stderr.decode("utf-8", errors="replace")
                deadline = time.monotonic() + 12
                while True:
                    run = client.get(f"/api/dag/runs/{run_id}").json()["run"]
                    if run["status"] != "RUNNING":
                        break
                    assert time.monotonic() < deadline, run
                    time.sleep(0.06)
                assert run["status"] == "SUCCESS"
                assert all(n["status"] == "SUCCESS" for n in run["nodes"])
                assert run["last_seq"] == 13
        finally:
            # On Windows a venv launcher can be a separate process. Kill the
            # actual server PID announced by Uvicorn, then reap the launcher.
            if os.name == "nt" and server_pid and owner.poll() is None:
                os.kill(server_pid, signal.SIGTERM)
            else:
                owner.kill()
            owner.wait(timeout=8)
    # The lock file outlives the worker; its existence must never bar a new owner.
    reopened = Repository(db)
    try:
        reopened.open()
        assert reopened.get_run(run_id) == run
    finally:
        reopened.close()

